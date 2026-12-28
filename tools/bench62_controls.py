"""Disposable WSS fixtures, imported only after selecting the application version."""

import ctypes as ct
import subprocess
import time
from contextlib import contextmanager
from ctypes import wintypes as wt

from app.adapters.windows import _ENUM_PROC
from tools.apps import find_window
from tools.lab import wait
from tools.target_lab import (
    LabTarget,
    box,
    calc_result,
    click,
    edge,
    node,
    tree,
)

# Retain only a limited output ROI in the test tab's memory until independently
# checking the result. The rest of the desktop never contributes to this clock.
TIMING = """() => {
    const data = r => $('screen').getContext('2d').getImageData(...r).data;
    const draw=live.onFrame;
    live.onFrame=f=>{
      if(study.output && study.sent && f.image_bytes) {
        const delta=performance.now()-study.sent;
        study.shots.push({delta, pixels:data(study.output)});
        if (study.shots.length>120) throw Error("Timing sample overflow");
      }
      draw(f);
    };
    study.observeTarget = rect => {
      study.basis=frame.frame_id;
      study.output=rect;
      study.sent=null;
      study.shots=[];
    };
    study.send = async action => {
      const body=JSON.stringify({action_id:crypto.randomUUID(),frame_id:study.basis,
        actions:[action],wait_ms:0,refresh:false});
      study.baseline=data(study.output);
      const result={observed:Number(study.basis.split('.').at(-1)),
                    submitted:Number(frame.frame_id.split('.').at(-1))};
      study.sent=performance.now();
      const response=await fetch('/api/execute',{method:'POST',cache:'no-store',
        headers:{'Content-Type':'application/json','X-CSRF-Token':csrf},body});
      const rec=await response.json();
      result.receipt_ms=performance.now()-study.sent;
      return {...result,status:rec.status||'rejected',reason:rec.reason||rec.detail,
        completed:rec.completed||0,http:response.status};
    };
    study.visible = () => {
      if (!study.shots.length) return null;
      const before=study.baseline, final=study.shots.at(-1).pixels;
      const distance=(a,b,i)=>Math.max(Math.abs(a[i]-b[i]),
                       Math.abs(a[i+1]-b[i+1]),Math.abs(a[i+2]-b[i+2]));
      const changes=[];
      for(let i=0;i<before.length;i+=4) if(distance(before,final,i)>=60) changes.push(i);
      if(changes.length<18) return null;
      for(const shot of study.shots) {
        let matches=0;
        for(const i of changes) {
          if(distance(shot.pixels,final,i) < distance(shot.pixels,before,i)) matches++;
        }
        if(matches >= 0.8*changes.length) {
          return {visible_ms:shot.delta,high_contrast_pixels:changes.length};
        }
      }
      return null;
    };
}"""


def dispatch(page, desktop, record, action, effect, *, optional_timing=False):
    wait(lambda: page.evaluate("valid()"), 12)
    # Do not send another input when the expected target loses focus.
    desktop.verify()
    page.evaluate("r=>study.observeTarget(r)", effect)
    page.wait_for_timeout(180)
    desktop.verify()
    desktop.armed = action
    try:
        result = page.evaluate("study.send", action)
    finally:
        desktop.armed = None
    result.update(type=action["type"], receipt_ms=round(result["receipt_ms"], 2))
    record.append(result)
    if result["status"] != "sent" or result["completed"] != 1:
        raise RuntimeError("No automatic replay of unconfirmed actions")
    # Includes settling time for checking the final visual reference. The
    # measured delay is the *first* presentation of the effect, never this wait.
    page.wait_for_timeout(550)
    if optional_timing and not page.evaluate("study.visible()"):
        # An unchanged result digit on the plus step has no measurable
        # high-contrast transition. Keep the receipt and verify via UIA.
        result["visible_ms"] = None
        page.evaluate("study.sent=null;study.shots=[]")
        return result
    observed = wait(lambda: page.evaluate("study.visible()"), 6)
    result.update(observed)
    result["visible_ms"] = round(result["visible_ms"], 2)
    page.evaluate("study.sent=null;study.shots=[]")
    return result


@contextmanager
def new_calculator(desktop):
    """Retain even hidden handles in the exclusion set; never reuse a user window."""
    previous = set()

    @_ENUM_PROC
    def collect(hwnd, _):
        previous.add(hwnd)
        return True

    if not desktop._user.EnumWindows(collect, 0):
        raise RuntimeError("Cannot identify previously open windows")
    subprocess.Popen(["calc.exe"])

    def fresh():
        current = find_window(desktop, True)
        return current if current and current[0] not in previous else None

    hwnd, pid = wait(fresh)
    identity = desktop._window_identity(hwnd)
    if not identity or hwnd in previous:
        raise RuntimeError("Calculator window is not new")
    desktop.permitted = (hwnd, pid)
    try:
        time.sleep(0.75)
        desktop.verify()
        yield
    finally:
        desktop.permitted = None
        if hwnd not in previous and any(
            w["hwnd"] == hwnd
            and w["pid"] == pid
            and w["identity"] == identity
            and w["title"] in ("Calculator", "计算器")
            for w in desktop.windows()
        ):
            desktop._user.PostMessageW(hwnd, 0x10, 0, 0)


def digits(page, desktop, record):
    sequence = "75555558"
    expected = ""
    for digit in sequence:
        controls = tree(page)
        screen = calc_result(controls)
        if not expected and "".join(c for c in screen["name"] if c.isdecimal()) != "0":
            raise RuntimeError("The new calculator was not blank")
        x, y, w, h = box(screen["bounds"])
        pad = min(225, max(0, x - desktop.verify().rect[0] - 18))
        if digit == "7":
            step = click(node(controls, "七", "Seven", "7"))
        elif digit == "8":
            eight = node(controls, "八", "Eight", "8")
            if "invoke" not in eight["actions"]:
                raise RuntimeError("Calculator invoke unavailable")
            step = {"type": "element", "element_id": eight["id"], "action": "invoke"}
        else:
            step = {"type": "key", "keys": ["5"]}
        current = dispatch(page, desktop, record, step, [x - pad, y, w + pad, h])
        expected += digit
        actual = calc_result(tree(page))["name"]
        current["verified"] = "".join(ch for ch in actual if ch.isdecimal()) == expected
        if not current["verified"]:
            raise AssertionError("Calculator result mismatch")
    return expected


def counter(page, desktop, test, record):
    for i in range(12):
        controls = tree(page)
        button = node(controls, "Record")
        output = next(n for n in controls if n["name"] == f"Saved {i}")
        step = click(button)
        if i % 3 == 2:
            if "invoke" not in button["actions"]:
                raise RuntimeError("Edge invoke unavailable")
            step = {"type": "element", "element_id": button["id"], "action": "invoke"}
        current = dispatch(page, desktop, record, step, box(output["bounds"]))
        current["verified"] = test.evaluate("window.value") == i + 1
        if not current["verified"]:
            raise AssertionError("Edge counter mismatch")
    return len(record)


def run_app(args, case, pw, row, api):
    from app.adapters.dxgi import DxgiCapture

    desktop = LabTarget()
    user, previous = ct.windll.user32, wt.POINT()
    user.GetCursorPos(ct.byref(previous))
    row["actions"] = []
    try:
        with (
            (
                new_calculator(desktop) if case == "calculator" else edge(pw, desktop)
            ) as test,
            api.capture_times(args.version) as stamps,
            api.instrumented(pw, desktop, DxgiCapture, row) as page,
        ):
            assert row["resolution"] == [1920, 1080]
            page.evaluate(TIMING)
            rtt, offset = api.align(page)
            row["clock_sync_rtt_ms"] = round(rtt, 3)
            page.wait_for_timeout(2000)
            page.evaluate("study.begin()")
            try:
                if case == "calculator":
                    row["digits"] = digits(page, desktop, row["actions"])
                else:
                    row["counter"] = counter(page, desktop, test, row["actions"])
            finally:
                row.update(api.aggregate(page.evaluate("study.end()"), stamps, offset))
    finally:
        user.SetCursorPos(previous.x, previous.y)
        row["dispatches"] = desktop.dispatched
        row["tripwire_hits"] = desktop.blocked
        row["receipt_ms"] = api.summary(a["receipt_ms"] for a in row["actions"])
        row["visible_ms"] = api.summary(
            a["visible_ms"]
            for a in row["actions"]
            if a.get("verified") and a.get("visible_ms") is not None
        )
    row["passed"] = (
        not row["tripwire_hits"]
        and not row["broken_base"]
        and not row["resets"]
        and row["dispatches"] == len(row["actions"])
        and all(a["verified"] for a in row["actions"])
    )
