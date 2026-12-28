"""Headless Edge integration checks on a generated screen only.

Run python -m tools.synthetic [--tunnel]. The optional flag also exercises
Quick Tunnel signaling after local checks. All WebRTC endpoints stay on this PC.
For a failed Quick Tunnel dashboard load run with --tunnel --retry-https.
Times start at acquisition (first frame) or UI send (actions), end at the
post-draw callback, and use nearest-rank percentiles. Bytes count PNG only.
"""

import argparse
import hashlib
import json
import logging
import math
import os
import random
import re
import secrets
import socket
import threading
import time
from contextlib import contextmanager, nullcontext
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

import uvicorn
from PIL import Image, ImageDraw
from playwright.sync_api import sync_playwright

from app.core.config import Settings
from app.main import HOST, create_app
from app.tunnel import quick_tunnel
from tools.turn import local_turn

REPORT = Path(__file__).resolve().parents[1] / "docs" / "synthetic.json"
RECT = (48, 24, 232, 56)


def patch(value):
    image = Image.new("RGB", (184, 32), (44, 111, 163))
    ImageDraw.Draw(image).text(
        (8, 6), f"Local counter {value}", fill="white", font_size=16
    )
    return image


def scene(screen, value):
    image = Image.new("RGB", (screen["width"], screen["height"]), (30, 41, 59))
    # Deterministic texture forces the key frame across multiple SCTP messages.
    image.paste(
        Image.frombytes("RGB", (128, 128), random.Random(6).randbytes(128 * 128 * 3)),
        (0, 80),
    )
    image.paste(patch(value), RECT)
    return image


class Desktop:
    """No Windows calls. The entire input surface is an in-memory counter."""

    def __init__(self):
        self.dpi = 96
        self.value = self.polls = self.trees = self.open = 0
        self.clicks = []
        self.resume = threading.Event()
        self.resume.set()

    def device(self):
        monitors = [
            {
                "x": 0,
                "y": 0,
                "width": 800,
                "height": 450,
                "primary": True,
                "dpi_x": 96,
                "dpi_y": 96,
            }
        ]
        if self.dpi == 96:
            screen = {"x": 0, "y": 0, "width": 800, "height": 450}
        else:
            monitors.append(
                {
                    "x": -640,
                    "y": -90,
                    "width": 640,
                    "height": 540,
                    "primary": False,
                    "dpi_x": self.dpi,
                    "dpi_y": self.dpi,
                }
            )
            screen = {"x": -640, "y": -90, "width": 1440, "height": 540}
        return {
            "name": "Synthetic",
            "os": "Test",
            "screen": screen,
            "monitors": monitors,
        }

    def focus(self):
        return (1, 2, 3)

    def accessibility(self, *_):
        self.trees += 1
        return {"window": "Synthetic", "status": "ok", "nodes": []}

    def click(self, x, y, button, count):
        self.clicks.append([x, y])
        self.value += 1


class Capture:
    def __init__(self, desktop, device):
        self.desktop = desktop
        self.screen = device["screen"]
        self.last = None
        desktop.open += 1

    def close(self):
        self.desktop.open -= 1

    def poll(self, timeout_ms):
        if not self.desktop.resume.wait(12):
            raise RuntimeError("Synthetic capture paused too long")
        self.desktop.polls += 1
        value = self.desktop.value
        old, self.last = self.last, value
        if old is None:
            return [(0, 0, scene(self.screen, value))], None
        if old != value:
            return [(*RECT[:2], patch(value))], None
        time.sleep(timeout_ms / 1000)
        return [], None


@contextmanager
def serve(desktop, relay, external, report):
    with (
        socket.socket() as sock,
        local_turn() if relay else nullcontext(("", "", "")) as turn,
    ):
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        sock.bind((HOST, 0))
        port = sock.getsockname()[1]
        settings = Settings(
            secrets.token_urlsafe(48),
            port=port,
            turn_url=turn[0],
            turn_user=turn[1],
            turn_credential=turn[2],
            ice_policy="relay" if relay else "all",
        )
        report["stage"] = "tunnel registration" if external else "server"
        with quick_tunnel(port, None) if external else nullcontext() as public:
            app = create_app(
                settings,
                adapter=desktop,
                public_origin=public,
                capture_factory=lambda device: Capture(desktop, device),
            )
            server = uvicorn.Server(
                uvicorn.Config(
                    app,
                    access_log=False,
                    log_level="critical",
                    proxy_headers=False,
                    ws="websockets-sansio",
                    ws_max_size=512,
                    ws_per_message_deflate=False,
                    timeout_graceful_shutdown=3,
                )
            )
            thread = threading.Thread(
                target=server.run, kwargs={"sockets": [sock]}, daemon=True
            )
            thread.start()
            try:
                for _ in range(500):
                    if server.started:
                        break
                    time.sleep(0.01)
                assert server.started
                yield public or f"http://{HOST}:{port}", settings.password
            finally:
                desktop.resume.set()
                server.should_exit = True
                thread.join(7)
                assert not thread.is_alive()


def verify_pixels(page, desktop):
    expected = scene(desktop.device()["screen"], desktop.value).convert("RGBA")
    digest = page.evaluate("""async () => {
        const canvas = $('screen');
        const data = canvas.getContext('2d').getImageData(0,0,canvas.width,canvas.height).data;
        return Array.from(new Uint8Array(await crypto.subtle.digest('SHA-256',data)));
    }""")
    assert bytes(digest) == hashlib.sha256(expected.tobytes()).digest()


def reject_old(page, old_id):
    result = page.evaluate(
        """async frame_id => {
        const response = await fetch('/api/execute', {
            method:'POST', headers:{'Content-Type':'application/json', 'X-CSRF-Token':csrf},
            body:JSON.stringify({frame_id, action_id:crypto.randomUUID(),
                actions:[{type:'click', x:60, y:32}], refresh:false})
        });
        return [response.status, (await response.json()).detail];
    }""",
        old_id,
    )
    assert result[0] == 409 and result[1] in (
        "stale_frame",
        "history_missing",
        "screen_changed",
        "target_changed",
    ), result


def wait_new(page, old_id, *, full=True):
    page.wait_for_function(
        """([id, full]) => valid() && frame.frame_id !== id &&
        (frame.base_frame_id === null) === full""",
        arg=[old_id, full],
    )
    return page.evaluate("frame.frame_id")


def resilience(page, desktop, report):
    report["stage"] = "base mismatch"
    old_id = page.evaluate("frame.frame_id")
    page.evaluate("""() => {
        // Desynchronize only the decoder cache. The server sends a real delta.
        live.link.frame.frame_id += '-lost';
    }""")
    desktop.value += 1
    old_id = wait_new(page, old_id)
    verify_pixels(page, desktop)
    report["base_mismatch_full_recovery"] = True

    report["stage"] = "display layout"
    for dpi in [120, 144]:
        desktop.dpi = dpi
        reject_old(page, old_id)
        old_id = wait_new(page, old_id)
        verify_pixels(page, desktop)
    assert page.evaluate(
        "[frame.screen.x,frame.screen.y,frame.width,frame.height]"
    ) == [-640, -90, 1440, 540]
    report["layout_and_dpi_full_recovery"] = [
        "800x450 @96",
        "1440x540 @96+120",
        "1440x540 @96+144",
    ]

    report["stage"] = "stalled capture"
    desktop.resume.clear()
    started = time.monotonic()
    page.wait_for_function("""() => $('captureState').dataset.state === 'stale' &&
        $('picture').getAttribute('aria-disabled') === 'true' && !valid()""")
    report["stale_ms"] = round((time.monotonic() - started) * 1000)
    probe = page.evaluate("live.link.probed")
    page.wait_for_function(
        "probe => live.link.probed > probe && live.link.channel.readyState === 'open'",
        arg=probe,
    )
    reject_old(page, old_id)
    desktop.resume.set()
    old_id = wait_new(page, old_id)
    verify_pixels(page, desktop)
    report["stale_with_live_pong_and_http_409"] = True

    report["stage"] = "scaled negative click, lost receipt"
    calls = len(desktop.clicks)
    area = page.locator("#screen").bounding_box()
    x, y = (
        round(area["x"] + area["width"] * 0.12),
        round(area["y"] + area["height"] * 0.1),
    )
    expected = [
        math.floor((x - area["x"]) * 1440 / area["width"]) - 640,
        math.floor((y - area["y"]) * 540 / area["height"]) - 90,
    ]
    assert max(expected) < 0

    def drop_reply(route):
        response = route.fetch()
        assert response.status == 200
        route.abort()

    page.route("**/api/execute", drop_reply, times=1)
    with page.expect_response("**/api/actions/*") as receipt:
        page.mouse.click(x, y)
    assert receipt.value.json()["status"] == "sent"
    assert desktop.clicks[calls:] == [expected]
    report["negative_click_physical"] = expected

    report["stage"] = "reconnect"
    session = page.evaluate("frame.session_id")
    page.evaluate("live.link.channel.close()")
    page.wait_for_function(
        """session => frame && frame.session_id !== session &&
        frame.base_frame_id === null && currentCanvas()""",
        arg=session,
    )
    verify_pixels(page, desktop)
    page.wait_for_timeout(1450)
    assert desktop.clicks[calls:] == [expected]
    report["lost_reply_receipt_recovered_clicks_after_reconnect"] = (
        len(desktop.clicks) - calls
    )


def test_case(page, desktop, origin, password, report, static_seconds):
    report["stage"] = "dashboard"
    # Newly issued Quick Tunnel hostnames may need time to propagate.
    delays = (
        (8000, 10000, 15000) if report.get("registration_proxy") else (0, 2000, 4000)
    )
    for delay in delays:
        page.wait_for_timeout(delay)
        try:
            response = page.goto(origin, timeout=12500)
        except Exception:
            if not report["cloudflare"] or delay == delays[-1]:
                raise
        else:
            if response.status == 200 or delay == delays[-1]:
                break
    report["http_status"] = response.status
    assert response.status == 200 and page.url == origin + "/"
    report["stage"] = "login"
    page.fill("#password", password)
    page.click("#login [type=submit]")
    page.wait_for_selector("#acquire")
    page.evaluate("""() => {
        window.events = [];
        $('acquire').addEventListener('click', () => window.t0 = performance.now(), {once:true});
        const update = live.onFrame;
        live.onFrame = meta => {
            events.push({at:performance.now(), bytes:meta.image_bytes});
            update(meta);
        };
    }""")
    report["stage"] = "signal and first frame"
    with page.expect_response("**/api/live/offer") as signaling:
        page.click("#acquire")
    report["offer_status"] = signaling.value.status
    assert signaling.value.status == 200
    page.wait_for_function("() => valid() && live.link.candidates?.length === 2")
    report["first_paint_ms"] = page.evaluate("Math.round(events[0].at - t0)")
    report["first_png_bytes"] = page.evaluate("events[0].bytes")
    report["selected_candidates"] = page.evaluate("live.link.candidates")
    assert ("relay" in report["selected_candidates"]) == report["relay"]
    if report["relay"]:
        assert report["selected_candidates"] == ["relay", "relay"]
    verify_pixels(page, desktop)
    assert desktop.trees == 0

    if static_seconds:
        report["stage"] = "still"
        start = desktop.polls
        page.wait_for_timeout(static_seconds * 1000)
        assert page.evaluate(
            "events.length === 1 && valid() && $('captureState').dataset.state === 'static'"
        )
        report["still_seconds"] = static_seconds
        report["still_polls"] = desktop.polls - start
        report["still_image_bytes_after_first"] = page.evaluate(
            "events.slice(1).reduce((a,e)=>a+e.bytes,0)"
        )

    report["stage"] = "timed text change"
    old_id = page.evaluate("frame.frame_id")
    timer = threading.Timer(0.4, lambda: setattr(desktop, "value", 1))
    timer.start()
    new_id = wait_new(page, old_id, full=False)
    timer.join()
    verify_pixels(page, desktop)
    assert not desktop.clicks and desktop.trees == 0
    assert page.evaluate("frame.regions[0].slice(0,4)") == [48, 24, 184, 32]
    report["timer_delta_png_bytes"] = page.evaluate("frame.image_bytes")

    report["stage"] = "command"
    times = []
    for _ in range(20):
        page.wait_for_function("() => !pending && valid()")
        with page.expect_response("**/api/execute") as response:
            page.evaluate(
                "() => { window.sentAt = performance.now(); send({type:'click',x:60,y:32}); }"
            )
        result = response.value.json()
        assert (
            result["status"] == "sent"
            and result["frame"] is None
            and not result["captured"]
        )
        new_id = wait_new(page, new_id, full=False)
        times.append(page.evaluate("Math.round(events.at(-1).at - sentAt)"))
        verify_pixels(page, desktop)
    assert desktop.clicks == [[60, 32]] * len(times)
    report["click_to_paint_ms"] = times
    report["p50_ms"], report["p95_ms"] = sorted(times)[9], sorted(times)[18]
    report["click_png_bytes"] = page.evaluate(
        "events.slice(2).reduce((a,e)=>a+e.bytes,0)"
    )
    report["command_with_independent_delta"] = True
    if not report["cloudflare"]:
        resilience(page, desktop, report)

    report["stage"] = "stop"
    with page.expect_response("**/api/control/stop") as response:
        page.click("#emergency")
    assert response.value.status == 200
    page.wait_for_function("() => !frame && !live.link && !mine()")
    page.wait_for_timeout(300)
    polls = desktop.polls
    desktop.value += 1
    page.wait_for_timeout(500)
    assert desktop.open == 0 and polls == desktop.polls
    assert desktop.trees == 0
    report["automatic_tree_reads"] = desktop.trees
    report["capture_closed_after_stop"] = True
    report["stage"] = "passed"


def run(browser, external, relay, still, *, registration_proxy=False):
    report = {"cloudflare": external, "relay": relay}
    if registration_proxy:
        report["registration_proxy"] = True
    desktop = Desktop()
    try:
        with serve(desktop, relay, external, report) as (origin, password):
            page = browser.new_page(
                viewport={"width": 1440, "height": 960}, device_scale_factor=1.25
            )
            try:
                page.set_default_timeout(25000 if external else 10000)
                test_case(page, desktop, origin, password, report, still)
            finally:
                page.close()
    except Exception as exc:
        # A Playwright exception may contain ephemeral URLs or request bodies.
        report["failure"] = type(exc).__name__
        if not external:
            print(report, flush=True)
            raise
        if match := re.search(r"net::ERR_[A-Z_]+", str(exc)):
            report["network_error"] = match.group()
        if "timed out" in str(exc):
            report["timeout"] = True
    print(json.dumps(report), flush=True)
    return report


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--tunnel", action="store_true")
    parser.add_argument(
        "--quick",
        action="store_true",
        help="Skip the 60 second still check and report file",
    )
    parser.add_argument(
        "--retry-https",
        action="store_true",
        help="Retry the last failed dashboard load using the registration proxy (loopback HTTPS_PROXY).",
    )
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    proxy = None
    if args.retry_https:
        if args.quick or not args.tunnel:
            parser.error("--retry-https requires --tunnel and a saved report")
        saved = json.loads(REPORT.read_text(encoding="utf-8"))
        previous = saved["runs"][-1]
        if not (
            previous.get("cloudflare")
            and previous.get("failure")
            and previous.get("stage") == "dashboard"
        ):
            parser.error("Only a failed Quick Tunnel dashboard load may be retried.")
        address = urlsplit(os.environ.get("HTTPS_PROXY", ""))
        if (
            address.hostname not in {"127.0.0.1", "localhost"}
            or address.scheme != "http"
            or not address.port
        ):
            parser.error("No local HTTPS_PROXY.")
        proxy = {"server": f"http://{address.hostname}:{address.port}"}
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="msedge", headless=True, proxy=proxy)
        try:
            if args.retry_https:
                retry = run(
                    browser, True, previous["relay"], 0, registration_proxy=True
                )
                retry["retry_utc"] = datetime.now(UTC).isoformat()
                saved["runs"].append(retry)
                REPORT.write_text(json.dumps(saved, indent=2) + "\n", encoding="utf-8")
                if retry.get("failure"):
                    raise SystemExit(1)
                return
            data = {
                "utc": datetime.now(UTC).isoformat(),
                "edge": browser.version,
                "content": "Generated pixels and input counter only",
                "network": "Same Windows host. Optional Cloudflare HTTPS signaling. Loopback TURN.",
                "runs": [],
            }
            for external in [False, True] if args.tunnel else [False]:
                for relay in (False, True):
                    still = 0 if args.quick or external or relay else 60
                    data["runs"].append(run(browser, external, relay, still))
                    if not args.quick:
                        REPORT.parent.mkdir(exist_ok=True)
                        REPORT.write_text(
                            json.dumps(data, indent=2) + "\n", encoding="utf-8"
                        )
            if any(run_result.get("failure") for run_result in data["runs"]):
                raise SystemExit(1)
        finally:
            browser.close()


if __name__ == "__main__":
    main()
