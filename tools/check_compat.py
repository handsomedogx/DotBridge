"""Edge + generated 1920x1080 desktop, no Windows input, .env or fixed ports.

python -m tools.check_compat --cases compat https --still 60
python -m tools.check_compat --cases no-rtc zero-ice blocked-ws
python -m tools.check_compat --tunnel --cases compat https --quick
Only --tunnel publishes a temporary, synthetic-only Quick Tunnel. Output is JSON.
"""

import argparse
import hashlib
import json
import logging
import os
import random
import secrets
import socket
import threading
import time
from collections import Counter
from contextlib import contextmanager, nullcontext
from datetime import UTC, datetime
from urllib.parse import urlsplit

from PIL import Image
from playwright.sync_api import Error, sync_playwright

from app.core.config import Settings
from app.main import HOST, create_app
from app.tunnel import quick_tunnel
from tools.lab import serve, wait
from tools.synthetic import Capture, Desktop, reject_old, scene

CASES = ("compat", "https", "no-rtc", "zero-ice", "blocked-ws", "zero-ice-blocked-ws")


class Screen(Desktop):
    def __init__(self):
        super().__init__()
        # Model the size of an ordinary desktop PNG and force multi-frame WS
        # delivery. The texture never intersects the changing counter.
        self.texture = Image.frombytes(
            "RGB", (384, 294), random.Random(7).randbytes(384 * 294 * 3)
        )

    def device(self):
        device = super().device()
        for rect in (device["screen"], device["monitors"][0]):
            rect.update(width=1920, height=1080)
        return device


class TexturedCapture(Capture):
    def poll(self, timeout_ms):
        initial = self.last is None
        changes, pointer = super().poll(timeout_ms)
        if initial:
            changes[0][2].paste(self.desktop.texture, (460, 100))
        return changes, pointer


def verify_pixels(page, desktop):
    expected = scene(desktop.device()["screen"], desktop.value)
    expected.paste(desktop.texture, (460, 100))
    digest = page.evaluate("""async () => {
        const c = $('screen');
        const pixels = c.getContext('2d').getImageData(0,0,c.width,c.height).data;
        return Array.from(new Uint8Array(await crypto.subtle.digest('SHA-256',pixels)));
    }""")
    assert bytes(digest) == hashlib.sha256(expected.convert("RGBA").tobytes()).digest()


@contextmanager
def server(external):
    desktop = Screen()
    with socket.socket() as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        sock.bind((HOST, 0))
        port = sock.getsockname()[1]
        settings = Settings(
            password=secrets.token_urlsafe(40), port=port, lease_ttl=180
        )
        with quick_tunnel(port, None) if external else nullcontext() as public:
            app = create_app(
                settings,
                adapter=desktop,
                public_origin=public,
                capture_factory=lambda device: TexturedCapture(desktop, device),
            )
            with serve(app, sock):
                try:
                    yield public or f"http://{HOST}:{port}", settings.password, desktop
                finally:
                    desktop.resume.set()


def instrument(page, case, counts):
    # Preserve a real Edge ICE gather in zero-ice, but expose no local candidates.
    if case == "no-rtc":
        page.add_init_script(
            "Object.defineProperty(window,'RTCPeerConnection',{value:undefined})"
        )
    elif case.startswith("zero-ice"):
        page.add_init_script(
            r"""(() => {
          const Peer = window.RTCPeerConnection;
          window.RTCPeerConnection = class extends Peer {
            constructor(...args) {
              super(...args);
              this.addEventListener('icecandidate', e => {
                if (e.candidate) e.stopImmediatePropagation();
              });
            }
            get localDescription() {
              const desc = super.localDescription;
              if (!desc) return desc;
              window.strippedICE = true;
              return {type:desc.type,sdp:desc.sdp.replace(/^a=candidate:.*\r?\n/gm,'')};
            }
          };
        })()"""
        )
    if case.endswith("blocked-ws"):
        page.add_init_script("""window.WebSocket = new Proxy(WebSocket,{construct() {
          window.deniedWS = true;
          throw new DOMException('Simulated unavailable socket','NetworkError');
        }})""")

    def response(res):
        path = urlsplit(res.url).path
        if path == "/api/live/connect":
            counts["connects"] += 1
            counts["last_connect_status"] = res.status
        if path == "/api/live/poll" and res.ok:
            counts["poll"] += 1
            if (
                res.request.method == "POST"
                and "application/octet-stream" in res.headers.get("content-type", "")
            ):
                counts["binary_poll"] += 1
        if path in ("/api/live/prepare", "/api/screen", "/api/observe", "/api/tree"):
            counts["unexpected"] += 1

    def socket_open(ws):
        if urlsplit(ws.url).path == "/api/live/ws":
            counts["ws"] += 1

            def received(data):
                if isinstance(data, bytes):
                    counts["binary_ws"] += 1

            ws.on("framereceived", received)

    page.on("response", response)
    page.on("websocket", socket_open)


def dashboard(page, origin, password, case, report):
    report["stage"] = "dashboard"
    for delay in (8000, 4000, 8000) if origin.startswith("https") else (0,):
        page.wait_for_timeout(delay)
        try:
            res = page.goto(origin, timeout=12000)
            if res and res.ok and page.url == origin + "/":
                break
        except Error:
            continue
    else:
        raise RuntimeError("dashboard unavailable")
    report["stage"] = "login"
    page.fill("#password", password)
    page.click("#login [type=submit]")
    page.locator("#acquire").wait_for()
    if case in ("compat", "https", "blocked-ws"):
        report["stage"] = "selector"
        page.click("#openDiagnostics")
        page.select_option("#connectionMode", "https" if case == "https" else "compat")
        page.click("#applyConnection")
        page.click("#diagnostics [data-close]")
    page.evaluate("""() => {
        window.paints=[];
        const draw = live.onFrame;
        live.onFrame = meta => {
          paints.push({at:performance.now(),bytes:meta.image_bytes,full:meta.base_frame_id===null,
            encoding:meta.encoding,session:meta.session_id});
          draw(meta);
        };
        $('acquire').addEventListener('click',()=>window.began=performance.now(),{once:true,capture:true});
    }""")
    report["stage"] = "first frame"
    page.click("#acquire")


def static_and_patch(page, desktop, report, still):
    report["stage"] = "still"
    before = desktop.polls
    start = page.evaluate("[paints.length,live.link.totalBytes,performance.now()]")
    page.wait_for_timeout(still * 1000)
    report.update(
        page.evaluate(
            """([n,b,t]) => ({
       still_ms: Math.round(performance.now()-t),
       still_wire_bytes:live.link.totalBytes-b,
       still_image_bytes:paints.slice(n).reduce((s,f)=>s+f.bytes,0),
       still_versions:paints.length-n
    })""",
            start,
        )
    )
    report["still_polls"] = desktop.polls - before
    assert report["still_versions"] == report["still_image_bytes"] == 0
    assert report["still_polls"] > 0 and page.evaluate("valid()")
    report["stage"] = "timed patch"
    old = page.evaluate("frame.frame_id")
    timer = threading.Timer(0.4, lambda: setattr(desktop, "value", desktop.value + 1))
    timer.start()
    timer.join()
    wait(lambda: page.evaluate("id=>valid() && frame.base_frame_id===id", old), 15)
    verify_pixels(page, desktop)
    assert page.evaluate("frame.regions.map(r=>r.slice(0,4))") == [[48, 24, 184, 32]]
    report["patch_png_bytes"] = page.evaluate("frame.image_bytes")
    report["stage"] = "reject old frame"
    reject_old(page, old)
    report["old_rejected_409"] = True


def faults(page, desktop, report):
    report["stage"] = "pause"
    prior = page.evaluate("paints.length")
    desktop.resume.clear()
    try:
        began = time.monotonic()
        wait(
            lambda: (
                page.evaluate("""!valid() && $('captureState').dataset.state==='stale'
                     && $('picture').getAttribute('aria-disabled')==='true'""")
            )
        )
        report["stale_ms"] = round((time.monotonic() - began) * 1000)
        probe = page.evaluate("live.link.probed")
        wait(lambda: page.evaluate("n=>live.link?.probed>n", probe), 6)
        reject_old(page, page.evaluate("frame.frame_id"))
        report["paused_live_pong_and_409"] = True
    finally:
        desktop.resume.set()
    report["stage"] = "capture recovery"
    wait(
        lambda: page.evaluate(
            "n=>valid() && frame.lossless && paints.slice(n).some(p=>p.full)", prior
        ),
        20,
    )
    verify_pixels(page, desktop)
    report["stage"] = "command"
    old = page.evaluate("frame.frame_id")
    with page.expect_response("**/api/execute") as receipt:
        page.evaluate("send({type:'click',x:60,y:32})")
    result = receipt.value.json()
    assert (
        result["status"] == "sent"
        and result["frame"] is None
        and not result["captured"]
    )
    wait(lambda: page.evaluate("id=>valid() && frame.base_frame_id===id", old))
    verify_pixels(page, desktop)
    report["stage"] = "disconnect"
    session = page.evaluate("frame.session_id")
    if report["route"] in ("WS", "WSS"):
        page.evaluate("live.link.channel.close()")
    else:
        page.route("**/api/live/poll", lambda route: route.abort(), times=1)
    wait(
        lambda: page.evaluate(
            """id=>valid() && frame.session_id!==id &&
                frame.lossless && paints.find(p=>p.session===frame.session_id)?.full""",
            session,
        ),
        25,
    )
    verify_pixels(page, desktop)
    report["reconnected_route"] = page.evaluate("live.link.route")
    assert report["reconnected_route"] in ("HTTP", "HTTPS")
    assert desktop.clicks == [[60, 32]]
    report["recovered_full_clicks"] = len(desktop.clicks)


def run(page, origin, password, desktop, report, still, quick):
    case = report["case"]
    counts = report["requests"] = Counter()
    instrument(page, case, counts)
    dashboard(page, origin, password, case, report)
    wait(lambda: page.evaluate("valid() && frame.lossless && !!live.link?.route"), 30)
    verify_pixels(page, desktop)
    report.update(
        page.evaluate("""() => ({
      route:live.link.route,first_ms:Math.round(paints[0].at-began),
      first_image_bytes:paints[0].bytes, first_encoding:paints[0].encoding,
      lossless_ms:Math.round(paints.at(-1).at-began),
      through_lossless_bytes:paints.reduce((s,f)=>s+f.bytes,0),size:[frame.width,frame.height]
    })""")
    )
    assert page.evaluate("paints[0].full") and report["size"] == [1920, 1080]
    websocket = case != "https" and not case.endswith("blocked-ws")
    expected = "WS" if websocket else "HTTP"
    assert report["route"] == expected + ("S" if origin.startswith("https") else "")
    if case.startswith("zero-ice"):
        assert page.evaluate("window.strippedICE===true")
    if case.endswith("blocked-ws"):
        assert page.evaluate("window.deniedWS===true")
    if case == "https":
        assert counts["ws"] == 0
    assert 0 < report["first_image_bytes"] <= 162500
    assert report["through_lossless_bytes"] > 300_000
    assert counts["binary_ws"] > 1 if websocket else counts["binary_poll"] > 0
    assert counts["connects"] > 0 and counts["last_connect_status"] == 200
    static_and_patch(page, desktop, report, still)
    assert not desktop.clicks
    if not quick:
        faults(page, desktop, report)
    report["stage"] = "stop"
    with page.expect_response("**/api/control/stop") as stop:
        page.click("#emergency")
    assert stop.value.ok
    wait(lambda: not desktop.open and page.evaluate("!live.link && !frame && !mine()"))
    polls = desktop.polls
    desktop.value += 1
    page.wait_for_timeout(500)
    assert polls == desktop.polls and not desktop.trees and counts["unexpected"] == 0
    assert len(desktop.clicks) == int(not quick)
    report.update(
        stopped=True, unexpected_requests=counts["unexpected"], stage="passed"
    )


def run_case(browser, case, args):
    report = {"case": case, "stage": "startup"}
    try:
        with server(args.tunnel) as (origin, password, desktop):
            page = browser.new_page(
                viewport={"width": 1440, "height": 960}, device_scale_factor=1.25
            )
            try:
                page.set_default_timeout(25000 if args.tunnel else 10000)
                run(page, origin, password, desktop, report, args.still, args.quick)
            finally:
                page.close()
    except Exception as exc:  # noqa: BLE001 - browser messages may carry private URLs
        report["failure"] = type(exc).__name__
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cases", nargs="+", choices=CASES, default=CASES)
    parser.add_argument(
        "--still", type=int, default=3, choices=range(1, 91), metavar="1..90"
    )
    parser.add_argument(
        "--quick", action="store_true", help="Skip pause, click and disconnect checks"
    )
    parser.add_argument(
        "--tunnel",
        action="store_true",
        help="Use a temporary synthetic-only Quick Tunnel",
    )
    parser.add_argument(
        "--proxy",
        action="store_true",
        help="Use an existing loopback HTTPS_PROXY for the test browser",
    )
    args = parser.parse_args()
    proxy = None
    if args.proxy:
        address = urlsplit(os.environ.get("HTTPS_PROXY", ""))
        if (
            not args.tunnel
            or address.scheme != "http"
            or address.hostname not in {"127.0.0.1", "localhost"}
            or not address.port
        ):
            parser.error("--proxy needs --tunnel and an existing loopback HTTP proxy")
        proxy = {"server": f"http://{address.hostname}:{address.port}"}
    logging.disable(logging.CRITICAL)
    result = {
        "utc": datetime.now(UTC).isoformat(),
        "generated_pixels_only": True,
        "cloudflare": args.tunnel,
        "proxy": args.proxy,
        "quick": args.quick,
        "runs": [],
    }
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel="msedge", headless=True, proxy=proxy)
            result["edge"] = browser.version
            try:
                result["runs"] = [run_case(browser, case, args) for case in args.cases]
            finally:
                browser.close()
    except Exception as exc:  # noqa: BLE001 - redact untrusted browser errors
        result["failure"] = type(exc).__name__
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if "failure" in result or any(
        row["stage"] != "passed" or "failure" in row for row in result["runs"]
    ):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
