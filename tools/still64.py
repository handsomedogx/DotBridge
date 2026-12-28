"""Opt-in 1080p still-desktop acceptance for a disposable EXE and loopback TLS.

Run after tools.controls64 --prepare and starting that isolated executable.
Never sends desktop input, reads a real profile or writes desktop pixels.
The operator should pause wallpaper and turn off taskbar seconds beforehand.
"""

import argparse
import hashlib
import json
import time
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from playwright.sync_api import sync_playwright

from app.adapters.windows import WindowsAdapter
from app.main import create_app
from app.portable.store import hash_password
from app.portable.windows import desktop_available
from tools import bench62, controls64, target_lab
from tools.bench63 import check_input, last_input

MONITOR = """() => {
  const m=window.still={images:0, bytes:0, versions:0, polls:0, wire:0};
  const draw=live.onFrame, receive=live.receive.bind(live);
  live.onFrame=f=>{
    if (f.image_bytes) {m.images++;m.bytes+=f.image_bytes;}
    m.versions++;
    draw(f);
  };
  live.receive=(link,b)=>{
    if (b[0] & 4) m.wire += b.length;
    else m.polls++;
    receive(link,b);
  };
  m.ready=()=>live.link?.confirmedFrame && frame && frame.frame_id===live.link.confirmedFrame &&
    live.link.frame?.frame_id===frame.frame_id && !live.link.awaitingBase && valid();
  m.pixels=async()=>{
    const c=$('screen'), raw=c.getContext('2d').getImageData(0,0,c.width,c.height);
    return [...new Uint8Array(await crypto.subtle.digest('SHA-256',raw.data))];
  };
}"""

# No remote pointer, keyboard, clipboard or window commands in this lab.
ALLOWED = {
    "/",
    "/api/login",
    "/api/logout",
    "/api/status",
    "/api/control/acquire",
    "/api/control/release",
    "/api/live/connect",
    "/api/live/diagnostics",
    "/api/live/poll",
}


def prepare_page(browser, origin, password):
    page = browser.new_page(viewport={"width": 1440, "height": 960})
    page.set_default_timeout(6000)

    def allow(route):
        url = route.request.url
        path = url.removeprefix(origin)
        if url.startswith(origin + "/") and (
            path in ALLOWED or path.startswith("/static/")
        ):
            route.continue_()
        else:
            route.abort()

    page.route("**/*", allow)
    page.goto(origin)
    assert "V6.4 Portable" in page.title()
    page.fill("#password", password)
    page.click("#login [type=submit]")
    page.locator("#acquire").wait_for()
    assert page.evaluate("live.portable && !live.rtcEnabled && lease==='free'")
    page.evaluate(MONITOR)
    return page


def wait_still(stamp):
    start = time.monotonic()
    while time.monotonic() - start < 60:
        time.sleep(0.25)
        check_input(stamp)
        assert desktop_available()
    return round(time.monotonic() - start, 3)


def baseline(page, action, digest):
    page.evaluate(
        """action=>{
      still.previous=frame;
      still.start=performance.now();
      if (action==='connect') $('acquire').click();
      if (action==='sync') {
        if ($('syncLatest').disabled) throw Error('sync unavailable');
        $('syncLatest').click();
      }
      if (action==='disconnect') live.link.channel.close();
      if (action==='reconnect') live.start();
    }""",
        action,
    )
    page.wait_for_function("() => frame!==still.previous && still.ready()", polling=15)
    info = page.evaluate("""() => ({
       ms:Math.round(performance.now()-still.start), route:live.link.route,
       full:frame.base_frame_id===null && frame.regions.length===1 &&
         frame.regions[0].slice(0,4).join()==='0,0,1920,1080',
       bytes:frame.image_bytes, codec:frame.encoding, lease:remaining(leaseEnd)
    })""")
    info["exact"] = bytes(page.evaluate("still.pixels()")) == digest
    trace = page.evaluate("async()=> (await api('live/diagnostics')).events")
    details = [e["detail"] for e in trace if e["event"] == "桌面捕获成功"]
    info["capture"] = "MSS" if details and "MSS" in details[-1] else "DXGI"
    print(action, info, flush=True)
    assert (
        details
        and info["exact"]
        and info["full"]
        and info["bytes"] > 0
        and info["ms"] < 3000
    )
    assert any(e["event"] == "收到画面确认" for e in trace)
    return info


def run():
    controls64.require(__debug__, "Assertions required")
    controls64.verify_paths()
    password, worker = controls64.read_password(), controls64.identify()
    assert desktop_available()
    adapter = WindowsAdapter()
    screen = adapter.device()["screen"]
    assert screen["width"] == 1920 and screen["height"] == 1080

    def portable(settings, **kwargs):
        return create_app(
            replace(
                settings,
                password=hash_password(settings.password),
                portable=True,
                lease_ttl=300,
                rtc_enabled=False,
            ),
            **kwargs,
        )

    report = {}
    with (
        patch.object(target_lab, "create_app", portable),
        target_lab.server(adapter, None) as (origin, temp, pin),
        sync_playwright() as pw,
        pw.chromium.launch(
            channel="msedge",
            headless=True,
            args=[
                "--no-proxy-server",
                "--ignore-certificate-errors-spki-list=" + pin,
                "--disable-background-timer-throttling",
            ],
        ) as browser,
    ):
        pages = {
            "exe": prepare_page(browser, controls64.URL, password),
            "tls": prepare_page(browser, origin, temp),
        }
        try:
            with bench62.surface("static"):
                stamp = last_input()
                print("Waiting 60 s before acquisition", flush=True)
                report["before_seconds"] = wait_still(stamp)
                assert controls64.identify() == worker
                expected = hashlib.sha256(
                    adapter.capture(screen).convert("RGBA").tobytes()
                ).digest()
                for kind, page in pages.items():
                    report[kind] = {"connect": baseline(page, "connect", expected)}
                    assert report[kind]["connect"]["lease"] in (299, 300)
                    page.evaluate("still.before={...still}")
                print("Waiting 60 s after confirmation", flush=True)
                report["idle_seconds"] = wait_still(stamp)
                for kind, page in pages.items():
                    idle = page.evaluate("""()=>({
                      images:still.images-still.before.images, bytes:still.bytes-still.before.bytes,
                      picture_channel_bytes:still.wire-still.before.wire,
                      pongs:still.polls-still.before.polls, ready:!!still.ready()
                    })""")
                    print(kind, "idle", idle, flush=True)
                    report[kind]["idle"] = idle
                    assert (
                        idle["images"]
                        == idle["bytes"]
                        == idle["picture_channel_bytes"]
                        == 0
                    )
                    assert idle["pongs"] > 0 and idle["ready"]
                    for action in ("sync", "disconnect", "reconnect"):
                        check_input(stamp)
                        row = baseline(page, action, expected)
                        route = "HTTP" if action == "disconnect" else "WS"
                        assert row["route"] == route + ("S" if kind == "tls" else "")
                        report[kind][action] = row
                check_input(stamp)
        finally:
            for page in pages.values():
                if page.evaluate("mine()"):
                    page.click("#release")
                    page.wait_for_function("()=>!mine()")
                page.evaluate("async()=>{if(csrf)await api('logout',{})}")
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--real", action="store_true", required=True)
    parser.parse_args()
    result = run()
    Path(".runtime/still64.json").write_text(
        json.dumps(result, indent=2) + "\n", encoding="utf8"
    )
