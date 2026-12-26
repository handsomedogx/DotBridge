"""Optional headless Chromium smoke test. No Windows input or real screen capture."""

import os
import socket
import threading
import time
from math import floor

import pytest
import uvicorn
from test_api import PASSWORD, Desktop

from app.core.config import Settings
from app.main import create_app

pw = pytest.importorskip("playwright.sync_api")


@pytest.fixture
def page():
    with pw.sync_playwright() as playwright:
        executable = os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH")
        try:
            browser = playwright.chromium.launch(executable_path=executable)
        except pw.Error as exc:
            if not executable and "Executable doesn't exist" in str(exc):
                pytest.skip(
                    "Install Playwright Chromium or set PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"
                )
            raise
        try:
            tab = browser.new_page(viewport={"width": 1360, "height": 920})
            tab.set_default_timeout(5000)
            yield tab
        finally:
            browser.close()


@pytest.fixture
def console():
    desktop = Desktop()
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        settings = Settings(password=PASSWORD, port=port)
        app = create_app(settings, adapter=desktop, clock=lambda: desktop.now)
        config = uvicorn.Config(
            app, access_log=False, proxy_headers=False, ws="none", log_config=None
        )
        server = uvicorn.Server(config)
        worker = threading.Thread(
            target=server.run, kwargs={"sockets": [sock]}, daemon=True
        )
        worker.start()
        try:
            deadline = time.monotonic() + 5
            while not server.started:
                if not worker.is_alive() or time.monotonic() > deadline:
                    pytest.fail("Test server failed to start")
                time.sleep(0.01)
            yield f"http://127.0.0.1:{port}", desktop
        finally:
            server.should_exit = True
            worker.join(timeout=5)


def test_browser_click_at_two_zoom_levels(page, console):
    origin, desktop = console
    errors = []
    page.on("pageerror", errors.append)
    page.goto(origin)

    def press(name):
        page.get_by_role("button", name=name, exact=True).click()

    page.get_by_label("访问口令", exact=True).fill(PASSWORD)
    press("登录")
    press("人工模式")
    press("获取控制权")
    press("获取截图")
    image = page.get_by_role("img", name="当前 Windows 桌面截图")
    pw.expect(image).to_be_visible()
    pw.expect(image).to_have_js_property("naturalWidth", 1600)
    pw.expect(image).to_have_js_property("naturalHeight", 450)
    fit = image.bounding_box()["width"]
    assert 0 < fit < 1600

    expected = []
    for zoom in (False, True):
        if zoom:
            press("放大")
            assert image.bounding_box()["width"] > fit
        # Pick a whole browser pixel inside the visible crop, including after panning.
        box = image.bounding_box()
        view = page.locator("#viewport").bounding_box()
        point = {}
        for axis, size, fraction, pixels in (
            ("x", "width", 0.32, 1600),
            ("y", "height", 0.57, 450),
        ):
            start = max(view[axis], box[axis])
            end = min(view[axis] + view[size], box[axis] + box[size])
            point[axis] = round(start + (end - start) * fraction)
            point["image_" + axis] = floor(
                (point[axis] - box[axis]) * pixels / box[size]
            )
        page.mouse.click(point["x"], point["y"])
        x, y = point["image_x"], point["image_y"]
        pw.expect(page.get_by_label("图片 X")).to_have_value(str(x))
        pw.expect(page.get_by_label("图片 Y")).to_have_value(str(y))
        assert desktop.events == expected
        with page.expect_response("**/api/execute") as sent:
            press("单击")
        assert sent.value.ok
        # The 3200x900 virtual desktop starts on the left-hand monitor at x=-1600.
        expected.append(("click", 2 * x + 1 - 1600, 2 * y + 1, "left", 1))
        assert desktop.events == expected

    press("文字")
    page.get_by_label("输入文字").fill("小豆 157×23")
    with page.expect_response("**/api/execute") as sent:
        press("发送文字")
    assert sent.value.ok
    assert desktop.events == [*expected, ("text", "小豆 157×23")]
    press("释放控制")
    pw.expect(image).to_be_hidden()
    pw.expect(page.locator("#empty")).to_be_visible()
    assert not errors


def test_busy_log_region_and_fullscreen(page, console):
    origin, desktop = console
    page.goto(origin)
    page.get_by_label("访问口令").fill(PASSWORD)
    page.get_by_role("button", name="登录", exact=True).click()
    page.locator("#manualMode").click()
    page.locator("#acquire").click()
    page.select_option("#area", "region")
    page.select_option("#mode", "raw")
    for field, value in zip(
        ("rx", "ry", "rw", "rh"), (-64, 100, 320, 260), strict=True
    ):
        page.locator("#" + field).fill(str(value))
    for _ in range(20):
        page.locator("#capture").click()
    image = page.locator("#screen")
    pw.expect(image).to_have_js_property("naturalWidth", 320)
    pw.expect(image).to_have_js_property("naturalHeight", 260)
    pw.expect(page.locator("#logs li")).to_have_count(22)
    pw.expect(image).to_be_in_viewport(ratio=0.99)
    page.locator("#fullscreen").click()
    pw.expect(page.locator("#fullStop")).to_be_visible()
    image.click(position={"x": 80, "y": 80})
    assert not desktop.events
    page.locator("#fullscreen").click()
    pw.expect(page.locator("#fullStop")).to_be_hidden()
    page.locator("#x").fill("10")
    page.locator("#y").fill("20")
    pw.expect(page.locator("#physical")).to_contain_text("-54")
    with page.expect_response("**/api/execute"):
        page.get_by_role("button", name="单击", exact=True).click()
    assert desktop.events == [("click", -54, 120, "left", 1)]
    page.locator("#emergency").click()
    pw.expect(image).to_be_hidden()
    pw.expect(page.locator("#capture")).to_be_disabled()
