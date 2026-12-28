"""Optional headless Chromium smoke test. No Windows input or real screen capture."""

import os
import socket
import threading
import time
from math import floor
from queue import Empty, Queue

import pytest
import uvicorn
from PIL import Image
from test_api import PASSWORD
from test_workspace import Workspace

from app.core.config import Settings
from app.main import create_app

pw = pytest.importorskip("playwright.sync_api")


@pytest.fixture(scope="module")
def console_browser():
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
            yield browser
        finally:
            browser.close()


@pytest.fixture
def page(console_browser):
    # A fresh context keeps credentials, emulated clocks and intercepts per test.
    with console_browser.new_context(
        viewport={"width": 1360, "height": 920}
    ) as context:
        tab = context.new_page()
        tab.set_default_timeout(5000)
        yield tab


@pytest.fixture
def console():
    desktop = Workspace()
    desktop.patches = Queue()
    desktop.paused = threading.Event()
    desktop.stopped = threading.Event()

    class FakeCapture:
        def __init__(self, device):
            self.screen = device["screen"]
            self.first = True
            desktop.stopped.clear()

        def poll(self, timeout_ms):
            if self.first:
                self.first = False
                return [(0, 0, desktop.capture(self.screen))], None
            while desktop.paused.is_set():
                time.sleep(0.01)
            try:
                return desktop.patches.get(timeout=timeout_ms / 1000)
            except Empty:
                return [], None

        def close(self):
            desktop.stopped.set()

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        settings = Settings(password=PASSWORD, port=port)
        app = create_app(settings, adapter=desktop, capture_factory=FakeCapture)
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
            desktop.paused.clear()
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
    page.locator("#picture[aria-disabled=false]").wait_for(timeout=10000)
    image = page.get_by_role("img", name="实时 Windows 桌面")
    pw.expect(image).to_be_visible()
    pw.expect(image).to_have_js_property("width", 3200)
    pw.expect(image).to_have_js_property("height", 900)
    fit = image.bounding_box()["width"]
    assert 0 < fit < 3200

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
            ("x", "width", 0.32, 3200),
            ("y", "height", 0.57, 900),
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
        expected.append(("click", x - 1600, y, "left", 1))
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
    page.locator("#picture[aria-disabled=false]").wait_for(timeout=10000)
    image = page.locator("#screen")
    for _ in range(3):
        page.locator("#openHD").click()
        pw.expect(page.locator("#hdImage")).to_be_visible()
        page.locator("#closeHD").click()
    page.locator("#openLogs").click()
    pw.expect(page.locator("#logs li").filter(has_text="高清观察")).to_have_count(3)
    page.get_by_role("button", name="关闭日志").click()
    pw.expect(image).to_have_js_property("width", 3200)
    pw.expect(image).to_have_js_property("height", 900)
    pw.expect(image).to_be_in_viewport(ratio=0.99)
    page.locator("#fullscreen").click()
    pw.expect(page.locator("#fullStop")).to_be_visible()
    image.click(position={"x": 80, "y": 80})
    assert not desktop.events
    page.locator("#fullscreen").click()
    pw.expect(page.locator("#fullStop")).to_be_hidden()
    page.locator("#x").fill("10")
    page.locator("#y").fill("20")
    pw.expect(page.locator("#physical")).to_contain_text("-1590")
    with page.expect_response("**/api/execute"):
        page.get_by_role("button", name="单击", exact=True).click()
    assert desktop.events == [("click", -1590, 20, "left", 1)]
    page.locator("#emergency").click()
    pw.expect(image).to_be_hidden()
    pw.expect(page.locator("#readTree")).to_be_disabled()
    assert desktop.stopped.wait(3)


def test_stream_receives_patches_and_invalidates_reviewed_positions(page, console):
    origin, desktop = console
    screenshots = []
    page.on(
        "request",
        lambda req: (
            screenshots.append(req.url)
            if req.url.endswith(("/screen", "/observe", "/tree"))
            else None
        ),
    )
    page.goto(origin)
    page.get_by_label("访问口令").fill(PASSWORD)
    page.get_by_role("button", name="登录", exact=True).click()
    page.locator("#acquire").click()
    page.locator("#picture[aria-disabled=false]").wait_for(timeout=10000)
    pw.expect(page.locator("#inspector")).to_be_hidden()
    pw.expect(page.locator("#captureState")).to_have_attribute("data-state", "static")
    assert not screenshots
    page.locator("#command").fill('{"type":"click","x":66,"y":28}')
    pw.expect(page.locator("#executeCommand")).to_be_enabled()
    first = page.locator("#frameId").text_content()
    desktop.patches.put(([(65, 27, Image.new("RGB", (10, 8), "red"))], None))
    pw.expect(page.locator("#frameId")).not_to_have_text(first)
    pw.expect(page.locator("#confirmFrame")).to_be_visible()
    pw.expect(page.locator("#executeCommand")).to_be_disabled()
    assert page.evaluate("""() => {
        const ctx = document.querySelector("#screen").getContext("2d");
        return [64, 65, 74, 75].map(x => ctx.getImageData(x, 27, 1, 1).data[0])
    }""") == [0, 255, 255, 0]
    assert not screenshots and not desktop.events
    page.locator("#confirmFrame").click()
    pw.expect(page.locator("#executeCommand")).to_be_enabled()
    desktop.paused.set()
    pw.expect(page.locator("#captureState")).to_have_attribute(
        "data-state", "stale", timeout=6000
    )
    pw.expect(page.locator("#executeCommand")).to_be_disabled()
    page.locator("#screen").click()
    assert not desktop.events
    desktop.paused.clear()
    page.locator("#picture[aria-disabled=false]").wait_for(timeout=10000)
    assert not desktop.events and not screenshots


def test_connected_but_decoder_stalled(page, console):
    origin, desktop = console
    page.goto(origin)
    page.get_by_label("访问口令").fill(PASSWORD)
    page.get_by_role("button", name="登录", exact=True).click()
    page.locator("#acquire").click()
    page.locator("#picture[aria-disabled=false]").wait_for(timeout=10000)
    old = page.evaluate("""() => {
        const paint = live.paint.bind(live);
        live.paint = () => {
          live.paint = paint;
          return new Promise(() => {});
        };
        return live.link.id;
    }""")
    desktop.patches.put(([(65, 27, Image.new("RGB", (10, 8), "red"))], None))
    pw.expect(page.locator("#captureState")).to_have_attribute(
        "data-state", "stale", timeout=4000
    )
    assert page.evaluate("live.link.channel.readyState === 'open' && !valid()")
    page.locator("#screen").click()
    assert not desktop.events
    page.locator("#picture[aria-disabled=false]").wait_for(timeout=12000)
    assert page.evaluate("live.link.id") != old
    assert not desktop.events
