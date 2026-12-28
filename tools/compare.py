"""Same physical display, full-resolution PNG, same application and key sequence."""

import ctypes as ct
import io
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
import zipfile
from contextlib import contextmanager
from pathlib import Path

import psutil


class Meter:
    """Aggregate process and host utilization. NVIDIA GPU 0 is sampled device-wide."""

    def __init__(self):
        self.stop = threading.Event()
        self.process = psutil.Process()
        self.samples = []
        self.nvml = ct.CDLL("nvml.dll")
        self.device = ct.c_void_p()
        if self.nvml.nvmlInit_v2() or self.nvml.nvmlDeviceGetHandleByIndex_v2(
            0, ct.byref(self.device)
        ):
            raise RuntimeError("NVML unavailable")

    def sample(self):
        self.process.cpu_percent()
        psutil.cpu_percent()
        while not self.stop.wait(0.25):
            utilization = (ct.c_uint * 2)()
            if self.nvml.nvmlDeviceGetUtilizationRates(
                self.device, ct.byref(utilization)
            ):
                raise RuntimeError("GPU unavailable")
            self.samples.append(
                (
                    self.process.cpu_percent() / psutil.cpu_count(),
                    psutil.cpu_percent(),
                    utilization[0],
                )
            )

    def __enter__(self):
        self.worker = threading.Thread(target=self.sample)
        self.worker.start()
        self.start = time.perf_counter()
        return self

    def __exit__(self, *_):
        self.stop.set()
        self.worker.join()
        self.nvml.nvmlShutdown()

    def report(self):
        return dict(
            samples=len(self.samples),
            seconds=round(time.perf_counter() - self.start, 3),
            **dict(
                zip(
                    ("process_cpu", "host_cpu", "gpu0"),
                    [
                        round(statistics.mean(column), 3)
                        for column in zip(*self.samples)
                    ],
                )
            ),
        )


@contextmanager
def baseline(adapter):
    from app.core.config import Settings
    from app.main import create_app
    from tools.lab import browser, serve

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        password = secrets.token_urlsafe()
        app = create_app(Settings(password=password, port=port), adapter=adapter)
        with serve(app, sock), browser() as page:
            page.goto(f"http://127.0.0.1:{port}")
            page.fill("#password", password)
            page.click("#login [type=submit]")
            page.locator("#acquire").wait_for()
            page.evaluate("""async () => {
              window.lab = {frames:[], start:performance.now()};
              window.paintV4 = async f => {
                const img = await createImageBitmap(await (await fetch(f.image_url)).blob());
                const canvas = window.v4canvas ||= document.createElement('canvas');
                if (canvas.width !== img.width) {
                  canvas.width=img.width;
                  canvas.height=img.height;
                }
                canvas.getContext('2d',{alpha:false}).drawImage(img,0,0);
                img.close();
                lab.frames.push({time:performance.now(), bytes:f.image_bytes});
                lab.frame_id=f.frame_id;
              };
              updateLease(await api('control/acquire', {}));
              await paintV4(await api('screen',{mode:'raw'}));
            }""")
            try:
                yield page
            finally:
                page.evaluate("api('control/stop', {})")


def measure(mode, pid):
    from app.adapters.windows import WindowsAdapter
    from tools.lab import client, wait

    class TestKeys(WindowsAdapter):
        def key(self, keys):
            focus = self.focus()
            if not focus or focus.pid != pid or keys not in (["1"], ["2"]):
                raise ValueError("Test window lost foreground")
            super().key(keys)

    adapter = TestKeys()
    wait(lambda: (f := adapter.focus()) and f.pid == pid)
    v4 = mode == "v4"
    with baseline(adapter) if v4 else client(adapter, relay=mode == "relay") as page:
        info = adapter.device()
        result = {
            "resolution": info["screen"],
            "dpi": info["monitors"][0]["dpi_x"],
            "first_ms": round(page.evaluate("lab.frames[0].time-lab.start"), 2),
            "first_image_bytes": page.evaluate("lab.frames[0].bytes"),
        }
        page.wait_for_timeout(500)
        start = page.evaluate("[lab.frames.length,lab.wire]")
        with Meter() as idle:
            page.wait_for_timeout(5000)
        result["static"] = dict(
            **idle.report(),
            image_bytes=page.evaluate(
                "n=>lab.frames.slice(n).reduce((s,f)=>s+f.bytes,0)", start[0]
            ),
        )
        if not v4:
            result["static"]["channel_bytes"] = page.evaluate("lab.wire") - start[1]
            result["ice"] = page.evaluate("live.link.candidates")
            assert result["ice"] == (
                ["relay", "relay"] if mode == "relay" else ["host", "host"]
            )
        assert result["static"]["image_bytes"] == 0
        start = page.evaluate("[lab.frames.length,lab.wire]")
        latencies = []
        with Meter() as active:
            for idx in range(24):
                then = time.perf_counter()
                key = "1" if idx % 2 == 0 else "2"
                elapsed = page.evaluate(
                    """async ([v4,key]) => {
                  const n=lab.frames.length, before=performance.now();
                  const reply=await api('execute', {frame_id:v4?lab.frame_id:frame.frame_id, action_id:crypto.randomUUID(),
                    actions:[{type:'key',keys:[key]}], wait_ms:60, refresh:true});
                  if (reply.status !== 'sent') throw Error(reply.reason);
                  if (v4) await paintV4(reply.frame);
                  else if (reply.captured) throw Error('Unexpected screenshot');
                  const target=v4?v4canvas:document.getElementById('screen');
                  while (performance.now()-before < 4000) {
                    if (lab.frames.length>n &&
                        target.getContext('2d').getImageData(250,450,1,1).data[0]===(key==='1'?34:238))
                      return lab.frames.at(-1).time-before;
                    await new Promise(resolve=>setTimeout(resolve,5));
                  }
                  throw Error('Expected colored panel did not reach Canvas');
                }""",
                    [v4, key],
                )
                latencies.append(round(elapsed, 2))
                time.sleep(max(0, 0.45 - (time.perf_counter() - then)))
        result["dynamic"] = dict(
            **active.report(),
            image_bytes=page.evaluate(
                "n=>lab.frames.slice(n).reduce((s,f)=>s+f.bytes,0)", start[0]
            ),
        )
        if not v4:
            result["dynamic"]["channel_bytes"] = page.evaluate("lab.wire") - start[1]
            assert not page.evaluate("lab.screens")
        result.update(
            ms=latencies,
            p50_ms=round(statistics.median(latencies), 2),
            p95_ms=sorted(latencies)[math.ceil(len(latencies) * 0.95) - 1],
        )
        return result


def main():
    from tools.lab import save

    data = {}
    with tempfile.TemporaryDirectory() as path:
        archive = subprocess.check_output(
            ["git", "archive", "--format=zip", "4739c35", "app"]
        )
        with zipfile.ZipFile(io.BytesIO(archive)) as source:
            source.extractall(path)
        for mode in ("v4", "direct", "relay"):
            target = subprocess.Popen(
                [sys.executable, "-m", "tools.test_window", "--benchmark"],
                text=True,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
            )
            try:
                pid = int(target.stdout.readline().strip())
                time.sleep(0.8)
                output = Path(path) / (mode + ".json")
                subprocess.run(
                    [
                        sys.executable,
                        "-X",
                        "utf8",
                        "-m",
                        "tools.compare",
                        mode,
                        str(pid),
                        str(output),
                    ],
                    check=True,
                    timeout=90,
                )
                data[mode] = json.loads(output.read_text())
                print(mode, data[mode], flush=True)
            finally:
                if target.poll() is None:
                    target.stdin.close()
                    target.wait(timeout=5)
        save("benchmark", data)


if __name__ == "__main__":
    if len(sys.argv) == 1:
        main()
    else:
        mode, pid, name = sys.argv[1:]
        if mode == "v4":
            sys.path.insert(0, str(Path(name).parent))
        Path(name).write_text(json.dumps(measure(mode, int(pid))))
