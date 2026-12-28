"""Browser tests with a fake display, real loopback API and intercepted network faults."""

import re
from math import ceil, floor

import pytest
from PIL import Image
from test_api import PASSWORD

pw = pytest.importorskip("playwright.sync_api")
pytest_plugins = ["test_console"]


@pytest.fixture
def ai(page, console):
    origin, desktop = console
    page.goto(origin)
    page.get_by_label("访问口令", exact=True).fill(PASSWORD)
    page.get_by_role("button", name="登录", exact=True).click()
    page.locator("#acquire").click()
    page.locator("#picture[aria-disabled=false]").wait_for(timeout=10000)
    image = page.locator("#screen")
    pw.expect(image).to_have_js_property("width", 3200)
    page.locator("#aiMode").click()
    pw.expect(page.locator("#command")).to_be_visible()
    return desktop, image


def execute(page, gesture):
    with page.expect_response("**/api/execute") as response:
        gesture()
    assert response.value.ok
    result = response.value.json()
    request = response.value.request.post_data_json
    assert result["action_id"] == request["action_id"]
    assert result["frame"] is None and result["captured"] is False
    assert request["refresh"] is False
    receipt = page.locator("#receipt")
    pw.expect(receipt).to_contain_text(result["action_id"])
    page.locator("#picture[aria-disabled=false]").wait_for(timeout=10000)
    return result


def test_direct_gestures_and_crop_edges(page, ai):
    desktop, image = ai
    box = image.bounding_box()
    x, y = ceil(box["x"]) + 1, ceil(box["y"]) + 1
    result = execute(page, lambda: page.mouse.click(x, y))
    assert result["physical"] == [
        -1600 + floor((x - box["x"]) * 3200 / box["width"]),
        floor((y - box["y"]) * 900 / box["height"]),
    ]
    # A native double click may only dispatch its first click. It must not
    # generate a second request or cause a remote double click.
    execute(page, image.dblclick)
    page.locator("#command").fill('{"type":"click","x":25,"y":30,"count":2}')
    execute(page, page.locator("#executeCommand").click)
    execute(page, lambda: image.click(button="right"))
    image.hover()
    execute(page, lambda: page.mouse.wheel(0, 120))
    assert [e[0] for e in desktop.events] == [
        "click",
        "click",
        "click",
        "click",
        "scroll",
    ]
    assert [e[3:] for e in desktop.events[:4]] == [
        ("left", 1),
        ("left", 1),
        ("left", 2),
        ("right", 1),
    ]
    assert desktop.events[-1][-1] < 0

    panel = page.locator("#command")
    button = page.locator("#executeCommand")
    panel.fill('{"type":"click","x":3199,"y":899}')
    assert execute(page, button.click)["physical"] == [1599, 899]
    panel.fill('{"type":"shell","command":"forbidden"}')
    if button.is_enabled():
        button.click()
        pw.expect(page.locator("#feedback")).to_contain_text(
            re.compile("不支持|白名单|校验|参数|类型|允许")
        )
    assert len(desktop.events) == 6


@pytest.mark.parametrize(
    "status,reason", [(0, "网络|中断"), (502, "502"), (200, "HTML|非 JSON")]
)
def test_lost_response_freezes_old_image_without_replay(page, ai, status, reason):
    desktop, image = ai
    pending = []
    page.route("**/api/execute", pending.append)
    lookups = []
    page.on(
        "request",
        lambda request: (
            lookups.append(request) if "/api/actions/" in request.url else None
        ),
    )
    button = page.locator("#executeCommand")
    page.locator("#command").fill('{"type":"key","keys":["7"]}')
    with page.expect_request("**/api/execute"):
        button.click()
    pw.expect(image).to_be_visible()
    pw.expect(button).to_be_disabled()
    # Bypass Playwright's actionability auto-wait to click during the pending request.
    box = image.bounding_box()
    page.mouse.click(box["x"] + 40, box["y"] + 40)
    # The action really reached the fake desktop. Only its response was lost.
    assert pending[0].fetch().ok
    if status:
        pending[0].fulfill(
            status=status, content_type="text/html", body="<html>proxy</html>"
        )
    else:
        pending[0].abort("internetdisconnected")
    feedback = page.locator("#feedback")
    pw.expect(feedback).to_contain_text("回查原动作已发送")
    pw.expect(feedback).to_contain_text(re.compile(reason))
    uid = pending[0].request.post_data_json["action_id"]
    assert (
        len(lookups) == 1
        and lookups[0].url.endswith(uid)
        and lookups[0].method == "GET"
    )
    pw.expect(page.locator("#lookupId")).to_have_value(uid)
    page.locator("#lookupAction").click()
    pw.expect(page.locator("#lookupStatus")).to_contain_text("1/1")
    pw.expect(image).to_be_visible()
    pw.expect(button).to_be_disabled()
    page.locator("#resumeInput").click()
    pw.expect(page.locator("#picture")).to_have_attribute("aria-disabled", "false")
    pw.expect(page.locator("#command")).to_have_value("")
    assert len(pending) == 1
    assert desktop.events == [("key", ["7"])]


def test_missing_receipt_is_not_permission_to_resubmit(page, ai):
    desktop, image = ai
    attempts = []

    def unavailable(route):
        attempts.append(route.request)
        route.fulfill(status=502, content_type="text/html", body="<html>proxy</html>")

    page.route("**/api/execute", unavailable)
    image.click()
    pw.expect(page.locator("#lookupStatus")).to_contain_text("没有此回执")
    pw.expect(page.locator("#feedback")).to_contain_text("结果未知")
    pw.expect(page.locator("#picture")).to_have_attribute("aria-disabled", "true")
    assert len(attempts) == 1 and not desktop.events


def test_image_502_does_not_lose_or_repeat_confirmed_input(page, ai):
    desktop, image = ai
    first = page.locator("#frameId").text_content()
    page.route(
        "**/api/frames/*", lambda route: route.fulfill(status=502, body="bad gateway")
    )
    image.click()
    page.locator("#openHD").click()
    pw.expect(page.locator("#hdInfo")).to_contain_text("502")
    page.locator("#closeHD").click()
    pw.expect(page.locator("#outcome")).to_contain_text("已发送")
    assert page.locator("#frameId").text_content() == first and len(desktop.events) == 1
    pw.expect(page.locator("#picture")).to_have_attribute("aria-disabled", "false")


@pytest.mark.parametrize(
    "status,reason", [(401, "401|登录"), (403, "403|校验"), (200, "HTML|非 JSON")]
)
def test_renewal_returns_html_or_denies_access(page, ai, status, reason):
    errors = []
    page.on("pageerror", errors.append)
    page.route(
        "**/api/control/acquire",
        lambda route: route.fulfill(
            status=status, content_type="text/html", body="<html>proxy</html>"
        ),
    )
    page.locator("#acquire").click()
    notice = page.locator("#loginError" if status == 401 else "#feedback")
    pw.expect(notice).to_contain_text(re.compile(reason))
    assert "<html>" not in notice.inner_text()
    assert not errors


def test_read_only_hd_and_explicit_double_click(page, ai):
    desktop, _ = ai
    source = page.locator("#frameId").text_content()
    page.locator("#openHD").click()
    hd = page.locator("#hdImage")
    pw.expect(hd).to_have_js_property("naturalWidth", 3200)
    for field, value in zip(
        ("hx", "hy", "hw", "hh"), (-50, 110, 258, 131), strict=True
    ):
        page.locator("#" + field).fill(str(value))
    page.locator("#hdRead").click()
    pw.expect(hd).to_have_js_property("naturalWidth", 258)
    page.locator("#hdPlus").click()
    hd.click()
    assert hd.bounding_box()["width"] == 387
    page.locator("#hdScale").click()
    assert hd.bounding_box()["width"] == 258
    page.locator("#closeHD").click()
    assert not desktop.events
    assert page.locator("#frameId").text_content() == source
    page.locator("#manualMode").click()
    page.locator("#x").fill("1")
    page.locator("#y").fill("3")
    execute(page, page.get_by_role("button", name="双击", exact=True).click)
    assert desktop.events == [("click", -1599, 3, "left", 2)]


def test_timeout_does_not_replay_or_unlock(page, ai):
    pending = []
    page.route("**/api/execute", pending.append)
    page.clock.install()
    with page.expect_request("**/api/execute"):
        page.locator("#screen").click()
    page.clock.fast_forward(21000)
    pw.expect(page.locator("#feedback")).to_contain_text("超时")
    pw.expect(page.locator("#feedback")).to_contain_text("未知")
    pw.expect(page.locator("#picture")).to_have_attribute("aria-disabled", "true")
    assert len(pending) == 1


def test_gesture_uses_pointerdown_version_and_stable_geometry(page, ai):
    desktop, image = ai
    box = image.bounding_box()
    start_x, start_y = ceil(box["x"]) + 25, ceil(box["y"]) + 15
    page.mouse.move(start_x, start_y)
    page.mouse.down()
    previous = page.locator("#frameId").text_content()
    desktop.patches.put(([(3, 6, Image.new("RGB", (2, 4), "red"))], None))
    pw.expect(page.locator("#frameId")).not_to_have_text(previous)
    with page.expect_response("**/api/execute") as response:
        page.mouse.up()
    assert response.value.request.post_data_json["frame_id"] == previous
    assert response.value.json()["status"] == "sent"
    assert desktop.events.pop()[0] == "click"
    page.locator("#picture[aria-disabled=false]").wait_for(timeout=10000)
    image.evaluate("canvas => canvas.style.height = '85px'")
    image.click()
    page.locator("#command").fill('{"type":"click","x":1,"y":1}')
    page.locator("#executeCommand").click()
    pw.expect(page.locator("#feedback")).to_contain_text("比例异常")
    assert not desktop.events

    image.evaluate("canvas => canvas.style.removeProperty('height')")
    end_x, end_y = start_x + 81, start_y + 22

    def drag():
        page.mouse.move(start_x, start_y)
        page.mouse.down()
        earlier = page.locator("#frameId").text_content()
        desktop.patches.put(([(2678, 500, Image.new("RGB", (3, 4), "red"))], None))
        pw.expect(page.locator("#frameId")).not_to_have_text(earlier)
        page.mouse.move(end_x, end_y, steps=6)
        page.mouse.up()

    result = execute(page, drag)
    assert (
        page.locator("#basisId").text_content()
        != page.locator("#frameId").text_content()
    )

    def project(x, y):
        return (
            -1600 + floor((x - box["x"]) * 3200 / box["width"]),
            floor((y - box["y"]) * 900 / box["height"]),
        )

    (event,) = desktop.events
    assert event[:5] == ("drag", *project(start_x, start_y), *project(end_x, end_y))
    assert 50 <= event[5] <= 1000 and event[6] == "left"
    assert result["physical"] == list(project(end_x, end_y))


def test_pointer_overlay_does_not_rebind_coordinates(page, ai):
    desktop, image = ai
    previous = page.locator("#frameId").text_content()
    page.locator("#command").fill('{"type":"click","x":1,"y":1}')
    pointer = {"x": 8, "y": 7, "visible": True, "hot_x": 1, "hot_y": 2}
    shape = Image.new("RGBA", (3, 4), "blue")
    desktop.patches.put(([], {**pointer, "shape": shape}))

    def pixel(x, y):
        return page.evaluate(
            "([x,y])=>Array.from($('pointerCanvas').getContext('2d').getImageData(x,y,1,1).data)",
            [x, y],
        )

    for x, y in [(7, 5), (51, 15)]:
        if x != 7:
            desktop.patches.put(([], {**pointer, "x": x + 1, "y": y + 2}))
        for _ in range(80):
            if pixel(x, y) == [0, 0, 255, 255]:
                break
            page.wait_for_timeout(20)
        assert pixel(x, y) == [0, 0, 255, 255]
    assert pixel(7, 5) == [0, 0, 0, 0]
    assert image.evaluate(
        "canvas => Array.from(canvas.getContext('2d').getImageData(51,15,1,1).data)"
    ) == [0, 0, 0, 255]
    pw.expect(page.locator("#frameId")).to_have_text(previous)
    pw.expect(page.locator("#executeCommand")).to_be_enabled()
    assert not desktop.events


def test_wait_default_and_zero_preserved(page, ai):
    desktop, _ = ai
    delay = page.locator("#waitMs")
    pw.expect(delay).to_have_value("150")
    # Simulate a browser restoring an empty value before the first operation.
    delay.evaluate("field => field.value = ''")
    page.locator("#command").fill('{"type":"key","keys":["8"]}')
    for value in (150, 0):
        if value == 0:
            page.click("#openSettings")
            delay.fill("0")
            page.click("#settings [data-close]")
            page.click("#openSettings")
            pw.expect(delay).to_have_value("0")
            page.click("#settings [data-close]")
        with page.expect_response("**/api/execute") as response:
            page.locator("#executeCommand").click()
        assert response.value.request.post_data_json["wait_ms"] == value
        assert response.value.json()["status"] == "sent"
        pw.expect(delay).to_have_value(str(value))
        page.locator("#picture[aria-disabled=false]").wait_for()
    assert desktop.events == [("key", ["8"])] * 2


def test_manual_selection_survives_unrelated_changes_and_rejects_overlap(page, ai):
    desktop, _ = ai
    page.click("#manualMode")
    page.fill("#x", "46")
    page.fill("#y", "35")
    page.fill("#toX", "190")
    page.fill("#toY", "175")
    original = page.locator("#frameId").text_content()
    desktop.patches.put(([(2500, 806, Image.new("RGB", (87, 10), "red"))], None))
    pw.expect(page.locator("#frameId")).not_to_have_text(original)
    for field, text in (("x", "46"), ("y", "35"), ("toX", "190"), ("toY", "175")):
        pw.expect(page.locator("#" + field)).to_have_value(text)
    pw.expect(page.locator("#marker")).to_be_visible()
    pw.expect(page.locator("#confirmManual")).to_be_hidden()
    click = page.get_by_role("button", name="单击", exact=True)
    with page.expect_response("**/api/execute") as result:
        click.click()
    assert result.value.request.post_data_json["frame_id"] == original
    assert result.value.json()["status"] == "sent"
    current = page.locator("#frameId").text_content()
    desktop.patches.put(([(46, 35, Image.new("RGB", (1, 1), "blue"))], None))
    pw.expect(page.locator("#frameId")).not_to_have_text(current)
    with page.expect_response("**/api/execute") as refused:
        click.click()
    assert refused.value.status == 409
    pw.expect(click).to_be_disabled()
    pw.expect(page.locator("#feedback")).to_contain_text("(-1554, 35)")
    page.click("#confirmManual")
    pw.expect(click).to_be_enabled()
    result = execute(page, click.click)
    assert result["physical"] == [-1554, 35]
    assert desktop.events == [("click", -1554, 35, "left", 1)] * 2


def test_manual_text_keeps_original_focus_and_can_be_reviewed(page, ai):
    desktop, _ = ai
    page.click("#manualMode")
    page.click('[data-tab="typing"]')
    page.fill("#text", "x")
    first = page.locator("#frameId").text_content()
    desktop.hwnd = 43
    pw.expect(page.locator("#frameId")).not_to_have_text(first)
    with page.expect_response("**/api/execute") as refused:
        page.click("#sendText")
    assert refused.value.request.post_data_json["frame_id"] == first
    assert refused.value.status == 409
    pw.expect(page.locator("#feedback")).to_contain_text("焦点")
    pw.expect(page.locator("#text")).to_have_value("x")
    pw.expect(page.locator("#sendText")).to_be_disabled()
    assert not desktop.events
    page.click("#confirmManual")
    execute(page, page.locator("#sendText").click)
    assert desktop.events == [("text", "x")]
    pw.expect(page.locator("#text")).to_have_value("")


@pytest.mark.parametrize("mode", ["auto", "compat", "https"])
def test_observation_bound_across_transports(page, console, mode):
    origin, desktop = console
    page.goto(origin)
    page.get_by_label("访问口令", exact=True).fill(PASSWORD)
    page.get_by_role("button", name="登录", exact=True).click()
    if mode != "auto":
        page.click("#openDiagnostics")
        page.select_option("#connectionMode", mode)
        page.click("#applyConnection")
        page.click("#diagnostics [data-close]")
    page.click("#acquire")
    page.locator("#picture[aria-disabled=false]").wait_for(timeout=10000)
    first = page.locator("#frameId").text_content()
    content = '{"type":"click","x":99,"y":66}'
    page.fill("#command", content)
    for i in range(4):
        desktop.patches.put(([(2300 + i, 600, Image.new("RGB", (18, 9), "red"))], None))
    pw.expect(page.locator("#version")).to_have_text("帧 5")
    pw.expect(page.locator("#confirmFrame")).to_be_hidden()
    pw.expect(page.locator("#command")).to_have_value(content)
    with page.expect_response("**/api/execute") as response:
        page.click("#executeCommand")
    assert response.value.request.post_data_json["frame_id"] == first
    assert response.value.json()["status"] == "sent"
    assert desktop.events == [("click", -1501, 66, "left", 1)]
    # A subsequent stream replacement must not reuse the confirmed command.
    page.click("#compatMode")
    pw.expect(page.locator("#confirmFrame")).to_be_visible(timeout=10000)
    pw.expect(page.locator("#executeCommand")).to_be_disabled()
    pw.expect(page.locator("#command")).to_have_value(content)


def test_partial_target_refusal_displays_region_and_blocks_batch_replay(page, ai):
    desktop, _ = ai

    def partial(route):
        request = route.request.post_data_json
        route.fulfill(
            json={
                "status": "paused",
                "reason": "target_occluded",
                "action_id": request["action_id"],
                "completed": 1,
                "total": 2,
                "sent": True,
                "physical": None,
                "elapsed_ms": 10,
                "control": {"state": "mine", "seconds": 88},
                "target": {
                    "kind": "drag_end",
                    "x": -1300,
                    "y": 70,
                    "width": 10,
                    "height": 15,
                },
            }
        )

    page.route("**/api/execute", partial)
    command = '[{"type":"key","keys":["7"]},{"type":"drag","x":45,"y":12,"to_x":305,"to_y":77}]'
    page.fill("#command", command)
    page.click("#executeCommand")
    for label in ("已执行 1 步", "被遮挡", "拖拽终点区域", "(-1300, 70)", "10 × 15"):
        pw.expect(page.locator("#feedback")).to_contain_text(label)
    pw.expect(page.locator("#executeCommand")).to_be_disabled()
    pw.expect(page.locator("#confirmFrame")).to_be_hidden()
    pw.expect(page.locator("#command")).to_have_value(command)
    assert not desktop.events


def test_shortcut_does_not_switch_focus_during_press(page, ai):
    desktop, _ = ai
    page.click("#manualMode")
    page.click('[data-tab="keyboard"]')
    shortcut = page.locator('[data-key="enter"]')
    started = page.locator("#frameId").text_content()
    shortcut.hover()
    page.mouse.down()
    desktop.hwnd = 45
    pw.expect(page.locator("#frameId")).not_to_have_text(started)
    # A poll spanning the switch publishes a non-controllable transition.
    # Release over the re-enabled button so the server sees the original intent.
    pw.expect(shortcut).to_be_enabled()
    with page.expect_response("**/api/execute") as response:
        page.mouse.up()
    assert response.value.request.post_data_json["frame_id"] == started
    assert response.value.status == 409
    assert not desktop.events
