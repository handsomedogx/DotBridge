"""One opt-in, guarded WSS Start-menu click. Never reuse or close prior app windows."""

import argparse
import ctypes as ct
import json
from ctypes import wintypes as wt
from types import SimpleNamespace

import psutil
from playwright.sync_api import sync_playwright

from app.adapters.automation import _apartment, _walk
from app.adapters.dxgi import DxgiCapture
from app.adapters.windows import _ENUM_PROC, WindowsAdapter
from tools.apps import find_window
from tools.lab import wait
from tools.target_lab import bench


class StartTest(WindowsAdapter):
    allowed = None
    count = 0

    def menu(self):
        # Only this test identifies the target process and app label. The
        # product compares window identities independently of all app names.
        for w in self.hit_snapshot().windows:
            if (
                not w.parent
                and psutil.Process(w.pid).name().lower()
                == "startmenuexperiencehost.exe"
            ):
                return w
        return None

    def is_start(self):
        return self.menu() is not None

    def launcher(self):
        window = self.menu()
        if not window:
            return None
        with _apartment(), self._physical_pixels():
            tree = _walk(
                SimpleNamespace(hwnd=window.hwnd, pid=window.pid),
                self.device()["screen"],
            )
        for node in tree["nodes"]:
            if (
                node["name"].strip().lower() in ("计算器", "calculator")
                and node["state"]["enabled"]
                and node["type"]
                in ("ListItem", "Button", "Text", "MenuItem", "Hyperlink")
            ):
                r = node["bounds"]
                point = r["x"] + r["width"] // 2, r["y"] + r["height"] // 3
                if (
                    self._user.GetAncestor(
                        self._user.WindowFromPhysicalPoint(wt.POINT(*point)), 2
                    )
                    == window.hwnd
                ):
                    return point
        return None

    def click(self, x, y, button, count):
        if (
            not self.allowed
            or self.allowed != (x, y)
            or self.launcher() != (x, y)
            or button != "left"
            or count != 1
            or self.count
        ):
            raise ValueError("test_not_authorized")
        self.count += 1
        super().click(x, y, button, count)


def run():
    adapter = StartTest()
    previous = set()

    @_ENUM_PROC
    def remember(hwnd, _):
        previous.add(hwnd)
        return True

    assert adapter._user.EnumWindows(remember, 0)
    previous.update(w.hwnd for w in adapter.hit_snapshot().windows)
    previous_pids = {
        p.pid
        for p in psutil.process_iter(["name"])
        if (p.info["name"] or "").lower() == "calculatorapp.exe"
    }
    opened_menu = None
    old = wt.POINT()
    adapter._user.GetCursorPos(ct.byref(old))
    report = {
        "stage": "start-menu",
        "started": False,
        "clicked": False,
        "opened": False,
    }
    try:
        with sync_playwright() as pw, bench(pw, adapter, DxgiCapture, report) as page:
            if adapter.is_start():
                raise RuntimeError("Menu already open")
            adapter.key(["ctrl", "esc"])
            opened_menu = wait(adapter.menu, 5)
            report["started"] = True
            page.wait_for_timeout(1200)
            point = adapter.launcher()
            report["found"] = bool(point)
            if not point:
                f = adapter.focus()
                if f and adapter.is_start():
                    nodes = adapter.accessibility(f, adapter.device()["screen"])[
                        "nodes"
                    ]
                    report["visible_count"] = len(nodes)
                    report["matching_types"] = [
                        n["type"]
                        for n in nodes
                        if "计算器" in n["name"] or "calculator" in n["name"].lower()
                    ]
                return report
            adapter.allowed = point
            snapshot = adapter.hit_snapshot()
            report["hit"] = adapter.verify_hit(snapshot, *point)
            report["different_from_foreground"] = (
                snapshot.at(*point) != adapter._user.GetForegroundWindow()
            )
            report["point"] = point
            wait(lambda: page.evaluate("valid()"))
            page.evaluate("p=>lab.observe(p)", {"x": point[0], "y": point[1]})
            page.wait_for_timeout(210)
            assert adapter.launcher() == point
            data = page.evaluate(
                "lab.execute",
                [
                    {"type": "click", "x": point[0], "y": point[1]},
                    [point[0] - 10, point[1] - 10, 20, 20],
                ],
            )
            report["receipt"] = data
            report["clicked"] = adapter.count == 1
            if data["status"] != "sent":
                return report
            hwnd, pid = wait(lambda: find_window(adapter, True), 8)
            report["opened"] = True
            report["new_window"] = hwnd not in previous
            report["visible_ms"] = round(
                wait(lambda: page.evaluate("lab.latency"), 6), 2
            )
            identity = adapter._window_identity(hwnd)
            if (
                hwnd not in previous
                and pid not in previous_pids
                and identity
                and any(
                    w["hwnd"] == hwnd
                    and w["pid"] == pid
                    and w["identity"] == identity
                    and w["title"] in ("计算器", "Calculator")
                    for w in adapter.windows()
                )
            ):
                adapter._user.PostMessageW(hwnd, 0x10, 0, 0)
    finally:
        if (
            opened_menu
            and adapter.menu() == opened_menu
            and psutil.Process(adapter._window_pid(adapter._user.GetForegroundWindow()))
            .name()
            .lower()
            in ("searchhost.exe", "startmenuexperiencehost.exe")
        ):
            adapter.key(["esc"])
        adapter._user.SetPhysicalCursorPos(old.x, old.y)
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--real", required=True, action="store_true")
    parser.parse_args()
    result = run()
    print(json.dumps(result, indent=2))
    if not result["opened"]:
        raise SystemExit(1)
