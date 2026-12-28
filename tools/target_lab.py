"""V6.1 target-validation lab. Default: synthetic WSS only, no desktop or input.

Run python -X utf8 -m tools.target_lab --real --case all --out docs/target-wss.json
on an idle single-monitor test desktop. Only this opt-in path uses DXGI and
real Windows input. It never connects to a persistent bridge or reads .env.
"""

import argparse
import asyncio
import base64
import ctypes as ct
import hashlib
import json
import math
import secrets
import socket
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from ctypes import wintypes as wt
from datetime import UTC, datetime, timedelta
from pathlib import Path

import uvicorn
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from playwright.sync_api import sync_playwright

from app.core.config import Settings
from app.main import HOST, create_app
from tools.apps import EDGE_TITLE, Target, click, find_window, node, target
from tools.lab import wait
from tools.synthetic import Capture, Desktop


def identity(directory):
    # Pin one ephemeral certificate in a disposable, loopback-only Edge process.
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "localhost")])
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(minutes=20))
        .add_extension(
            x509.SubjectAlternativeName([x509.DNSName("localhost")]), critical=False
        )
        .sign(key, hashes.SHA256())
    )
    pub = key.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    pin = base64.b64encode(hashlib.sha256(pub).digest()).decode("ascii")
    pem = serialization.Encoding.PEM
    certfile, keyfile = directory / "lab.pem", directory / "lab.key"
    certfile.write_bytes(cert.public_bytes(pem))
    keyfile.write_bytes(
        key.private_bytes(
            pem, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        )
    )
    return str(certfile), str(keyfile), pin


@contextmanager
def server(desktop, factory):
    with tempfile.TemporaryDirectory() as directory, socket.socket() as sock:
        cert, key, pin = identity(Path(directory))
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        for _ in range(32):
            port = 20000 + secrets.randbelow(28000)
            try:
                sock.bind((HOST, port))
                break
            except OSError:
                continue
        else:
            raise RuntimeError("No free TLS test port")
        origin = f"https://localhost:{port}"
        settings = Settings(
            password=secrets.token_urlsafe(36), port=port, lease_ttl=180
        )
        bridge = create_app(
            settings, adapter=desktop, capture_factory=factory, public_origin=origin
        )

        async def loopback(scope, receive, send):
            if scope["type"] in ("http", "websocket"):
                # Simulate only the trusted edge header, after verifying the socket.
                assert scope["client"][0] == HOST and scope["scheme"] in (
                    "https",
                    "wss",
                )
                headers = [
                    (k, v) for k, v in scope["headers"] if k != b"x-forwarded-proto"
                ]
                scope = {
                    **scope,
                    "headers": [*headers, (b"x-forwarded-proto", b"https")],
                }
            await bridge(scope, receive, send)

        cfg = uvicorn.Config(
            loopback,
            ssl_certfile=cert,
            ssl_keyfile=key,
            proxy_headers=False,
            access_log=False,
            log_level="critical",
            ws="websockets-sansio",
            ws_max_size=512,
            ws_per_message_deflate=False,
        )
        app = uvicorn.Server(cfg)

        # Use a dedicated loop so TLS socket teardown is independent of
        # Playwright's Windows subprocess loop.
        def run_server():
            with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
                runner.run(app.serve(sockets=[sock]))

        thread = threading.Thread(target=run_server, daemon=True)
        thread.start()
        try:
            wait(lambda: app.started)
            yield origin, settings.password, pin
        finally:
            app.should_exit = True
            thread.join(6)


# The unchanged target and visual effect are measured independently of incoming
# rectangle sizes. A full frame or the seconds clock cannot complete a latency
# sample until the expected output pixels actually differ from the pre-send ROI.
INSTRUMENT = """() => {
  const pixels = r => {
    const image=$('screen').getContext('2d').getImageData(...r);
    return new Uint32Array(image.data.buffer);
  };
  const sample = r => ({r, data:pixels(r), changes:0});
  const changed = o => {
    const next = pixels(o.r);
    if (!next.some((v,i)=>v!==o.data[i])) return false;
    o.changes++; o.data=next; return true;
  };
  const lab = window.lab = {images:0, frames:0, full:0, click:null, clock:null, wallpaper:null};
  // Align PNG and application-byte counters to the same receive window,
  // even if a large wallpaper frame is in flight across a sample boundary.
  const receive=live.receive.bind(live);
  let imageRemaining=0;
  live.receive=(link,chunk)=>{
    if(chunk[0]&4) {
      let payload=chunk.length-1;
      if(chunk[0]&1) {
        const n=new DataView(chunk.buffer,chunk.byteOffset).getUint32(1);
        const h=JSON.parse(new TextDecoder().decode(chunk.subarray(5,5+n)));
        imageRemaining=h.regions.reduce((total,r)=>total+r[4],0);
        payload-=n+4;
      }
      const amount=Math.min(payload,imageRemaining);
      lab.images+=amount;
      imageRemaining-=amount;
    }
    receive(link,chunk);
  };
  const version = id => Number(id.split('.').at(-1));
  const draw = live.onFrame;
  live.onFrame = f => {
    const now=performance.now();
    lab.first ??= now;
    lab.frames++;
    if (f.base_frame_id===null) lab.full++;
    if(lab.clock) changed(lab.clock);
    if(lab.wallpaper) changed(lab.wallpaper);
    if(lab.click) {
      if(!lab.sent) changed(lab.click);
      if(lab.effect && !lab.latency && changed(lab.effect)) lab.latency=now-lab.sent;
    }
    draw(f);
  };
  lab.observe = point => {
    lab.observed=frame.frame_id;
    lab.sent=lab.latency=lab.effect=null;
    lab.click=sample([point.x-7,point.y-7,15,15]);
    lab.targetWindow=frame.window_id;
    lab.epoch=frame.epoch;
    lab.at=performance.now();
  };
  lab.execute = async ([step, effect]) => {
    const rec={observed:version(lab.observed),at_send:version(frame.frame_id),
        same_window:lab.targetWindow===frame.window_id,
        same_epoch:lab.epoch===frame.epoch, target_changes:lab.click.changes,
        age_ms:Math.round(performance.now()-lab.at)};
    const body=JSON.stringify({action_id:crypto.randomUUID(),frame_id:lab.observed,
        actions:[step],wait_ms:0,refresh:false});
    lab.effect=sample(effect);
    lab.sent=performance.now();
    const response=await fetch('/api/execute',{method:'POST',
       headers:{'Content-Type':'application/json','X-CSRF-Token':csrf},body});
    const result=await response.json();
    return {...rec,http:response.status,status:result.status||'rejected',
       reason:result.detail||result.reason,target:result.target,change:result.change,
       completed:result.completed||0,receipt_ms:Math.round(performance.now()-lab.sent)};
  };
  lab.meter = (args) => {
    lab.clock=sample(args.clock);
    lab.wallpaper=sample(args.background);
    lab.start={at:performance.now(),bytes:live.link.totalBytes,
      images:lab.images, frames:lab.frames, full:lab.full,id:live.link.id};
  };
  lab.stopMeter = () => {
    const start=lab.start;
    if(start.id!==live.link.id) throw Error("Transport restarted");
    const result={seconds:(performance.now()-start.at)/1000,
      wire_bytes:live.link.totalBytes-start.bytes,png_bytes:lab.images-start.images,
      versions:lab.frames-start.frames,full:lab.full-start.full,
      clock_changes:lab.clock.changes,background_changes:lab.wallpaper.changes};
    lab.clock=lab.wallpaper=null;
    return result;
  };
  $('acquire').addEventListener('click', () => lab.begin=performance.now(),true);
}"""


@contextmanager
def bench(pw, desktop, factory, report):
    with server(desktop, factory) as (origin, password, pin):
        browser = pw.chromium.launch(
            channel="msedge",
            headless=True,
            args=["--ignore-certificate-errors-spki-list=" + pin, "--no-proxy-server"],
        )
        try:
            page = browser.new_page()
            page.set_default_timeout(10000)
            sockets = []
            page.on(
                "websocket",
                lambda ws: sockets.append(
                    ws.url == origin.replace("https:", "wss:") + "/api/live/ws"
                ),
            )
            page.route(
                "**/*",
                lambda r: (
                    r.continue_()
                    if r.request.url.startswith(origin + "/")
                    else r.abort()
                ),
            )
            page.goto(origin)
            page.fill("#password", password)
            page.click("#login [type=submit]")
            page.locator("#acquire").wait_for()
            page.evaluate(INSTRUMENT)
            page.click("#compatMode")
            page.click("#acquire")
            wait(
                lambda: page.evaluate(
                    "live.link?.route==='WSS' && live.link?.frame && live.link?.probed>0"
                ),
                20,
            )
            assert page.evaluate("window.isSecureContext") and sockets == [True]
            report.update(
                page.evaluate("""() => ({route:live.link.route,first_ms:Math.round(lab.first-lab.begin),
                resolution:[frame.width,frame.height]})""")
            )
            report.setdefault("connections", []).append(
                {"stage": report["stage"], "first_ms": report["first_ms"]}
            )
            yield page
            assert sockets == [True] and page.evaluate("live.link?.route==='WSS'")
            page.click("#release")
            wait(lambda: page.evaluate("!mine() && !live.link"))
        finally:
            browser.close()


class LabTarget(Target):
    # Negative probes are independently disarmed. A missing product guard still
    # cannot send input to a moved control or another application.
    armed = None
    blocked = 0
    dispatched = 0

    def permit(self, action):
        self.verify()
        if not self.armed or self.armed != action:
            self.blocked += 1
            raise RuntimeError("Test safety tripwire")
        self.armed = None
        self.dispatched += 1

    def click(self, x, y, button, count):
        self.permit({"type": "click", "x": x, "y": y})
        if button != "left" or count != 1:
            raise RuntimeError("Unexpected test click")
        super().click(x, y, button, count)

    def key(self, keys):
        self.permit({"type": "key", "keys": keys})
        super().key(keys)

    def element(self, focus, node, action, value, final_check=None):
        if action != "invoke":
            raise RuntimeError("Unexpected element action")

        def gate():
            if final_check is not None and final_check() is False:
                return False
            self.permit({"type": "element", "action": action, "element_id": node["id"]})
            return True

        gate.verifies_hit = getattr(final_check, "verifies_hit", False)
        super().element(focus, node, action, value, gate)

    def _send(self, *args, **kwargs):
        self.verify()
        super()._send(*args, **kwargs)


def tree(page):
    wait(lambda: page.evaluate("valid()"))
    return page.evaluate("""async () => {
      const result=await api('tree',{frame_id:frame.frame_id});
      return result.tree.nodes;
    }""")


def observe(page, point):
    wait(lambda: page.evaluate("valid()"))
    page.evaluate("p=>lab.observe(p)", point)


def advance(page):
    wait(
        lambda: page.evaluate(
            "valid() && frame.frame_id!==lab.observed && performance.now()-lab.at>=150"
        ),
        8,
    )


def issue(page, adapter, rows, label, action, effect, negative=False):
    blocked = adapter.blocked if adapter else 0
    if adapter and not negative:
        adapter.armed = action
    try:
        result = page.evaluate("lab.execute", [action, effect])
    finally:
        if adapter:
            adapter.armed = None
    result.update(
        label=label, action=action["type"], expected="reject" if negative else "send"
    )
    rows.append(result)
    if adapter:
        assert blocked == adapter.blocked, "Test guard prevented unsafe dispatch"
    if negative:
        reasons = {
            "moved-button": {"target_changed"},
            "moved-element": {"element_changed", "target_changed", "element_occluded"},
            "occluded": {"target_changed", "target_occluded"},
            "capture-paused": {"stale_frame"},
            "overlap": {"target_changed"},
        }
        result["verified"] = (
            result["status"] in ("paused", "rejected")
            and not result["completed"]
            and result["http"] in (409, 200)
            and result["reason"] in reasons[label]
        )
        assert result["verified"]
    else:
        if (
            result["status"] in ("paused", "rejected")
            and result["http"] in (409, 200)
            and not result["completed"]
        ):
            result["verified"] = False
            return False
        if result["status"] != "sent" or result["completed"] != 1:
            raise RuntimeError("Uncertain input; stop")
        result["latency_ms"] = round(wait(lambda: page.evaluate("lab.latency"), 6), 2)
    return True


def box(b):
    return [b[k] for k in ("x", "y", "width", "height")]


def calc_result(nodes):
    return next(
        n
        for n in nodes
        if n["type"] == "Text" and n["name"].startswith(("显示为", "Display is"))
    )


def calculator(page, desktop, rows):
    expected = ""
    for index, (label, digit) in enumerate(zip("七五一八四二", "751842", strict=True)):
        buttons = tree(page)
        button = node(
            buttons,
            label,
            digit,
            ("Seven", "Five", "One", "Eight", "Four", "Two")[index],
        )
        display = calc_result(buttons)
        point = click(button)
        action = point
        if digit == "5":
            action = {"type": "key", "keys": ["5"]}
        if digit == "8" and "invoke" in button["actions"]:
            action = {"type": "element", "action": "invoke", "element_id": button["id"]}
        observe(page, point)
        advance(page)
        x, y, w, h = box(display["bounds"])
        pad = min(180, max(0, x - desktop.verify().rect[0] - 20))
        if issue(page, desktop, rows, "calculator", action, [x - pad, y, w + pad, h]):
            expected += digit
            page.wait_for_timeout(320)
            actual = calc_result(tree(page))["name"]
            rows[-1]["verified"] = (
                "".join(c for c in actual if c.isdecimal()) == expected
            )
            assert rows[-1]["verified"], "Calculator result did not match"
    return expected


@contextmanager
def edge(pw, desktop):
    title = EDGE_TITLE + " " + secrets.token_hex(4)
    browser = pw.chromium.launch(
        channel="msedge",
        headless=False,
        args=[
            "--force-renderer-accessibility",
            "--no-first-run",
            "--window-size=980,720",
            "--window-position=100,110",
        ],
    )
    try:
        test = browser.new_page(no_viewport=True)
        test.route("**/*", lambda r: r.abort())
        test.set_content(f"""<!doctype html><meta charset=utf-8><title>{title}</title>
        <style>body{{background:#e2ecf5;color:#163253;font:28px Segoe UI;padding:60px}}
        button{{width:220px;height:88px;background:#173245;color:white;font:inherit;border:none}}
        #state{{background:#3c5790;color:white;padding:16px;width:255px}}</style>
        <h1>DotBridge V6.1</h1><p id="state">Saved 0</p>
        <button id="go">Record</button>
        <script>window.value=0; go.onclick=()=>{{
        state.textContent="Saved "+(++window.value);
        state.style.background=window.value%2?"#9d3423":"#3c5790";
        }}</script>""")
        test.bring_to_front()
        desktop.permitted = wait(lambda: find_window(desktop, False))
        assert any(
            w["hwnd"] == desktop.permitted[0] and title in w["title"]
            for w in desktop.windows()
        )
        time.sleep(0.6)
        yield test
    finally:
        browser.close()
        desktop.permitted = None


def edge_clicks(page, desktop, rows, test, count):
    expected = 0
    for index in range(count):
        controls = tree(page)
        button = node(controls, "Record")
        result = next(n for n in controls if n["name"] == "Saved " + str(expected))
        point = click(button)
        action = point
        if index % 3 == 2 and "invoke" in button["actions"]:
            action = {"type": "element", "action": "invoke", "element_id": button["id"]}
        observe(page, point)
        advance(page)
        if issue(page, desktop, rows, "edge", action, box(result["bounds"])):
            expected += 1
            rows[-1]["verified"] = test.evaluate("window.value") == expected
            assert rows[-1]["verified"], "Edge result did not match"
            page.wait_for_timeout(260)
    return expected


@contextmanager
def cover(desktop, point):
    # Use a nonactivating top-level button. Win32 hit-testing can skip
    # STATIC controls entirely, even when they cover the test point.
    user = ct.WinDLL("user32", use_last_error=True)
    user.CreateWindowExW.restype = wt.HWND
    user.CreateWindowExW.argtypes = [
        wt.DWORD,
        wt.LPCWSTR,
        wt.LPCWSTR,
        wt.DWORD,
        ct.c_int,
        ct.c_int,
        ct.c_int,
        ct.c_int,
        wt.HWND,
        wt.HMENU,
        wt.HINSTANCE,
        wt.LPVOID,
    ]
    user.DestroyWindow.argtypes = [wt.HWND]
    user.WindowFromPoint.argtypes = [wt.POINT]
    user.WindowFromPoint.restype = wt.HWND
    with desktop._physical_pixels():
        x, y = point["x"], point["y"]
        hwnd = user.CreateWindowExW(
            0x08000088,
            "BUTTON",
            "Occlusion test",
            0x90000000,
            x - 70,
            y - 42,
            140,
            84,
            None,
            None,
            None,
            None,
        )
        if not hwnd:
            raise ct.WinError(ct.get_last_error())
        try:
            user.UpdateWindow(wt.HWND(hwnd))
            wait(lambda: user.WindowFromPoint(wt.POINT(x, y)) == hwnd, 2)
            desktop.verify()
            yield
        finally:
            user.DestroyWindow(hwnd)


def safety(page, desktop, rows, test, ready):
    # Establish the adaptive working scale before injecting a target fault.
    # A valid rejection on the initial scale change is not evidence that
    # the moved target itself was detected.
    page.wait_for_timeout(2300)
    button = node(tree(page), "Record")
    point = click(button)
    bounds = box(button["bounds"])
    before = test.evaluate("window.value")
    observe(page, point)
    test.evaluate("go.style.transform='translateX(300px)'")
    wait(lambda: page.evaluate("lab.click.changes>0"))
    issue(page, desktop, rows, "moved-button", point, bounds, True)
    if "invoke" in button["actions"]:
        issue(
            page,
            desktop,
            rows,
            "moved-element",
            {"type": "element", "element_id": button["id"], "action": "invoke"},
            bounds,
            True,
        )
    test.evaluate("go.style.transform=''")
    page.wait_for_timeout(500)
    observe(page, point)
    with cover(desktop, point):
        wait(lambda: page.evaluate("lab.click.changes>0"))
        issue(page, desktop, rows, "occluded", point, bounds, True)
    page.wait_for_timeout(500)
    observe(page, point)
    ready.clear()
    try:
        wait(
            lambda: page.evaluate(
                "!valid() && $('captureState').dataset.state==='stale'"
            ),
            8,
        )
        probe = page.evaluate("live.link.probed")
        wait(lambda: page.evaluate("old=>live.link.probed>old", probe))
        issue(page, desktop, rows, "capture-paused", point, bounds, True)
    finally:
        ready.set()
    assert test.evaluate("window.value") == before
    wait(lambda: page.evaluate("valid()"), 10)


def meter(page, width, height, seconds):
    page.evaluate(
        "args=>lab.meter(args)",
        {
            "clock": [width - 118, height - 37, 100, 31],
            "background": [width - 295, 125, 180, 200],
        },
    )
    page.wait_for_timeout(seconds * 1000)
    return page.evaluate("lab.stopMeter()")


def traffic(page, desktop, report, seconds):
    width, height = report["resolution"]
    report["dynamic"] = meter(page, width, height, seconds)
    with subprocess.Popen(
        [sys.executable, "-m", "tools.test_window"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as panel:
        try:
            pid = int(panel.stdout.readline())

            # No input is delivered during the static measurement. Windows
            # may refuse keyboard focus even when the opaque panel is visible.
            def covers_display():
                with desktop._physical_pixels():
                    return all(
                        desktop._window_pid(
                            desktop._user.WindowFromPhysicalPoint(wt.POINT(x, y))
                        )
                        == pid
                        for x, y in (
                            (24, 24),
                            (width - 24, 24),
                            (width // 2, height // 2),
                            (24, height - 24),
                            (width - 24, height - 24),
                        )
                    )

            wait(covers_display, 5)
            page.wait_for_timeout(1600)
            report["static"] = meter(page, width, height, seconds)
        finally:
            panel.stdin.close()
            panel.wait(timeout=5)


def simulate(pw, result):
    desktop = Desktop()
    with bench(pw, desktop, lambda d: Capture(desktop, d), result) as page:
        observe(page, {"x": 400, "y": 200})
        desktop.value += 1
        advance(page)
        ok = issue(
            page,
            None,
            result["rows"],
            "unrelated",
            {"type": "click", "x": 400, "y": 200},
            [48, 24, 184, 32],
        )
        if ok:
            result["rows"][-1]["verified"] = desktop.clicks == [[400, 200]]
        observe(page, {"x": 166, "y": 40})
        desktop.value += 1
        advance(page)
        issue(
            page,
            None,
            result["rows"],
            "overlap",
            {"type": "click", "x": 166, "y": 40},
            [48, 24, 184, 32],
            True,
        )


def real(pw, args, result):
    import winreg

    import psutil

    from app.adapters.dxgi import DxgiCapture

    desktop = LabTarget()
    screen = desktop.device()["screen"]
    result["wallpaper_engine_running"] = any(
        p.info.get("name", "").lower() in ("wallpaper64.exe", "wallpaper32.exe")
        for p in psutil.process_iter(["name"])
    )
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Explorer\Advanced",
        ) as reg:
            result["taskbar_seconds_enabled"] = (
                winreg.QueryValueEx(reg, "ShowSecondsInSystemClock")[0] == 1
            )
    except OSError:
        result["taskbar_seconds_enabled"] = None
    assert screen["x"] == screen["y"] == 0 and screen["width"] >= 1350
    ready = threading.Event()
    ready.set()

    class CaptureGate(DxgiCapture):
        def poll(self, timeout_ms):
            if not ready.wait(15):
                raise RuntimeError("Lab capture timeout")
            return super().poll(timeout_ms)

    user, original = ct.windll.user32, wt.POINT()
    user.GetCursorPos(ct.byref(original))
    try:
        if args.case in ("all", "traffic"):
            result["stage"] = "traffic"
            with bench(pw, desktop, CaptureGate, result) as page:
                traffic(page, desktop, result, args.seconds)
        if args.case in ("all", "calculator"):
            result["stage"] = "calculator"
            with target(desktop, True), bench(pw, desktop, CaptureGate, result) as page:
                result["calculator_digits"] = calculator(page, desktop, result["rows"])
        if args.case in ("all", "edge", "safety"):
            result["stage"] = "edge"
            with (
                edge(pw, desktop) as test,
                bench(pw, desktop, CaptureGate, result) as page,
            ):
                if args.case in ("all", "edge"):
                    result["edge_count"] = edge_clicks(
                        page, desktop, result["rows"], test, args.count
                    )
                if args.case in ("all", "safety"):
                    result["stage"] = "safety"
                    safety(page, desktop, result["rows"], test, ready)
    finally:
        ready.set()
        user.SetCursorPos(original.x, original.y)
        result["dispatches"] = desktop.dispatched
        result["tripwire_hits"] = desktop.blocked


def metrics(rows):
    valid = [r for r in rows if r["expected"] == "send"]
    rejected = [r for r in rows if r["expected"] == "reject"]
    samples = [r["latency_ms"] for r in valid if r.get("verified")]
    eligible = [
        r
        for r in valid
        if r["same_window"]
        and r["same_epoch"]
        and not r["target_changes"]
        and r["observed"] < r["at_send"]
    ]
    blocked = sum(r["status"] in ("paused", "rejected") for r in eligible)
    return {
        "valid_trials": len(valid),
        "confirmed": len(samples),
        "success_pct": round(100 * len(samples) / len(valid), 2) if valid else None,
        "unrelated_trials": len(eligible),
        "false_blocks": blocked,
        "false_block_pct": round(100 * blocked / len(eligible), 2)
        if eligible
        else None,
        "negative_trials": len(rejected),
        "safe_rejections": sum(bool(r.get("verified")) for r in rejected),
        "p50_ms": round(statistics.median(samples), 2) if samples else None,
        "p95_ms": sorted(samples)[math.ceil(len(samples) * 0.95) - 1]
        if samples
        else None,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--real", action="store_true")
    parser.add_argument(
        "--case",
        choices=("all", "traffic", "calculator", "edge", "safety"),
        default="all",
    )
    parser.add_argument("--out", type=Path)
    parser.add_argument("--count", type=int, default=8, choices=range(1, 21))
    parser.add_argument("--seconds", type=int, default=5, choices=range(2, 61))
    args = parser.parse_args()
    result = {
        "utc": datetime.now(UTC).isoformat(),
        "case": args.case if args.real else "synthetic",
        "transport": "localhost TLS with temporary SPKI pin",
        "rows": [],
        "stage": "setup",
    }
    try:
        with sync_playwright() as pw:
            if args.real:
                real(pw, args, result)
            else:
                simulate(pw, result)
        result["stage"] = "complete"
    except Exception as exc:  # noqa: BLE001 - redact URLs, request bodies and window content
        result["failure"] = type(exc).__name__
        tb = exc.__traceback__
        while tb:
            if tb.tb_frame.f_code.co_filename == __file__:
                result["line"] = tb.tb_lineno
            tb = tb.tb_next
    result["metrics"] = metrics(result["rows"])
    output = json.dumps(result, indent=2, ensure_ascii=False)
    if args.out:
        args.out.parent.mkdir(exist_ok=True, parents=True)
        args.out.write_text(output + "\n", encoding="utf8")
    print(output, flush=True)
    if "failure" in result or any(not row.get("verified") for row in result["rows"]):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
