"""WSS differential benchmark. No .env, no permanent listener and no image files.

Only --real opens a fixture and reads a real single-monitor desktop. Run once
with --version 61 and once with --version 62 in the new worktree. Version 61 is
loaded from git archive e62aeeb; it never imports an existing live directory.
"""

import argparse
import io
import json
import math
import statistics
import subprocess
import sys
import tempfile
import time
import zipfile
from collections import Counter
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

BASE = "e62aeeb"
CASES = ("static", "clock", "wallpaper")
APPS = ("calculator", "edge")
HOLE = [1806, 1036, 1905, 1059]


@contextmanager
def implementation(version):
    if version == "62":
        yield
        return
    with tempfile.TemporaryDirectory(prefix="dotbridge-61-") as directory:
        data = subprocess.check_output(["git", "archive", "--format=zip", BASE, "app"])
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            archive.extractall(directory)
        sys.path.insert(0, directory)
        try:
            import app

            assert (
                Path(app.__file__).resolve().is_relative_to(Path(directory).resolve())
            )
            yield
        finally:
            sys.path.remove(directory)


@contextmanager
def surface(case):
    if case == "wallpaper":
        yield
        return
    args = [sys.executable, "-m", "tools.bench62_panel"]
    if case == "clock":
        args.append("--clock")
    with subprocess.Popen(
        args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
    ) as process:
        try:
            assert process.stdout.readline().strip() == "ready"
            time.sleep(1.5)
            yield
            assert process.poll() is None, "panel closed"
        finally:
            process.stdin.close()
            process.wait(timeout=6)


@contextmanager
def capture_times(version):
    # Record only the monotonic publication timestamp, never pixel data. V6.1
    # publishes immediately after polling and before encoding. V6.2 carries a
    # specific timestamp for the selected source rather than a send timestamp.
    stamps = {}
    if version in ("62", "63"):
        yield stamps
        return
    from app.core.targets import FrameHistory

    publish = FrameHistory.publish

    def record(history, frame, number, *args, **kwargs):
        stamps[number] = time.monotonic() * 1000
        return publish(history, frame, number, *args, **kwargs)

    with patch.object(FrameHistory, "publish", record):
        yield stamps


MONITOR = """() => {
    const h=window.study={frames:[],bytes:0,image:0, metrics:[],
      broken:0,headers:0, queues:[],reset:0};
    const draw=live.onFrame, receive=live.receive.bind(live);
    const seq=id=>Number(id.split('.').at(-1));
    let last=null, remaining=0;
    live.onFrame = f => {
      if(f.base_frame_id && f.base_frame_id!==last) h.broken++;
      h.frames.push([seq(f.frame_id),performance.now(),f.captured_ms||null,f.image_bytes,
        f.encoding,f.base_frame_id===null,f.regions.map(r=>r.slice(0,4))]);
      last=f.frame_id;
      draw(f);
    };
    live.receive=(link,b)=>{
      if(b[0]===0) {
        const status=JSON.parse(new TextDecoder().decode(b.subarray(1)));
        if (status.metrics) {
          const {capture_fps,queue_bytes,unacked,merged,skipped,codec,encode_ms,profile,budget_bps,congested,scale,ack_age_ms}=status.metrics;
          h.metrics.push({capture_fps,queue_bytes,unacked,merged,skipped,codec,encode_ms,profile,budget_bps,congested,scale,ack_age_ms});
        }
      } else if(b[0]&4) {
        let amount=b.length-1;
        if (b[0]&1) {
          const n=new DataView(b.buffer,b.byteOffset).getUint32(1);
          const meta=JSON.parse(new TextDecoder().decode(b.subarray(5,5+n)));
          remaining=meta.regions.reduce((s,r)=>s+r[4],0);
          h.headers++;
          amount-=n+4;
        }
        if (remaining>0) {
          const a=Math.min(amount,remaining); h.image+=a; remaining-=a;
        }
      }
      h.bytes+=b.length;
      h.queues.push(link.pending||0);
      receive(link,b);
    };
    const reset=live.reset.bind(live);
    live.reset=(...args)=>{h.reset++;return reset(...args);};
    h.begin=()=>{
      h.metrics=[];h.queues=[];
      h.start={now:performance.now(),count:h.frames.length,bytes:h.bytes,image:h.image,
        initialBytes:live.link.totalBytes,session:live.link.id,full:h.headers};
    };
    h.end=()=>{
      if (h.start.session!==live.link?.id) throw Error('session changed');
      return {frames:h.frames.slice(h.start.count),metrics:h.metrics,seconds:(performance.now()-h.start.now)/1000,
        wire_bytes:live.link.totalBytes-h.start.initialBytes,image_bytes:h.image-h.start.image,
        bytes_before_window:h.start.initialBytes, observed_bytes:h.bytes-h.start.bytes,headers:h.headers-h.start.full,
        max_decode_pending:Math.max(0,...h.queues),broken_base:h.broken,resets:h.reset,
        first:h.frames[0],extra_image_bytes_since_first:h.image-h.frames[0][3],
        elapsed_since_open_ms:Math.round(performance.now()-lab.begin),
        total_bytes_since_open:live.link.totalBytes};
    };
}"""


@contextmanager
def instrumented(pw, desktop, factory, row):
    from tools import target_lab

    restrict = (
        "Object.defineProperty(window,'VideoDecoder',{value:undefined});"
        if row.get("no_webcodecs")
        else ""
    )
    script = f"() => {{ {restrict} ({target_lab.INSTRUMENT})(); ({MONITOR})(); }}"
    with (
        patch.object(target_lab, "INSTRUMENT", script),
        target_lab.bench(pw, desktop, factory, row) as page,
    ):
        yield page


def align(page):
    samples = []
    for _ in range(9):
        start = time.monotonic() * 1000
        now = page.evaluate("performance.now()")
        stop = time.monotonic() * 1000
        samples.append((stop - start, (start + stop) / 2 - now))
    return min(samples)


def summary(values):
    values = sorted(values)
    if not values:
        return {"samples": 0, "p50": None, "p95": None, "max": None}
    return {
        "samples": len(values),
        "p50": round(statistics.median(values), 2),
        "p95": round(values[math.ceil(0.95 * len(values)) - 1], 2),
        "max": round(values[-1], 2),
    }


def aggregate(result, stamps, offset):
    frames = result.pop("frames")
    first = result.pop("first")
    metrics = result.pop("metrics")

    def age(row):
        ts = stamps.get(row[0], row[2])
        return round(row[1] + offset - ts, 2) if ts else None

    received = [f for f in frames if f[3]]
    ages = [age(f) for f in received]
    rects = [r for f in received for r in f[6]]
    counts = Counter(tuple(r) for r in rects)
    outside = sum(
        1
        for x, y, w, h in rects
        if x < HOLE[0] or y < HOLE[1] or x + w > HOLE[2] or y + h > HOLE[3]
    )
    seconds = result["seconds"]
    result.update(
        seconds=round(seconds, 3),
        first_age_ms=age(first),
        first_image_bytes=first[3],
        first_codec=first[4],
        frame_age_ms=summary(a for a in ages if a is not None),
        frames=len(received),
        versions=len(frames),
        paint_fps=round(len(received) / seconds, 3),
        full_frames=sum(f[5] for f in received),
        codecs=dict(Counter(f[4] for f in received)),
        kbps=round(result["wire_bytes"] * 8 / seconds / 1000, 3),
        patches=len(rects),
        patch_area=summary(w * h for x, y, w, h in rects),
        rectangles_top20=[[*r, n] for r, n in counts.most_common(20)],
        patches_outside_clock=outside,
        skipped_age_samples=ages.count(None),
    )
    for field in (
        "capture_fps",
        "queue_bytes",
        "unacked",
        "merged",
        "skipped",
        "encode_ms",
        "budget_bps",
        "scale",
        "ack_age_ms",
    ):
        vals = [m[field] for m in metrics if isinstance(m.get(field), (float, int))]
        if vals:
            result[field] = summary(vals)
    result["profiles"] = sorted({m["profile"] for m in metrics if m.get("profile")})
    result["congested_samples"] = sum(bool(m.get("congested")) for m in metrics)
    result["metric_samples"] = len(metrics)
    result["budget_2mbps_excess_bytes"] = max(
        0, round(result["wire_bytes"] - seconds * 250000)
    )
    elapsed = result.get("elapsed_since_open_ms")
    if elapsed:
        result["budget_2mbps_excess_including_startup_bytes"] = max(
            0, round(result["total_bytes_since_open"] - elapsed * 250)
        )
    return result


def measurement(args, case, pw):
    from tools.lab import wait
    from tools.synthetic import Capture, Desktop

    class Fake(Desktop):
        def device(self):
            info = super().device()
            for item in [info["screen"], *info["monitors"]]:
                item.update(width=1920, height=1080)
            return info

    if args.real:
        from app.adapters.dxgi import DxgiCapture
        from app.adapters.windows import WindowsAdapter

        desktop = WindowsAdapter()
        info = desktop.device()
        assert (
            info["screen"] == {"x": 0, "y": 0, "width": 1920, "height": 1080}
            and len(info["monitors"]) == 1
        )
        assert info["monitors"][0]["dpi_x"] == 96
        factory = DxgiCapture
    else:
        desktop = Fake()

        def factory(device):
            return Capture(desktop, device)

    row = {"stage": case, "no_webcodecs": args.no_webcodecs}
    with (
        surface(case if args.real else "wallpaper"),
        capture_times(args.version) as stamps,
        instrumented(pw, desktop, factory, row) as page,
    ):
        rtt, offset = align(page)
        row["clock_sync_rtt_ms"] = round(rtt, 3)
        page.wait_for_timeout(2000)
        wait(
            lambda: page.evaluate("live.link?.route==='WSS' && !!live.link?.frame"), 10
        )
        page.evaluate("study.begin()")
        if args.real:
            page.wait_for_timeout(args.seconds * 1000)
        else:
            for _ in range(5):
                desktop.value += 1
                page.wait_for_timeout(300)
        aggregate_row = aggregate(page.evaluate("study.end()"), stamps, offset)
        row.update(aggregate_row)
        row["passed"] = (
            row["broken_base"] == 0
            and row["resets"] == 0
            and row["wire_bytes"] == row["observed_bytes"]
        )
        if case == "clock" and args.real:
            row["passed"] &= row["patches_outside_clock"] == 0 and row["patches"] > 0
        elif case == "static" and args.real:
            row["passed"] &= (
                row["image_bytes"] == row["extra_image_bytes_since_first"] == 0
            )
        else:
            row["passed"] &= row["frames"] > 0
    return row


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", required=True, choices=("61", "62"))
    parser.add_argument("--cases", nargs="+", choices=CASES + APPS, default=list(CASES))
    parser.add_argument(
        "--seconds", type=int, default=60, choices=range(2, 121), metavar="2..120"
    )
    parser.add_argument("--real", action="store_true")
    parser.add_argument(
        "--no-webcodecs",
        action="store_true",
        help="Test the WebP fallback for browsers without a VideoDecoder",
    )
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    if not args.real:
        args.cases = ["synthetic"]
    report = {
        "utc": datetime.now(UTC).isoformat(),
        "version": args.version,
        "real": args.real,
        "requested_seconds": args.seconds,
        "runs": [],
    }

    def save():
        if args.out:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")

    with implementation(args.version):
        from playwright.sync_api import sync_playwright

        with sync_playwright() as pw:
            for case in args.cases:
                print("starting", case, flush=True)
                result = {"stage": case}
                try:
                    if case in APPS:
                        from tools.bench62_controls import run_app

                        run_app(args, case, pw, result, sys.modules[__name__])
                    else:
                        result = measurement(args, case, pw)
                except Exception as exc:  # noqa: BLE001 - never echo untrusted browser data
                    result.update(passed=False, failure=type(exc).__name__)
                    tb = exc.__traceback__
                    while tb:
                        if Path(tb.tb_frame.f_code.co_filename).name.startswith(
                            "bench62"
                        ):
                            result["source"] = Path(tb.tb_frame.f_code.co_filename).name
                            result["line"] = tb.tb_lineno
                        tb = tb.tb_next
                report["runs"].append(result)
                save()
                print(json.dumps(result), flush=True)
    if not all(row.get("passed") for row in report["runs"]):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
