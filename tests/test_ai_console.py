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


def test_gesture_requires_stable_pixels_and_geometry(page, ai):
    desktop, image = ai
    box = image.bounding_box()
    start_x, start_y = ceil(box["x"]) + 25, ceil(box["y"]) + 15
    page.mouse.move(start_x, start_y)
    page.mouse.down()
    previous = page.locator("#frameId").text_content()
    desktop.patches.put(([(3, 6, Image.new("RGB", (2, 4), "red"))], None))
    pw.expect(page.locator("#frameId")).not_to_have_text(previous)
    page.mouse.up()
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
        page.mouse.move(end_x, end_y, steps=6)
        page.mouse.up()

    result = execute(page, drag)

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
