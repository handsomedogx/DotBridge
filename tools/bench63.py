"""Isolated WSS accounting for 6.1 and 6.3. Default to generated pixels.

Only --real uses the physical 1080p desktop. Minimize all ordinary windows first.
Run independently for each --version 61 / 63. No screenshots or credentials
are recorded. The 60 s measurement excludes startup and the manual resync.
"""

import argparse
import ctypes as ct
import json
import time
from ctypes import wintypes as wt
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

from tools import bench62

# Count each chunk at reception. A timer may bisect a multi-chunk update.
# Same-epoch whole images are regular updates, including 6.1's base=null
# fallback when a DXGI sample covers the full desktop.
MONITOR = """() => {
  const m=window.study={frames:[],metrics:[],ages:[],broken:0,queue:0,
    invalid:0,sync:null,epoch:null};
  const seq=id=>Number(id.split('.').at(-1));
  const empty=()=>({first_image:0,normal_image:0,resync_image:0,
    pointer_shape:0,header:0,flags:0,health:0});
  const bytes=empty(),draw=live.onFrame,receive=live.receive.bind(live);
  const delta=start=>Object.fromEntries(Object.keys(bytes).map(k=>[k,bytes[k]-(start?.[k]||0)]));
  const total=()=>Object.values(bytes).reduce((s,b)=>s+b,0);
  let packet=null, previous=null, lastFull=null;
  live.onFrame=f=>{
    const now=performance.now();
    if(f.base_frame_id && f.base_frame_id!==previous) m.broken++;
    const entry=[seq(f.frame_id),now,f.captured_ms||null,f.image_bytes,
        f.encoding,f.base_frame_id===null,f.regions.map(r=>r.slice(0,4))];
    m.frames.push(entry);
    if(f.image_bytes) m.shown=entry;
    if(m.sync && f.sync_id && f.epoch!==m.sync.previous && f.base_frame_id===null) {
      m.sync.painted=now;
      lastFull=f;
    }
    previous=f.frame_id;
    draw(f);
  };
  live.receive=(link,b)=>{
    const now=performance.now();
    if(b[0]===0){
      bytes.health+=b.length;
      const status=JSON.parse(new TextDecoder().decode(b.subarray(1)));
      if(status.metrics) m.metrics.push(status.metrics);
      if(lastFull && !m.sync.confirmed && !status.syncing &&
          status.sync_id===lastFull.sync_id && status.epoch===lastFull.epoch &&
          status.ack && seq(status.ack)>=seq(lastFull.frame_id))
        m.sync.confirmed=now;
    }else if(b[0]&4){
      bytes.flags++;
      let n=b.length-1;
      if(b[0]&1){
        const len=new DataView(b.buffer,b.byteOffset).getUint32(1);
        const h=JSON.parse(new TextDecoder().decode(b.subarray(5,5+len)));
        bytes.header+=4+len;n-=4+len;
        const category=!m.epoch?'first_image':m.epoch!==h.epoch?'resync_image':'normal_image';
        if(category==='resync_image')m.resets=(m.resets||0)+1;
        if(h.kind==='frame')m.epoch=h.epoch;
        packet={category,left:h.regions.reduce((s,r)=>s+r[4],0),shape:h.pointer?.size||0};
      }
      const image=Math.min(n,packet.left);
      bytes[packet.category]+=image;
      packet.left-=image;
      bytes.pointer_shape+=n-image;
      packet.shape-=n-image;
      if(b[0]&2){
        if(packet.left||packet.shape)m.invalid++;
        packet=null;
      }
    }
    receive(link,b);
    m.queue=Math.max(m.queue,link.pending||0);
  };
  m.begin=()=>{
    m.start={at:performance.now(),frames:m.frames.length,bytes:{...bytes},
             linkBytes:live.link.totalBytes,id:live.link.id,epoch:m.epoch};
    m.metrics=[];m.queue=0;
    m.sample=setInterval(()=>{
      if(m.shown)m.ages.push([m.shown[0],performance.now(),m.shown[2]]);
    },100);
  };
  m.end=()=>{
    const now=performance.now();
    clearInterval(m.sample);
    if(m.start.id!==live.link.id)throw Error('connection changed');
    const arr=m.frames.slice(m.start.frames);
    const parts=delta(m.start.bytes);
    const full=arr.filter(f=>f[6].length===1&&f[6][0].join()==='0,0,1920,1080');
    return {seconds:(now-m.start.at)/1000,frames:arr,first:m.frames[0],
      full_coverage_images:full.length,metrics:m.metrics,ages:m.ages,
      bytes_before_window:m.start.linkBytes,startup_parts:m.start.bytes,
      window_parts:parts,observed_bytes:total()-m.start.linkBytes,
      image_bytes:parts.first_image+parts.normal_image+parts.resync_image,
      wire_bytes:live.link.totalBytes-m.start.linkBytes,
      elapsed_since_open_ms:Math.round(now-lab.begin),
      total_bytes_since_open:live.link.totalBytes,max_decode_pending:m.queue,
      broken_base:m.broken,resets:m.resets||0,length_errors:m.invalid};
  };
  document.getElementById('syncLatest')?.addEventListener('click',()=>{
    m.sync={at:performance.now(),previous:m.epoch,bytes:{...bytes}};
  },{capture:true,once:true});
  m.finish=()=>{
    if(m.start.id!==live.link.id || total()!==live.link.totalBytes)
      throw Error('accounting mismatch');
    const report={session_parts:delta(),session_total:total(),
      session_resyncs:m.resets||0,session_broken_base:m.broken,session_length_errors:m.invalid};
    if(m.sync)Object.assign(report,{
      manual_sync:{paint_ms:Math.round(m.sync.painted-m.sync.at),
        confirmed_ms:Math.round(m.sync.confirmed-m.sync.at),
        parts:delta(m.sync.bytes),healthy:live.healthy(live.link)}});
    return report;
  };
}"""


def last_input():
    tick = (wt.DWORD * 2)(8, 0)
    if not ct.windll.user32.GetLastInputInfo(ct.byref(tick)):
        raise OSError("Input sample unavailable")
    return tick[1]


def check_input(baseline):
    if baseline is not None and last_input() != baseline:
        raise InterruptedError("Local input resumed")


class Exposure:
    """Sample physical visibility and input. Never retain titles or process IDs."""

    def __init__(self, desktop, case, baseline):
        import winreg

        import psutil

        self.desktop, self.case = desktop, case
        self.background = {
            p.pid
            for p in psutil.process_iter(["name"])
            if (p.info["name"] or "").lower() in ("wallpaper64.exe", "wallpaper32.exe")
        }
        self.seconds = False
        try:
            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Explorer\Advanced",
            ) as reg:
                self.seconds = (
                    winreg.QueryValueEx(reg, "ShowSecondsInSystemClock")[0] == 1
                )
        except OSError:
            pass
        self.count = self.blocked = self.changed = self.unknown = self.max_blocked = 0
        self.baseline = baseline

    def sample(self):
        self.count += 1
        user = self.desktop._user
        try:
            check_input(self.baseline)
        except InterruptedError:
            self.changed += 1
            raise
        if self.case != "wallpaper":
            return
        roots = {}
        hidden = 0
        with self.desktop._physical_pixels():
            for y in range(36, 1020, 96):
                for x in range(48, 1920, 96):
                    hwnd = user.WindowFromPhysicalPoint(wt.POINT(x, y))
                    root = user.GetAncestor(hwnd, 2) if hwnd else None
                    if not root:
                        self.unknown += 1
                        hidden += 1
                        continue
                    if root not in roots:
                        identity = self.desktop._window_identity(root)
                        roots[root] = self.desktop._window_pid(
                            root
                        ) in self.background or (
                            identity
                            and identity[1] in ("WorkerW", "Progman", "Shell_TrayWnd")
                        )
                    hidden += int(not roots[root])
        self.blocked += int(hidden > 0)
        self.max_blocked = max(self.max_blocked, hidden)

    def report(self):
        return {
            "samples": self.count,
            "input_changes": self.changed,
            "wallpaper_engine_running": bool(self.background),
            "taskbar_seconds_enabled": self.seconds,
            "wallpaper_grid_per_sample": 220 if self.case == "wallpaper" else 0,
            "covered_samples": self.blocked,
            "unknown_points": self.unknown,
            "max_covered_points": self.max_blocked,
        }


def measure(args, case, pw, row, baseline):
    from tools import target_lab
    from tools.synthetic import Capture, Desktop

    class Fake(Desktop):
        def device(self):
            device = super().device()
            for r in [device["screen"], *device["monitors"]]:
                r.update(width=1920, height=1080)
            return device

    if args.real:
        from app.adapters.dxgi import DxgiCapture
        from app.adapters.windows import WindowsAdapter

        desktop = WindowsAdapter()
        info = desktop.device()
        assert info["screen"] == {"x": 0, "y": 0, "width": 1920, "height": 1080}
        assert len(info["monitors"]) == 1 and info["monitors"][0]["dpi_x"] == 96
        factory = DxgiCapture
    else:
        desktop = Fake()

        def factory(device):
            return Capture(desktop, device)

    script = f"() => {{ ({target_lab.INSTRUMENT})(); ({MONITOR})(); }}"
    version = "61" if args.version == "61" else "62"
    check_input(baseline)
    with (
        bench62.surface(case if args.real else "wallpaper"),
        bench62.capture_times(version) as stamps,
        patch.object(target_lab, "INSTRUMENT", script),
        target_lab.bench(pw, desktop, factory, row) as page,
    ):
        rtt, offset = bench62.align(page)
        row["clock_sync_rtt_ms"] = round(rtt, 3)
        for _ in range(10):
            check_input(baseline)
            page.wait_for_timeout(210)
        exposure = Exposure(desktop, case, baseline) if args.real else None
        if exposure:
            exposure.sample()
        page.evaluate("study.begin()")
        deadline = time.monotonic() + args.seconds
        while (left := deadline - time.monotonic()) > 0:
            page.wait_for_timeout(min(250, left * 1000))
            if exposure:
                try:
                    exposure.sample()
                except InterruptedError:
                    row["exposure"] = exposure.report()
                    raise
            else:
                desktop.value += 1
        raw = page.evaluate("study.end()")
        ages = raw.pop("ages")
        row.update(bench62.aggregate(raw, stamps, offset))
        shown = [
            now + offset - stamps.get(seq, ts)
            for seq, now, ts in ages
            if stamps.get(seq, ts)
        ]
        row["displayed_age_ms"] = bench62.summary(shown)
        row["missing_display_samples"] = len(ages) - len(shown)
        if exposure:
            row["exposure"] = exposure.report()
        if args.version == "63":
            check_input(baseline)
            page.click("#syncLatest", timeout=8500)
            end = time.monotonic() + 13
            while not page.evaluate(
                "!!study.sync?.confirmed && live.healthy(live.link)"
            ):
                check_input(baseline)
                if time.monotonic() > end:
                    raise TimeoutError("Missing manual synchronization ACK")
                page.wait_for_timeout(25)
        check_input(baseline)
        row.update(page.evaluate("study.finish()"))
        assert (
            row["wire_bytes"]
            == row["observed_bytes"]
            == sum(row["window_parts"].values())
        )
        assert (
            row["image_bytes"] > 0
            and not row["session_broken_base"]
            and not row["session_length_errors"]
        )
        assert not row["resets"] and row["session_resyncs"] == int(args.version == "63")
        assert (
            shown
            and not row["missing_display_samples"]
            and not row["skipped_age_samples"]
        )
        if args.version == "63":
            assert (
                row["manual_sync"]["parts"]["resync_image"] > 0
                and row["manual_sync"]["healthy"]
            )
            assert row["profiles"] == ["ai"] and row["budget_bps"]["max"] == 2_000_000
        if exposure:
            assert not exposure.changed
            if case == "wallpaper":
                assert exposure.background and not exposure.blocked
            else:
                assert (
                    exposure.seconds
                    and row["patches"]
                    and not row["patches_outside_clock"]
                )
        row["passed"] = True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", choices=("61", "63"), required=True)
    parser.add_argument(
        "--cases",
        choices=("clock", "wallpaper"),
        nargs="+",
        default=["clock", "wallpaper"],
    )
    parser.add_argument(
        "--seconds", type=int, choices=range(2, 121), metavar="2..120", default=60
    )
    parser.add_argument("--real", action="store_true")
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    baseline = last_input() if args.real else None
    result = {
        "utc": datetime.now(UTC).isoformat(),
        "version": args.version,
        "requested_seconds": args.seconds,
        "real": args.real,
        "runs": [],
    }
    with bench62.implementation("61" if args.version == "61" else "62"):
        from playwright.sync_api import sync_playwright

        with sync_playwright() as pw:
            for case in args.cases if args.real else ["synthetic"]:
                row = {"stage": case}
                print("starting", case, flush=True)
                try:
                    measure(args, case, pw, row, baseline)
                except Exception as exc:  # noqa: BLE001 - avoid exposing URLs or page contents
                    row.update(passed=False, failure=type(exc).__name__)
                    tb = exc.__traceback__
                    while tb:
                        if tb.tb_frame.f_code.co_filename == __file__:
                            row["line"] = tb.tb_lineno
                        tb = tb.tb_next
                if baseline is not None and last_input() != baseline:
                    result["interrupted"] = True
                    row.update(passed=False, interrupted=True)
                result["runs"].append(row)
                if args.out:
                    args.out.parent.mkdir(exist_ok=True, parents=True)
                    args.out.write_text(
                        json.dumps(result, indent=2) + "\n", encoding="utf8"
                    )
                print(json.dumps(row), flush=True)
                if row.get("interrupted"):
                    break
    if not all(row.get("passed") for row in result["runs"]):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
