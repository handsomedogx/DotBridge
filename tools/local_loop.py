"""Real DXGI, foreground-only isolated Tk target, headless Edge workbench."""

import argparse
import ctypes
import hashlib
import subprocess
import sys
import threading
import time
from ctypes import wintypes as wt

from app.adapters.dxgi import DxgiCapture
from app.adapters.windows import WindowsAdapter
from tools.lab import client, command, save, wait


def verify_pixels(page, adapter):
    region = {"x": 100, "y": 80, "width": 680, "height": 640}
    with adapter.capture(region) as image:
        expected = hashlib.sha256(image.convert("RGBA").tobytes()).hexdigest()
    actual = page.evaluate("""async () => {
      const data = document.getElementById('screen').getContext('2d').getImageData(100,80,680,640).data;
      return Array.from(new Uint8Array(await crypto.subtle.digest('SHA-256', data)),
        n => n.toString(16).padStart(2,'0')).join('');
    }""")
    return actual == expected


def run(seconds):
    original = wt.POINT()
    user = ctypes.windll.user32
    user.GetCursorPos(ctypes.byref(original))
    paused = threading.Event()

    class ControlledCapture(DxgiCapture):
        def poll(self, timeout_ms):
            while paused.is_set():
                time.sleep(0.05)
            return super().poll(timeout_ms)

    # Only this disposable process may receive mouse actions from this run.
    class Target(WindowsAdapter):
        def _position(self, x, y):
            foreground = wt.DWORD()
            self._user.GetWindowThreadProcessId(
                self._user.GetForegroundWindow(), ctypes.byref(foreground)
            )
            if foreground.value != pid or not (110 < x < 720 and 405 < y < 705):
                raise ValueError("Test window inactive")
            super()._position(x, y)

    desktop = Target()
    info = desktop.device()
    if len(info["monitors"]) != 1 or info["screen"]["height"] < 750:
        raise RuntimeError(
            "This full-screen fixture needs one monitor at least 750 px tall"
        )
    stats = {"resolution": info["screen"], "dpi": info["monitors"][0]["dpi_x"]}
    proc = subprocess.Popen(
        [sys.executable, "-m", "tools.test_window"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        pid = int(proc.stdout.readline().strip())
        wait(lambda: (f := desktop.focus()) and f.pid == pid)
        time.sleep(1)
        with client(desktop, ControlledCapture) as page:
            stats["first_ms"] = page.evaluate("lab.frames[0].time-lab.start")
            stats["first_png_bytes"] = page.evaluate("lab.frames[0].bytes")
            assert verify_pixels(page, desktop)
            before = page.evaluate("[lab.frames.length,lab.wire,live.link.sample]")
            started = time.perf_counter()
            print("First frame verified, starting static interval", flush=True)
            page.wait_for_timeout(seconds * 1000)
            stats["static_seconds"] = round(time.perf_counter() - started, 3)
            stats.update(
                page.evaluate(
                    """([n,b,s]) => ({
              static_versions:lab.frames.length-n,static_image_bytes:lab.frames.slice(n).reduce((a,f)=>a+f.bytes,0),
              static_wire_bytes:lab.wire-b, samples:live.link.sample-s,
              state:document.querySelector('#captureState').dataset.state,
              candidates:live.link.candidates
            })""",
                    before,
                )
            )
            print(stats, flush=True)
            assert stats["static_image_bytes"] == 0 and stats["samples"] > 0
            proc.stdin.write("timer\n")
            proc.stdin.flush()
            count = page.evaluate("lab.frames.length")
            wait(lambda: page.evaluate("lab.frames.length") > count)
            stats["timer"] = page.evaluate("lab.frames.at(-1)")
            assert not stats["timer"]["full"] and verify_pixels(page, desktop)
            paused.set()
            page.wait_for_timeout(2400)
            stats["pause"] = page.evaluate("""async () => {
              const result = await fetch('/api/execute',{method:'POST',
                headers:{'Content-Type':'application/json','X-CSRF-Token':csrf},
                body:JSON.stringify({frame_id:frame.frame_id, action_id:crypto.randomUUID(),
                 actions:[{type:'move', x:250,y:455}]})});
              return {network:live.link.pc.connectionState,valid:valid(),status:result.status,
                reason:(await result.json()).detail, state:document.querySelector('#captureState').dataset.state};
            }""")
            assert stats["pause"] == {
                "network": "connected",
                "valid": False,
                "status": 409,
                "reason": "stale_frame",
                "state": "stale",
            }
            paused.clear()
            wait(lambda: page.evaluate("valid() && lab.frames.at(-1).full"))
            assert verify_pixels(page, desktop)
            before = page.evaluate("[lab.cursors,lab.frames.length]")
            command(page, {"type": "move", "x": 250, "y": 455})
            wait(lambda: page.evaluate("lab.cursors") > before[0])
            stats["move_image_bytes"] = page.evaluate(
                "n=>lab.frames.slice(n).reduce((a,f)=>a+f.bytes,0)", before[1]
            )
            for step in (
                {"type": "scroll", "steps": -2, "x": 250, "y": 455},
                {
                    "type": "drag",
                    "x": 310,
                    "y": 545,
                    "to_x": 550,
                    "to_y": 650,
                    "duration_ms": 410,
                },
            ):
                wait(lambda: page.evaluate("valid()"))
                stats[step["type"]] = command(page, step)
                page.wait_for_timeout(600)
                assert page.evaluate("lab.frames.length>lab.before")
                assert verify_pixels(page, desktop)
            session = page.evaluate("live.link.id")
            page.evaluate("live.link.pc.close()")
            wait(
                lambda: page.evaluate("id=>live.link?.id!==id && valid()", session), 20
            )
            assert page.evaluate("lab.frames.at(-1).full") and verify_pixels(
                page, desktop
            )
            stats["reconnect_full"] = True
            stats["compared_region"] = [100, 80, 680, 640]
            stats["pixel_checks"] = 6
            stats["screen_requests"] = page.evaluate("lab.screens")
            assert not stats["screen_requests"] and not stats["move_image_bytes"]
            if seconds >= 60:
                save("local-loop", stats)
            else:
                print(stats)
    finally:
        paused.clear()
        if proc.poll() is None:
            proc.stdin.close()
            proc.wait(timeout=5)
        user.SetCursorPos(original.x, original.y)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--seconds", type=int, default=60)
    run(parser.parse_args().seconds)
