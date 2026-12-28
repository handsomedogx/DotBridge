"""Compare scrolling, title-bar dragging and an original silent clip over WSS.

By default only use a disposable headless Edge tab with synthetic pixels. With
--real, exercise DXGI on a single idle 1920x1080 screen and move the test window.
No fixed port, persistent browser profile, network site, .env or saved pixels.
"""

import argparse
import ctypes as ct
import hashlib
import json
import secrets
import time
from contextlib import contextmanager
from ctypes import wintypes as wt
from datetime import UTC, datetime
from pathlib import Path

from tools import bench62 as lab

CASES = ("scroll", "drag", "video")

HTML = """<!doctype html><meta charset=utf-8><title>__TITLE__</title>
<style>
*{box-sizing:border-box}
html,body{margin:0;background:#0c1e33;color:white;font:24px Segoe UI}
article{height:95px;display:flex;align-items:center;gap:30px;padding-left:80px}
b{font-variant-numeric:tabular-nums;font-size:32px}
i{border-radius:100px;height:22px;background:#faf4d5}
video{display:block;width:100vw;height:100vh;object-fit:fill}
</style><main></main>
<script>
const root=document.querySelector('main');
for(let i=0;i<260;i++){
 const row=document.createElement('article');
 row.style.background='hsl('+((i*27+189)%360)+' 49% '+(25+i%4*6)+'%)';
 row.innerHTML='<b>0'+String(i).padStart(3,'0')+'</b>  Orbit laboratory  /  Sample '+(i+1)+'<i style="width:'+(100+((i*53)%410))+'px"></i>';
 root.append(row);
}
window.scrollTrial = duration => new Promise(done=>{
 const t0=performance.now(); let samples=0;
 function advance(t){
  const f=Math.min(Math.max(0,(t-t0)/duration),1);
  window.scrollTo(0, Math.round(5000*f));samples++;
  if (f<1) requestAnimationFrame(advance);
  else done({offset:scrollY,samples});
 }
 requestAnimationFrame(advance);
});
window.prepareClip = async ()=>{
 const canvas=document.createElement("canvas");
 canvas.width=1280; canvas.height=720;
 const ctx=canvas.getContext("2d",{alpha:false});
 const stream=canvas.captureStream(30);
 const chunks=[];
 const recorder=new MediaRecorder(stream,{mimeType:'video/webm;codecs=vp8',videoBitsPerSecond:3800000});
 recorder.ondataavailable=e=>{if(e.data.size)chunks.push(e.data)};
 const clipReady=new Promise(r=>recorder.onstop=r);
 recorder.start();
 for(let i=0;i<80;i++){
  const t=i*Math.PI/40;
  const g=ctx.createLinearGradient(0,0,1280,720);
  g.addColorStop(0,'hsl('+(207+Math.sin(t)*26)+' 54% 28%)');
  g.addColorStop(1,'hsl('+(262+Math.cos(t)*19)+' 65% 10%)');
  ctx.fillStyle=g;ctx.fillRect(0,0,1280,720);
  for(let n=0;n<260;n++){
   const x=(n*59+i*(3+n%10))%1550-150;
   const y=360+Math.sin(.003*x+t+.5*n)*265+34*Math.cos(n);
   ctx.fillStyle='hsla('+(158+(n*37)%135)+' 75% 68% / '+(.35+(n%6)*.1)+')';
   ctx.beginPath();ctx.arc(x,y,7+n%33,0,Math.PI*2);ctx.fill();
  }
  ctx.fillStyle='white';ctx.font='bold 44px Segoe UI';ctx.fillText("Orbit  /  "+String(i).padStart(2,'0'),64,84);
  await new Promise(r=>setTimeout(r,34));
 }
 recorder.stop();await clipReady;stream.getTracks().forEach(track=>track.stop());
 const blob=new Blob(chunks,{type:'video/webm'});
 const video=window.clip=document.createElement('video');
 video.loop=true;video.muted=true;video.playsInline=true;
 const ready=new Promise((r,reject)=>{video.onloadeddata=r;video.onerror=()=>reject(Error('clip'));});
 root.replaceChildren(video);
 video.src=URL.createObjectURL(blob);
 await ready;
 return {bytes:blob.size,width:video.videoWidth,height:video.videoHeight};
};
window.videoTrial=async duration=>{
 const video=window.clip;
 const initial=video.getVideoPlaybackQuality().totalVideoFrames;
 await video.play();
 await new Promise(r=>setTimeout(r,duration));
 video.pause();
 return {decoded_frames:video.getVideoPlaybackQuality().totalVideoFrames-initial,paused:video.paused};
};
</script>"""


@contextmanager
def fixture(pw, real):
    title = "DotBridge Orbit " + secrets.token_hex(6)
    browser = pw.chromium.launch(
        channel="msedge",
        headless=not real,
        args=[
            "--no-first-run",
            "--no-proxy-server",
            "--window-size=1360,878",
            "--window-position=135,88",
            "--disable-background-timer-throttling",
            "--disable-backgrounding-occluded-windows",
            "--disable-renderer-backgrounding",
        ],
    )
    try:
        page = browser.new_page(
            no_viewport=real, viewport=None if real else {"width": 1280, "height": 720}
        )
        page.route("**/*", lambda route: route.abort())
        page.set_content(HTML.replace("__TITLE__", title))
        page.bring_to_front()
        yield title, page
    finally:
        browser.close()


def window(desktop, title):
    import psutil

    windows = [w for w in desktop.windows() if title in w["title"]]
    if (
        len(windows) != 1
        or psutil.Process(windows[0]["pid"]).name().lower() != "msedge.exe"
    ):
        return None
    return windows[0]


def setup(desktop, title):
    from tools.lab import wait

    target = wait(lambda: window(desktop, title))
    assert target["hwnd"] not in desktop.previous
    permission = target["hwnd"], target["pid"], target["identity"]
    desktop.permitted = permission[:2]
    user = ct.WinDLL("user32", use_last_error=True)
    user.SetWindowPos.argtypes = [
        wt.HWND,
        wt.HWND,
        ct.c_int,
        ct.c_int,
        ct.c_int,
        ct.c_int,
        wt.UINT,
    ]
    user.SetForegroundWindow.argtypes = [wt.HWND]
    with desktop._physical_pixels():
        hwnd = target["hwnd"]
        assert user.SetWindowPos(hwnd, wt.HWND(-1), 135, 88, 1360, 878, 0x0040)
        user.SetForegroundWindow(hwnd)
    wait(lambda: (f := desktop.focus()) and f.hwnd == hwnd and f.pid == target["pid"])
    time.sleep(0.8)
    return permission


def target_rect(desktop, title, permission):
    test = window(desktop, title)
    if not test or (test["hwnd"], test["pid"], test["identity"]) != permission:
        raise RuntimeError("Target identity changed")
    rect = desktop.verify().rect
    assert rect[2] - rect[0] > 1024 and rect[3] - rect[1] > 650
    return rect


def drag(desktop, title, permission, seconds, work):
    # Empty title bar only. Abort rather than falling through to a tab, a
    # control, another process, or a non-client area with a different hit code.
    user = ct.WinDLL("user32", use_last_error=True)
    user.SendMessageTimeoutW.argtypes = [
        wt.HWND,
        wt.UINT,
        wt.WPARAM,
        wt.LPARAM,
        wt.UINT,
        wt.UINT,
        ct.POINTER(ct.c_size_t),
    ]
    user.SendMessageTimeoutW.restype = wt.LPARAM
    user.GetForegroundWindow.restype = wt.HWND
    hwnd = permission[0]
    old = wt.POINT()
    user.GetCursorPos(ct.byref(old))
    moved = []
    try:
        for i in range(seconds):
            left, top, right, _ = target_rect(desktop, title, permission)
            start = None
            for ratio in (0.58, 0.68, 0.49, 0.74):
                x, y = left + round((right - left) * ratio), top + 20
                hit = ct.c_size_t()
                ok = user.SendMessageTimeoutW(
                    hwnd, 0x84, 0, (y << 16) | x, 2, 300, ct.byref(hit)
                )
                if ok and hit.value == 2:
                    start = x, y
                    break
            if not start:
                raise RuntimeError("Missing caption")
            x, y = start
            dx, dy = (245, 40) if i % 2 == 0 else (-245, -40)
            assert user.GetForegroundWindow() == hwnd
            if not desktop.target_visible(desktop.verify(), x, y):
                raise RuntimeError("Caption covered")
            desktop.drag(
                x,
                y,
                x + dx,
                y + dy,
                900,
                "left",
                cancelled=lambda: user.GetForegroundWindow() != hwnd,
            )
            work.wait_for_timeout(100)
            rect = target_rect(desktop, title, permission)
            moved.append([rect[0] - left, rect[1] - top])
            assert abs(rect[0] - left) >= 200
    finally:
        user.SetCursorPos(old.x, old.y)
    return {"moves": moved}


def exact(work, desktop, rect, version):
    if version == "62" and not work.evaluate("frame?.lossless===true"):
        return False
    left, top, right, bottom = rect
    region = {
        "x": left + 120,
        "y": top + 160,
        "width": right - left - 240,
        "height": bottom - top - 245,
    }
    with desktop.capture(region) as reference:
        local = hashlib.sha256(reference.convert("RGBA").tobytes()).hexdigest()
    remote = work.evaluate(
        """async r=>{
        const a=$('screen').getContext('2d').getImageData(r.x,r.y,r.width,r.height).data;
        return Array.from(new Uint8Array(await crypto.subtle.digest('SHA-256',a)),x=>x.toString(16).padStart(2,'0')).join('');
    }""",
        region,
    )
    return [region["width"], region["height"]] if remote == local else None


def measure(pw, args, case, row):
    from app.adapters.dxgi import DxgiCapture
    from app.adapters.windows import _ENUM_PROC
    from tools.apps import Target
    from tools.lab import wait

    class TestDesktop(Target):
        # Verify identity during a native drag without requiring hwndCapture==0.
        def _position(self, x, y):
            from app.adapters.windows import WindowsAdapter

            if self._user.GetForegroundWindow() != self.permitted[0]:
                raise RuntimeError("Target lost foreground")
            WindowsAdapter._position(self, x, y)

    desktop = TestDesktop()
    desktop.previous = set()

    @_ENUM_PROC
    def remember(hwnd, _):
        desktop.previous.add(hwnd)
        return True

    d = desktop.device()
    assert [d["screen"][k] for k in ("x", "y", "width", "height")] == [
        0,
        0,
        1920,
        1080,
    ]
    assert len(d["monitors"]) == 1 and d["monitors"][0]["dpi_x"] == 96
    assert desktop._user.EnumWindows(remember, 0)
    with lab.surface("static"), fixture(pw, True) as (title, test):
        permission = setup(desktop, title)
        if case == "video":
            row["clip"] = test.evaluate("prepareClip()")
        with (
            lab.capture_times(args.version) as stamps,
            lab.instrumented(pw, desktop, DxgiCapture, row) as work,
        ):
            rtt, offset = lab.align(work)
            row["calibration_ms"] = round(rtt, 2)
            rect = target_rect(desktop, title, permission)
            wait(lambda: exact(work, desktop, rect, args.version), 30)
            work.evaluate("study.begin()")
            if case == "scroll":
                row["scroll"] = test.evaluate("scrollTrial", args.seconds * 1000)
                assert row["scroll"]["offset"] == 5000
            elif case == "drag":
                row["drag"] = drag(desktop, title, permission, args.seconds, work)
            else:
                row["video"] = test.evaluate("videoTrial", args.seconds * 1000)
                assert row["video"]["paused"] and row["video"]["decoded_frames"] > 10
            stopped = time.monotonic()
            row["motion"] = lab.aggregate(work.evaluate("study.end()"), stamps, offset)
            work.evaluate("study.begin()")
            rect = target_rect(desktop, title, permission)
            try:
                row["pixel_match_size"] = wait(
                    lambda: exact(work, desktop, rect, args.version), 30
                )
                row["recovery_ms"] = round((time.monotonic() - stopped) * 1000)
                row["lossless_marker"] = work.evaluate("frame.lossless??null")
            finally:
                row["recovery"] = lab.aggregate(
                    work.evaluate("study.end()"), stamps, offset
                )
            work.evaluate("study.begin()")
            work.wait_for_timeout(1200)
            row["idle"] = lab.aggregate(work.evaluate("study.end()"), stamps, offset)
            row["passed"] = bool(
                row["motion"]["frames"]
                and row["pixel_match_size"]
                and not row["idle"]["broken_base"]
                and not row["idle"]["resets"]
                and exact(work, desktop, rect, args.version)
            )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", choices=("61", "62"), required=True)
    parser.add_argument("--seconds", type=int, default=5, choices=range(2, 11))
    parser.add_argument("--cases", nargs="+", choices=CASES, default=list(CASES))
    parser.add_argument("--out", type=Path)
    parser.add_argument("--real", action="store_true")
    args = parser.parse_args()
    report = {
        "utc": datetime.now(UTC).isoformat(),
        "version": args.version,
        "real": args.real,
        "runs": [],
    }
    with lab.implementation(args.version):
        from playwright.sync_api import sync_playwright

        with sync_playwright() as pw:
            if not args.real:
                with fixture(pw, False) as (_, test):
                    preview = {
                        "scroll": test.evaluate("scrollTrial", 800),
                        "clip": test.evaluate("prepareClip()"),
                        "video": test.evaluate("videoTrial", 1200),
                    }
                    assert (
                        preview["scroll"]["offset"] == 5000
                        and preview["video"]["decoded_frames"] > 10
                    )
                    print(json.dumps(preview))
                return
            for case in args.cases:
                row = {"stage": case, "passed": False}
                report["runs"].append(row)
                print("starting", case, flush=True)
                try:
                    measure(pw, args, case, row)
                except Exception as exc:  # noqa: BLE001 - do not echo bytes or window information
                    row["failure"] = type(exc).__name__
                    tb = exc.__traceback__
                    while tb:
                        if tb.tb_frame.f_code.co_filename == __file__:
                            row["line"] = tb.tb_lineno
                        tb = tb.tb_next
                if args.out:
                    args.out.parent.mkdir(parents=True, exist_ok=True)
                    args.out.write_text(
                        json.dumps(report, indent=2) + "\n", encoding="utf8"
                    )
                print(
                    json.dumps(
                        {
                            k: v
                            for k, v in row.items()
                            if k not in ("motion", "idle", "recovery")
                        }
                    ),
                    flush=True,
                )
    if not all(r["passed"] for r in report["runs"]):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
