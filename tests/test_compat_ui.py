"""Workbench mode and stats UI with a mock media channel and fake desktop."""

import pytest
from test_api import PASSWORD

pw = pytest.importorskip("playwright.sync_api")
pytest_plugins = ["test_console"]


def login_compat(page, origin, *, available=True):
    # Scope this test to UI events, independent of ICE or WAN availability.
    script = """
        class LiveScreen {
          constructor(canvas, pointer, callbacks) {
            Object.assign(this, callbacks);
            this.supportsCompat = ENABLED;
            this.mode = 'auto';
            this.changes = [];
          }
          setMode(mode) {
            this.mode = mode;
            this.changes.push(mode);
            this.onDiagnostics({events:[],mode,available:[],stage:'测试连接'});
          }
          valid() { return false; }
          start() { this.onState({state:'connecting',route:'—'}); }
          stop() {}
        }
    """
    page.route(
        "**/static/live.js",
        lambda route: route.fulfill(
            status=200,
            content_type="text/javascript",
            body=script.replace("ENABLED", "true" if available else "false"),
        ),
    )
    page.goto(origin)
    page.get_by_label("访问口令").fill(PASSWORD)
    page.get_by_role("button", name="登录", exact=True).click()
    page.locator("#acquire").wait_for()


def test_compat_selection_and_lease(page, console):
    origin, desktop = console
    posts = []
    page.on(
        "request", lambda req: posts.append(req.url) if req.method == "POST" else None
    )
    login_compat(page, origin)
    toggle = page.get_by_role("button", name="兼容模式", exact=True)
    pw.expect(toggle).to_have_attribute("aria-pressed", "false")
    toggle.click()
    pw.expect(toggle).to_have_attribute("aria-pressed", "true")
    page.click("#openDiagnostics")
    choice = page.locator("#connectionMode")
    assert choice.input_value() == "compat"
    pw.expect(choice.locator("option[value='udp']")).to_be_disabled()
    pw.expect(choice.locator("option[value='compat']")).to_be_enabled()
    pw.expect(choice.locator("option[value='https']")).to_be_enabled()
    page.select_option("#connectionMode", "https")
    page.click("#applyConnection")
    pw.expect(page.locator("#diagnosticConfig")).to_contain_text("仅 HTTP 差分")
    assert "TURN" not in page.locator("#diagnosticConfig").inner_text()
    assert posts == [origin + "/api/login"]
    page.click("#diagnostics [data-close]")
    page.click("#acquire")
    pw.expect(page.locator("#release")).to_be_enabled()
    pw.expect(toggle).to_be_enabled()
    page.evaluate("() => { press = {id:'old'}; uncertain = true; }")
    toggle.click()
    pw.expect(toggle).to_have_attribute("aria-pressed", "false")
    assert page.evaluate("press === null && uncertain")
    toggle.click()
    assert page.evaluate("live.changes") == ["compat", "https", "auto", "compat"]
    page.evaluate("() => { pending = true; render(); }")
    pw.expect(toggle).to_be_disabled()
    pw.expect(page.locator("#emergency")).to_be_enabled()
    with page.expect_response("**/api/control/stop"):
        page.click("#emergency")
    assert posts == [
        origin + "/api/login",
        origin + "/api/control/acquire",
        origin + "/api/control/stop",
    ]
    assert not desktop.events


def test_compat_routes_and_layout(page, console):
    origin, desktop = console
    login_compat(page, origin)
    for route in ("WS", "WSS", "HTTP", "HTTPS"):
        page.evaluate(
            """route => {
            streamMetrics({ state:'live', route, fps:5, bps:3584, totalBytes:4194304,
                candidates:['relay','host'], protocol:'udp', relayProtocol:'tls',
                turnEnabled:true, iceRtt:80, rtt:42.2 });
        }""",
            route,
        )
        pw.expect(page.locator("#streamRoute")).to_have_text("兼容 " + route)
        pw.expect(page.locator("#streamDelay")).to_have_text("RTT 42 ms")
        pw.expect(page.locator("#streamRate")).to_have_text("↑ 3.50 KiB/s")
        pw.expect(page.locator("#streamTotal")).to_have_text("累计 4.00 MiB")
        hint = page.locator("#streamStats").get_attribute("title")
        assert not any(word in hint for word in ("TURN", "ICE", "relay"))
        assert ("Cloudflare Tunnel" in hint) == (route in ("WSS", "HTTPS"))
        assert ("扣除服务端等待" in hint) == route.startswith("HTTP")
    page.click("#compatMode")
    page.evaluate("$('openDiagnostics').classList.add('hasFailure')")
    for width in (560, 760, 941, 960, 1024, 1041, 1111, 1230, 1301, 1440, 1920):
        page.set_viewport_size({"width": width, "height": 800})
        assert page.evaluate("""() => {
            const bar = document.querySelector('.bar');
            return bar.scrollWidth <= bar.clientWidth + 1 &&
                ['compatMode','openDiagnostics','emergency','acquire','release'].every(id => {
                    const el = $(id), b = el.getBoundingClientRect();
                    return b.left >= 0 && b.right <= innerWidth && b.width > 0 &&
                        el.scrollWidth <= el.clientWidth + 1 &&
                        el.contains(document.elementFromPoint(b.x+b.width/2,b.y+b.height/2));
                });
        }"""), width
    assert not desktop.events


def test_old_transport_keeps_legacy_controls(page, console):
    origin, _ = console
    login_compat(page, origin, available=False)
    pw.expect(page.locator("#compatMode")).to_be_hidden()
    page.click("#openDiagnostics")
    choice = page.locator("#connectionMode")
    pw.expect(choice.locator('option[value="auto"]')).to_be_enabled()
    for mode in ("compat", "https"):
        assert choice.locator(f'option[value="{mode}"]').evaluate(
            "opt=>opt.hidden && opt.disabled"
        )
