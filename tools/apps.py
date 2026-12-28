"""Exercise Windows Calculator and a disposable, offline Edge tab via the workbench."""

import ctypes as ct
import json
import subprocess
import sys
import time
from contextlib import contextmanager
from ctypes import wintypes as wt

import psutil
from playwright.sync_api import sync_playwright

from app.adapters.windows import WindowsAdapter
from tools.lab import client, save, wait

EDGE_TITLE = "V6 Offline Bench"
EDGE_PAGE = """<!DOCTYPE html><meta charset="utf-8"><title>V6 Offline Bench</title>
<style>body {background:#eff5fb;color:#122a42;font:30px Segoe UI;padding:64px}
button,input{font:inherit;padding:12px;margin:16px 0}</style>
<h1>V6 Offline Bench</h1>
<p>Sample price ¥25.00</p>
<label>Test field <input aria-label="Test field" autocomplete="off"></label>
<button onclick="document.querySelector('p').textContent='Recorded '+document.querySelector('input').value">
Confirm test</button>"""


def edge_target():
    with sync_playwright() as pw:
        driver = pw.chromium.launch(
            channel="msedge",
            headless=False,
            args=["--force-renderer-accessibility", "--no-first-run"],
        )
        page = driver.new_page(viewport={"width": 1100, "height": 720})
        page.set_content(EDGE_PAGE)
        page.bring_to_front()
        print("ready", flush=True)
        sys.stdin.readline()
        driver.close()


class Target(WindowsAdapter):
    permitted = None

    def verify(self):
        focus = self.focus()
        if not focus or (focus.hwnd, focus.pid) != self.permitted:
            raise ValueError("Wrong foreground window")
        return focus

    def _position(self, x, y):
        focus = self.verify()
        left, top, right, bottom = focus.rect
        if not (left < x < right and top < y < bottom):
            raise ValueError("Outside test target")
        super()._position(x, y)

    def type_text(self, text):
        self.verify()
        if text != "V6-test":
            raise ValueError("Invalid test text")
        super().type_text(text)

    def key(self, keys):
        self.verify()
        if keys not in (["5"], ["enter"]):
            raise ValueError("Invalid test keys")
        super().key(keys)

    def element(self, *args):
        self.verify()
        super().element(*args)


def find_window(adapter, calculator):
    focus = adapter.focus()
    if not focus:
        return
    windows = [w for w in adapter.windows() if w["hwnd"] == focus.hwnd]
    if not windows:
        return
    name = psutil.Process(focus.pid).name().lower()
    title = windows[0]["title"]
    if calculator:
        if name not in (
            "calculatorapp.exe",
            "calculator.exe",
            "applicationframehost.exe",
        ) or title not in ("计算器", "Calculator"):
            return
    elif name != "msedge.exe" or EDGE_TITLE not in title:
        return
    return focus.hwnd, focus.pid


@contextmanager
def target(adapter, calculator):
    if calculator:
        if any(w["title"] in ("计算器", "Calculator") for w in adapter.windows()):
            raise RuntimeError("Calculator already in use")
        subprocess.Popen(["calc.exe"])
    else:
        edge = subprocess.Popen(
            [sys.executable, "-m", "tools.apps", "--edge"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        assert edge.stdout.readline().strip() == "ready"
    try:
        adapter.permitted = wait(lambda: find_window(adapter, calculator))
        time.sleep(0.7)
        yield
    finally:
        if (
            calculator
            and adapter.permitted
            and any(
                (w["hwnd"], w["pid"]) == adapter.permitted
                and w["title"] in ("计算器", "Calculator")
                for w in adapter.windows()
            )
        ):
            adapter._user.PostMessageW(adapter.permitted[0], 0x10, 0, 0)
        elif not calculator:
            edge.stdin.close()
            edge.wait(timeout=8)
        adapter.permitted = None


def tree(page):
    wait(lambda: page.evaluate("valid() && performance.now()-live.link.painted>105"))
    page.click("#readTree")
    wait(lambda: page.evaluate("!pending"))
    nodes = page.evaluate("frame?.tree?.nodes")
    if not nodes:
        raise AssertionError(page.inner_text("#feedback"))
    return nodes


def node(nodes, *names):
    return next(n for n in nodes if n["name"] in names and n["actions"])


def act(page, action):
    # Wait for focus, hover and UIA activation animations to settle. A rejected
    # input or an uncertain receipt aborts the run and is never retried.
    wait(lambda: page.evaluate("valid() && performance.now()-live.link.painted>175"))
    if action["type"] == "click":
        # The test issues the click on the actual scaled Canvas, not a saved
        # coordinate command, after rechecking the visible control bounds.
        positioned = page.locator("#screen").bounding_box()
        w, h = page.evaluate("[frame.width,frame.height]")
        x = positioned["x"] + (action["x"] + 0.5) * positioned["width"] / w
        y = positioned["y"] + (action["y"] + 0.5) * positioned["height"] / h
    else:
        page.fill("#command", json.dumps(action))
    previous = page.evaluate("lab.frames.length")
    with page.expect_response(
        lambda response: response.url.endswith("/api/execute")
    ) as response:
        if action["type"] == "click":
            page.mouse.click(x, y)
        else:
            page.click("#executeCommand")
    r = response.value.json()
    assert r.get("status") == "sent" and not r["captured"] and not r["frame"], (
        r.get("detail"),
        r.get("status"),
        r.get("reason"),
    )
    if action["type"] == "click":
        assert all(
            abs(a - b) <= 2 for a, b in zip(r["physical"], [action["x"], action["y"]])
        )
    wait(lambda: page.evaluate("!pending && valid()"))
    page.wait_for_timeout(680)
    assert page.evaluate("lab.frames.length") > previous
    return [action["type"], r["physical"], r["elapsed_ms"]]


def click(n):
    b = n["bounds"]
    return {
        "type": "click",
        "x": b["x"] + b["width"] // 2,
        "y": b["y"] + b["height"] // 2,
    }


def run_case(adapter, calculator, relay):
    with target(adapter, calculator), client(adapter, relay=relay) as page:
        assert adapter.device()["screen"]["x"] == adapter.device()["screen"]["y"] == 0
        nodes = tree(page)
        actions = []
        if calculator:
            actions.append(act(page, click(node(nodes, "七", "Seven", "7"))))
            plus = node(tree(page), "加", "Plus")
            actions.append(
                act(
                    page,
                    {"type": "element", "element_id": plus["id"], "action": "invoke"},
                )
            )
            actions.append(act(page, {"type": "key", "keys": ["5"]}))
            actions.append(act(page, {"type": "key", "keys": ["enter"]}))
            assert any(n["name"] in ("显示为 12", "Display is 12") for n in tree(page))
            result = "7 + 5 = 12"
        else:
            edit = node(nodes, "Test field")
            actions.append(act(page, click(edit)))
            actions.append(act(page, {"type": "text", "text": "V6-test"}))
            button = node(tree(page), "Confirm test")
            actions.append(act(page, click(button)))
            assert any(n["name"] == "Recorded V6-test" for n in tree(page))
            result = "Recorded V6-test"
        page.wait_for_timeout(1000)
        summary = page.evaluate("""() => ({first_ms:lab.frames[0].time-lab.start,
           candidates:live.link.candidates, frames:lab.frames.length,
           screen_requests:lab.screens})""")
        assert summary["candidates"] == (
            ["relay", "relay"] if relay else ["host", "host"]
        )
        assert summary["screen_requests"] == 0
        return dict(verified_by_uia=result, actions=actions, **summary)


def main():
    user, original = ct.windll.user32, wt.POINT()
    user.GetCursorPos(ct.byref(original))
    data = {}
    adapter = Target()
    background = subprocess.Popen(
        [sys.executable, "-m", "tools.test_window", "--backdrop"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert background.stdout.readline()
        for relay in (False, True):
            for calculator in (True, False):
                key = ("relay-" if relay else "direct-") + (
                    "calculator" if calculator else "edge"
                )
                print(key, flush=True)
                data[key] = run_case(adapter, calculator, relay)
                print(data[key], flush=True)
                save("windows-apps", data)
    finally:
        background.stdin.close()
        background.wait(timeout=6)
        user.SetCursorPos(original.x, original.y)


if __name__ == "__main__":
    if "--edge" in sys.argv:
        edge_target()
    else:
        main()
