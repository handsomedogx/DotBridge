"""Optional headless Chromium smoke test. No Windows input or real screen capture."""

import os
import secrets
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
        # This Windows host also leases low ports (including 6666), which
        # browsers refuse to navigate to. Bind an unused high port instead.
        for _ in range(32):
            try:
                sock.bind(("127.0.0.1", 20000 + secrets.randbelow(28000)))
                break
            except OSError:
                continue
        else:
            pytest.fail("No free loopback port for the browser fixture")
        port = sock.getsockname()[1]
        settings = Settings(password=PASSWORD, port=port)
        app = create_app(settings, adapter=desktop, capture_factory=FakeCapture)
        config = uvicorn.Config(
            app,
            access_log=False,
            proxy_headers=False,
            ws="websockets-sansio",
            ws_max_size=512,
            ws_per_message_deflate=False,
            log_config=None,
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


def test_stream_metrics_route_traffic_and_layout(page, console):
    origin, _ = console
    page.goto(origin)
    page.get_by_label("访问口令").fill(PASSWORD)
    page.get_by_role("button", name="登录", exact=True).click()
    page.locator("#console").wait_for()
    # Cover a configured fallback, a selected relay, an incomplete pair and a
    # direct route. These are stats fixtures and never call a TURN service.
    page.evaluate("""() => {
        window.showMetrics = data => streamMetrics({
            state:'live', fps:0, totalBytes:1048576, bps:1536, rtt:12.6,
            iceRtt:11, turnEnabled:true, candidates:['host','srflx'], protocol:'udp',
            route:'直连', ...data
        });
        showMetrics({});
    }""")
    stats = page.locator("#streamStats")
    pw.expect(page.locator("#streamRoute")).to_have_text("直连 UDP")
    pw.expect(page.locator("#streamDelay")).to_have_text("RTT 13 ms")
    pw.expect(page.locator("#streamFps")).to_have_text("0.0 fps")
    pw.expect(page.locator("#streamRate")).to_have_text("↑ 1.50 KiB/s")
    pw.expect(page.locator("#streamTotal")).to_have_text("累计 1.00 MiB")
    assert "host / srflx" in stats.get_attribute("title")
    assert "已配置 TURN" in stats.get_attribute("title")
    page.evaluate("showMetrics({candidates:['host',null],rtt:null,turnExpiresAt:1})")
    pw.expect(page.locator("#streamRoute")).to_have_text("路径未知")
    pw.expect(page.locator("#streamDelay")).to_have_text("RTT —")
    assert "TURN 已过期" in stats.get_attribute("title")
    page.evaluate("""() => {
        showMetrics({route:'TURN', relayProtocol:'tls', candidates:['relay','relay'],
          turnExpiresAt:Math.floor(Date.now()/1000)+3600,
          bps:35858971, totalBytes:151234567890, fps:24.1, rtt:1001});
        $('captureState').textContent='画面过期 · 捕获异常或失步';
        $('inspector').hidden=false;
    }""")
    pw.expect(page.locator("#streamRoute")).to_have_text("TURN 中继 TLS")
    assert "relay / relay" in stats.get_attribute("title")
    assert "TURN 凭据到期时间（本地）" in stats.get_attribute("title")
    for width in (1024, 1180, 1360, 1440, 1920):
        page.set_viewport_size({"width": width, "height": 800})
        assert page.evaluate("""() => {
            const bar = document.querySelector('#preview .toolbar');
            const outer = bar.getBoundingClientRect();
            return [...$('streamStats').children, $('readTree')].every(el => {
                const box = el.getBoundingClientRect();
                return box.width && box.left >= outer.left && box.right <= outer.right &&
                    box.top >= outer.top && box.bottom <= outer.bottom;
            }) && outer.height <= 90;
        }""")
    page.evaluate("showMetrics({state:'offline'})")
    pw.expect(stats).to_be_hidden()
    assert not stats.get_attribute("title")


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


def test_stream_rechecks_changed_targets_at_dispatch(page, console):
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
    pw.expect(page.locator("#confirmFrame")).to_be_hidden()
    pw.expect(page.locator("#executeCommand")).to_be_enabled()
    assert page.evaluate("""() => {
        const ctx = document.querySelector("#screen").getContext("2d");
        return [64, 65, 74, 75].map(x => ctx.getImageData(x, 27, 1, 1).data[0])
    }""") == [0, 255, 255, 0]
    assert not screenshots and not desktop.events
    with page.expect_response("**/api/execute") as response:
        page.locator("#executeCommand").click()
    assert response.value.status == 409
    assert response.value.request.post_data_json["frame_id"] == first
    assert response.value.json()["detail"] == "target_changed"
    pw.expect(page.locator("#feedback")).to_contain_text("目标区域已变化")
    pw.expect(page.locator("#feedback")).to_contain_text("变化区域")
    pw.expect(page.locator("#rejectedTarget")).to_be_visible()
    pw.expect(page.locator("#rejectedChange")).to_be_visible()
    pw.expect(page.locator("#confirmFrame")).to_be_visible()
    pw.expect(page.locator("#executeCommand")).to_be_disabled()
    desktop.patches.put(([(1000, 50, Image.new("RGB", (6, 7), "blue"))], None))
    pw.expect(page.locator("#version")).to_have_text("帧 3")
    pw.expect(page.locator("#executeCommand")).to_be_disabled()
    page.locator("#confirmFrame").click()
    pw.expect(page.locator("#rejectedTarget")).to_be_hidden()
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
    pw.expect(page.locator("#executeCommand")).to_be_disabled()
    pw.expect(page.locator("#confirmFrame")).to_be_visible()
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


def test_connection_diagnostics_without_lease(page, console):
    origin, desktop = console
    requests = []
    page.on("request", lambda req: requests.append(req.url))
    page.goto(origin)
    page.get_by_label("访问口令").fill(PASSWORD)
    page.get_by_role("button", name="登录", exact=True).click()
    page.locator("#openDiagnostics").click()
    dialog = page.locator("#diagnostics")
    choice = page.locator("#connectionMode")
    apply = page.locator("#applyConnection")
    pw.expect(dialog).to_be_visible()
    pw.expect(apply).to_have_text("应用设置")
    for mode in ("auto", "udp", "tcp", "tls"):
        pw.expect(choice.locator(f'option[value="{mode}"]')).to_be_enabled()

    # Intercept the UI boundary, never issue a real TURN request or clipboard write.
    page.evaluate("""() => {
        window.changes = [];
        Object.defineProperty(navigator,'clipboard',{value:{
            writeText:async text => { window.copied = text; }
        }});
        window.diagnose = changes => live.onDiagnostics({
            mode:'tls',available:null,forced:false,active:false,expiresAt:null,
            stage:'等待授权',events:[],...changes
        });
        live.setMode = mode => { window.changes.push(mode); diagnose({mode}); };
    }""")
    choice.select_option("tls")
    assert page.evaluate("changes") == []
    apply.click()
    assert page.evaluate("changes") == ["tls"]
    pw.expect(page.locator("#diagnosticNotice")).to_contain_text("已预选")
    assert not any("/api/control/" in url or "/api/live/" in url for url in requests)
    page.evaluate("""() => {
        window.rows = Array.from({length:135},(_,i) => ({
          at:'12:34:56',side:i%2 ? '桌面':'浏览器',elapsed:i,attempt:2,
          event:'step-'+i,detail:i===131 ? '<img src=x onerror=alert(1)>' : '',
          error:i===131, hiddenSecret:'ignored-field'
        }));
        diagnose({available:['tcp','tls'],forced:true,events:rows,expiresAt:1});
    }""")
    pw.expect(choice.locator('option[value="udp"]')).to_be_disabled()
    pw.expect(page.locator("#diagnosticConfig")).to_contain_text("仅允许中继")
    pw.expect(page.locator("#diagnosticConfig")).to_contain_text("TURN 已过期")
    pw.expect(dialog.locator("img")).to_have_count(0)
    pw.expect(page.locator("#diagnosticEvents li")).to_have_count(120)
    pw.expect(page.locator("#diagnosticFailure")).to_contain_text("step-131")
    page.locator("#copyDiagnostics").click()
    report = page.evaluate("window.copied")
    assert "step-134" in report and "step-0" not in report
    assert "ignored-field" not in report and "onerror" in report
    page.evaluate("""() => {
        navigator.clipboard.writeText = async () => {throw Error()};
        diagnose({events:rows.slice(-2)});
    }""")
    page.locator("#copyDiagnostics").click()
    pw.expect(page.locator("#diagnosticFailure")).to_contain_text("step-131")
    pw.expect(page.locator("#diagnosticText")).to_be_visible()
    assert "step-134" in page.locator("#diagnosticText").input_value()
    dialog.locator("[data-close]").click()
    page.locator("#logout").click()
    pw.expect(page.locator("#welcome")).to_be_visible()
    assert not page.locator("#diagnosticEvents").text_content()
    assert not page.locator("#diagnosticFailure").text_content()
    assert not page.locator("#diagnosticText").input_value()
    assert choice.input_value() == "auto"
    assert not desktop.events


def test_diagnostic_apply_does_not_renew_and_stop_still_works(page, console):
    origin, desktop = console
    page.goto(origin)
    page.get_by_label("访问口令").fill(PASSWORD)
    page.get_by_role("button", name="登录", exact=True).click()
    page.locator("#acquire").click()
    page.locator("#picture[aria-disabled=false]").wait_for(timeout=10000)
    control_calls = []
    page.on(
        "request",
        lambda req: (
            control_calls.append(req.url) if "/api/control/" in req.url else None
        ),
    )
    page.locator("#openDiagnostics").click()
    page.evaluate("""() => {
        const emit = live.onDiagnostics;
        live.onDiagnostics = () => {};
        live.setMode = mode => {
          window.applied = mode;
          emit({
            mode,available:['tls'],forced:false,active:true,expiresAt:null,stage:'等待 TURN 分配',
            events:[{at:'12:01:59',attempt:3,side:'浏览器',elapsed:450,
                event:'正在重连',detail:'TLS'}]
          });
        };
        emit({mode:'auto',available:['tls'],events:[],stage:'连接中',active:true});
    }""")
    page.select_option("#connectionMode", "tls")
    page.get_by_role("button", name="应用并重连").click()
    assert page.evaluate("window.applied") == "tls"
    pw.expect(page.locator("#diagnosticStage")).to_have_text("等待 TURN 分配")
    assert not control_calls
    with page.expect_response("**/api/control/stop"):
        page.locator("#diagnostics [data-stop]").click()
    pw.expect(page.locator("#diagnostics")).to_be_hidden()
    assert len(control_calls) == 1
    assert desktop.stopped.wait(3)
    assert not desktop.events


def test_unavailable_forced_mode_does_not_silently_dial_direct(page, console):
    origin, desktop = console
    offers = []
    page.on(
        "request",
        lambda r: offers.append(r.method) if r.url.endswith("/live/offer") else None,
    )
    page.goto(origin)
    page.get_by_label("访问口令").fill(PASSWORD)
    page.get_by_role("button", name="登录", exact=True).click()
    page.locator("#openDiagnostics").click()
    page.select_option("#connectionMode", "tcp")
    page.locator("#applyConnection").click()
    page.locator("#diagnostics [data-close]").click()
    page.locator("#acquire").click()
    page.locator("#openDiagnostics").click()
    pw.expect(page.locator("#diagnosticFailure")).to_contain_text("协议未配置")
    assert not offers and not desktop.events
    page.select_option("#connectionMode", "auto")
    page.locator("#applyConnection").click()
    pw.expect(page.locator("#diagnosticEvents")).to_contain_text(
        "收到画面确认", timeout=12000
    )
    text = page.locator("#diagnosticEvents").inner_text()
    for stage in (
        "收到信令",
        "ICE 收集",
        "桌面候选",
        "ICE 连接",
        "DTLS",
        "DataChannel 已打开",
        "首帧已绘制",
    ):
        assert stage in text
    for secret in (
        PASSWORD,
        "127.0.0.1",
        "a=ice-",
        "a=candidate:",
        page.evaluate("live.link.id"),
    ):
        assert secret not in text
    page.locator("#diagnostics [data-close]").click()
    page.locator("#release").click()
    page.locator("#openDiagnostics").click()
    pw.expect(page.locator("#diagnosticEvents")).to_contain_text("首帧已绘制")
    assert not desktop.events


def test_no_webrtc_in_browser_explains_zero_bytes(page, console):
    origin, desktop = console
    page.add_init_script(
        "Object.defineProperty(window,'RTCPeerConnection',{value:undefined});"
    )
    page.goto(origin)
    page.get_by_label("访问口令").fill(PASSWORD)
    page.get_by_role("button", name="登录", exact=True).click()
    page.locator("#acquire").click()
    page.locator("#openDiagnostics").click()
    pw.expect(page.locator("#diagnosticFailure")).to_contain_text(
        "未提供 RTCPeerConnection"
    )
    pw.expect(page.locator("#picture")).to_have_attribute(
        "aria-disabled", "false", timeout=8000
    )
    assert page.evaluate("valid() && live.link.route==='WS'")
    assert not desktop.events


def test_relay_bytes_only_extend_network_watchdog(page, console):
    origin, _ = console
    page.goto(origin)
    result = page.evaluate("""() => {
      const display = new LiveScreen(null, null, {onState: () => {}});
      const now = performance.now();
      const link = display.link = {
        pc:{connectionState:'connected'}, channel:{readyState:'open',send:() => {}},
        frame:{frame_id:'old',controllable:true}, paintedVersion:1,
        ready:true, probed:now-5000, sampled:now-5000, last:now,
        bytes:0, totalBytes:0, firstPing:now-6000
      };
      let disconnected = false;
      display.lost = () => { disconnected = true; };
      display.receive(link,new Uint8Array([5,10,20]));
      display.tick(link);
      const before = [disconnected, display.valid('old')];
      link.lastChunkAt = now-4600;
      display.tick(link);
      return [...before, disconnected];
    }""")
    assert result == [False, False, True]
