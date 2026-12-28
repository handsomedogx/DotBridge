"""Portable uses the real binary channels on synthetic pixels and loopback TLS."""

import os
import time
from dataclasses import replace
from urllib.parse import urlsplit

import pytest
from test_api import PASSWORD, Desktop, browser, login

from app.core.config import Settings
from app.main import create_app
from app.portable.store import hash_password


def portable(settings, **options):
    return replace(
        settings,
        password=hash_password(settings.password),
        portable=True,
        rtc_enabled=False,
        **options,
    )


def test_disabled_rtc_is_enforced_even_for_the_controller(monkeypatch):
    def forbidden(*args):
        pytest.fail("Disabled RTC must not allocate ICE or TURN resources")

    monkeypatch.setattr("app.api.routes.resolve_turn", forbidden)
    monkeypatch.setattr("app.api.routes.LiveStream", forbidden)
    settings = portable(Settings(password=PASSWORD, port=8765))
    app = create_app(settings, adapter=Desktop())
    paths = {
        "config": {},
        "prepare": {"transport": "udp"},
        "cancel": {"reservation": "unused"},
        "offer": {"sdp": "unused"},
    }
    with browser(app) as tab:
        for path, body in paths.items():
            assert tab.post("/api/live/" + path, json=body).status_code == 401
        login(tab)
        tab.post("/api/control/acquire", json={}).raise_for_status()
        status = tab.get("/api/status").raise_for_status().json()
        assert status["portable"] and not status["rtc_enabled"]
        assert status["profiles"][status["default_mode"]] == {"fps": 8, "mbps": 2}
        for path, body in paths.items():
            response = tab.post("/api/live/" + path, json=body)
            assert response.status_code == 403
            assert response.json() == {"detail": "rtc_disabled"}


@pytest.mark.parametrize(
    "block_ws, profile, route", [(False, "ai", "WSS"), (True, "balanced", "HTTPS")]
)
def test_portable_browser_routes(monkeypatch, block_ws, profile, route):
    pw = pytest.importorskip("playwright.sync_api")
    from tools import target_lab
    from tools.sync63 import INSTRUMENT, RED, Panel, Source, check, wait

    def build(settings, **kwargs):
        # Exercise the fallback even when long-term reconnects are disabled.
        return create_app(
            portable(settings, default_mode=profile, recover=not block_ws), **kwargs
        )

    monkeypatch.setattr(target_lab, "create_app", build)
    panel = Panel()
    paths, attempts = [], []

    def observe(request):
        path = urlsplit(request.url).path
        paths.append(path)
        if path == "/api/live/connect":
            attempts.append(request.post_data_json["transport"])

    with (
        target_lab.server(panel, lambda d: Source(panel, d)) as (origin, password, pin),
        pw.sync_playwright() as playwright,
    ):
        executable = os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH")
        try:
            client = playwright.chromium.launch(
                executable_path=executable,
                args=[
                    "--ignore-certificate-errors-spki-list=" + pin,
                    "--no-proxy-server",
                ],
            )
        except pw.Error as exc:
            if not executable and "Executable doesn't exist" in str(exc):
                pytest.skip("Install Playwright Chromium or specify Edge")
            raise
        try:
            page = client.new_page(viewport={"width": 1440, "height": 960})
            page.set_default_timeout(10000)
            page.route(
                "**/*",
                lambda r: (
                    r.continue_()
                    if r.request.url.startswith(origin + "/")
                    else r.abort()
                ),
            )
            page.on("request", observe)
            page.add_init_script("""window.iceAttempts = 0;
                window.RTCPeerConnection = class {
                  constructor() { window.iceAttempts++; throw Error('RTC disabled'); }
                };""")
            if block_ws:
                page.add_init_script("""window.WebSocket = new Proxy(WebSocket, {
                    construct() { throw new DOMException('WSS disabled'); }
                });""")
            page.goto(origin)
            assert "V6.4 Portable" in page.title()
            page.fill("#password", password)
            page.click("#login [type=submit]")
            page.locator("#acquire").wait_for()
            assert page.locator("#compatMode").is_hidden()
            assert page.locator("#streamProfile").input_value() == profile
            page.click("#openDiagnostics")
            assert page.locator("#connectionMode").input_value() == "compat"
            assert page.evaluate("""[...$('connectionMode').options]
                .filter(o => !o.hidden || !o.disabled).map(o => o.value)""") == [
                "compat",
                "https",
            ]
            page.click("#diagnostics [data-close]")
            page.evaluate(INSTRUMENT)
            start = time.perf_counter()
            page.click("#acquire")
            check(page, panel)
            elapsed = round((time.perf_counter() - start) * 1000)
            assert page.evaluate("live.link.route") == route
            assert page.evaluate("live.link.options.profile") == profile
            assert attempts == (["ws", "http"] if block_ws else ["ws"])
            panel.value = RED
            wait(lambda: page.evaluate("probe.synced() && probe.rgb()==='ff0000'"))
            check(page, panel)
            assert page.evaluate("frame.base_frame_id !== null")
            initial_opens = panel.opens
            page.click("#syncLatest")
            check(page, panel)
            assert panel.opens > initial_opens
            assert page.evaluate("frame.base_frame_id === null && !!frame.sync_id")

            # Fail one real long poll. With recovery enabled, also interrupt
            # the active WSS so this covers loss *after* the first baseline.
            page.route("**/api/live/poll", lambda r: r.abort(), times=1)
            if block_ws:
                wait(
                    lambda: page.evaluate(
                        "!live.link && live.events.at(-1)?.event==='已暂停重试'"
                    )
                )
                assert attempts == ["ws", "http"]
            else:
                page.evaluate("live.link.channel.close()")
                wait(
                    lambda: page.evaluate(
                        "live.link?.route==='HTTPS' && probe.synced()"
                    )
                )
                check(page, panel)
                assert page.evaluate("live.link.route==='HTTPS'")
                assert attempts == ["ws", "http", "http"]
            page.click("#emergency" if block_ws else "#release")
            wait(lambda: page.evaluate("!mine() && !live.link && !frame"))
            assert page.evaluate("!window.iceAttempts")
            page.reload()
            page.locator("#acquire").wait_for()
            assert page.evaluate(
                "!mine() && !live.link && !frame && !window.iceAttempts"
            )
            assert paths.count("/api/control/acquire") == 1
            for endpoint in ("config", "prepare", "offer", "cancel"):
                assert "/api/live/" + endpoint not in paths
            assert not panel.clicks
            print(f"{route} acquire through verified pixels and ACK: {elapsed} ms")
        finally:
            client.close()
