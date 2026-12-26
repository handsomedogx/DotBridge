"""Browser tests with a fake display, real loopback API and intercepted network faults."""

import re
from math import ceil, floor

import pytest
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
    page.select_option("#area", "region")
    page.select_option("#mode", "raw")
    for field, value in zip(
        ("rx", "ry", "rw", "rh"), (-50, 110, 258, 131), strict=True
    ):
        page.locator("#" + field).fill(str(value))
    page.locator("#capture").click()
    image = page.locator("#screen")
    pw.expect(image).to_have_js_property("naturalWidth", 258)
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
    assert result["frame"]["frame_id"] != request["frame_id"]
    receipt = page.locator("#receipt")
    pw.expect(receipt).to_contain_text(result["action_id"])
    pw.expect(receipt).to_contain_text(result["frame"]["frame_id"])
    pw.expect(page.locator("#capture")).to_be_enabled()
    return result


def test_direct_gestures_and_crop_edges(page, ai):
    desktop, image = ai
    box = image.bounding_box()
    x, y = ceil(box["x"]) + 1, ceil(box["y"]) + 1
    result = execute(page, lambda: page.mouse.click(x, y))
    assert result["physical"] == [
        -50 + floor((x - box["x"]) * 258 / box["width"]),
        110 + floor((y - box["y"]) * 131 / box["height"]),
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
    panel.fill('{"type":"click","x":257,"y":130}')
    assert execute(page, button.click)["physical"] == [207, 240]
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
    pw.expect(feedback).to_contain_text("未知")
    pw.expect(feedback).to_contain_text(re.compile(reason))
    pw.expect(image).to_be_visible()
    pw.expect(button).to_be_disabled()
    page.locator("#capture").click()
    pw.expect(button).to_be_enabled()
    assert len(pending) == 1
    assert desktop.events == [("key", ["7"])]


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
    source = page.locator("#frameId").inner_text()
    page.locator("#openHD").click()
    hd = page.locator("#hdImage")
    pw.expect(hd).to_have_js_property("naturalWidth", 258)
    page.locator("#hdPlus").click()
    hd.click()
    assert hd.bounding_box()["width"] == 387
    page.locator("#hdScale").click()
    assert hd.bounding_box()["width"] == 258
    page.locator("#closeHD").click()
    assert not desktop.events
    assert page.locator("#frameId").inner_text() == source
    page.locator("#x").fill("1")
    page.locator("#y").fill("3")
    execute(page, page.get_by_role("button", name="双击", exact=True).click)
    assert desktop.events == [("click", -49, 113, "left", 2)]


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
