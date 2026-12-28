"""Test a forced TURN mode through the workbench, using generated pixels only."""

import argparse
import json
import secrets
import socket
import time
from datetime import UTC, datetime

from aiortc.rtcicetransport import parse_stun_turn_uri

from app.core.config import Settings, turn_transport
from app.main import create_app
from tools.check_ice import selected
from tools.lab import browser, serve, wait
from tools.synthetic import Capture, Desktop, verify_pixels


def measure(transport, source):
    # Never attach this probe to the active Windows bridge or its lease.
    if not source.cf_turn_key_id:
        source.ice_plan("relay", transport)
    report = {"utc": datetime.now(UTC).isoformat(), "mode": transport, "ok": False}
    desktop = Desktop()
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        settings = Settings(
            password=secrets.token_urlsafe(),
            port=sock.getsockname()[1],
            cf_turn_key_id=source.cf_turn_key_id,
            cf_turn_key_api_token=source.cf_turn_key_api_token,
            stun_url=source.stun_url,
            turn_url=source.turn_url,
            turn_tcp_url=source.turn_tcp_url,
            turn_tls_url=source.turn_tls_url,
            turn_user=source.turn_user,
            turn_credential=source.turn_credential,
            turn_expires_at=source.turn_expires_at,
        )
        app = create_app(
            settings, adapter=desktop, capture_factory=lambda d: Capture(desktop, d)
        )
        with serve(app, sock), browser() as page:
            offers = []

            def record(req):
                if req.url.endswith("/api/live/offer"):
                    body = req.post_data_json
                    offers.append([body["route"], body.get("transport")])

            def ports(response):
                if response.url.endswith("/api/live/config") and response.ok:
                    for server in response.json()["iceServers"]:
                        url = server["urls"]
                        if url.startswith("turn") and turn_transport(url) == transport:
                            report["port"] = parse_stun_turn_uri(url)["port"]

            page.on("response", ports)
            page.on("request", record)
            page.goto(f"http://127.0.0.1:{settings.port}/")
            page.fill("#password", settings.password)
            page.click("#login [type=submit]")
            page.click("#openDiagnostics")
            page.select_option("#connectionMode", transport)
            page.click("#applyConnection")
            page.click("#diagnostics [data-close]")
            start = time.monotonic()
            page.click("#acquire")
            page.click("#openDiagnostics")
            try:
                wait(
                    lambda: (
                        page.evaluate("""() => (!live.link && live.events.some(e=>e.error)) ||
                  (valid() && live.link.route==='TURN' && live.link.bps>0)""")
                    ),
                    40,
                )
                if page.evaluate("valid()"):
                    report["ready_ms"] = round((time.monotonic() - start) * 1000)
                    verify_pixels(page, desktop)
                    old = page.evaluate("frame.frame_id")
                    desktop.value += 1
                    wait(
                        lambda: page.evaluate(
                            "id => valid() && frame.base_frame_id===id", old
                        )
                    )
                    verify_pixels(page, desktop)
                    wait(lambda: page.evaluate("live.link?.confirmed"), 7)
                    page.wait_for_timeout(350)
                    stats = report["stats"] = selected(page)
                    report["browser_relay_protocol"] = stats["relay_protocol"]
                    report["image_and_patch_verified"] = True
                    report["ok"] = (
                        offers == [["relay", transport]]
                        and stats["candidates"] == ["relay", "relay"]
                        and (not source.cf_turn_key_id or stats["public_relays"] == 2)
                        and report["browser_relay_protocol"] == transport
                    )
            except TimeoutError:
                report["timeout"] = True
            finally:
                report["offers"] = offers
                report["events"] = page.evaluate("live.events")
                page.click("#diagnostics [data-close]")
                page.click("#release")
                wait(lambda: not desktop.open)
                assert not desktop.clicks
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("transport", choices=("udp", "tcp", "tls"))
    args = parser.parse_args()
    result = measure(args.transport, Settings.load())
    print(json.dumps(result, ensure_ascii=False, indent=2))
    raise SystemExit(0 if result["ok"] else 1)
