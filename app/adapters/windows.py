"""Windows interactive-desktop adapter. Coordinates are physical virtual-screen pixels."""

import ctypes as ct
import os
import platform
import string
import subprocess
from contextlib import contextmanager
from ctypes import wintypes as wt
from pathlib import Path
from typing import NamedTuple

from mss import MSS
from PIL import Image

_APPS = {"calculator": "calc.exe", "notepad": "notepad.exe"}
_BUTTONS = {"left": (0x02, 0x04), "right": (0x08, 0x10), "middle": (0x20, 0x40)}
_WHEEL, _WHEEL_DELTA = 0x0800, 120
_EXTENDED, _KEYUP, _UNICODE = 1, 2, 4
_EXTENDED_KEYS = {
    "insert",
    "delete",
    "pageup",
    "pagedown",
    "home",
    "end",
    "left",
    "up",
    "right",
    "down",
    "divide",
}
KEYS = {
    **{c: ord(c.upper()) for c in string.ascii_lowercase + string.digits},
    **{f"f{i}": 0x6F + i for i in range(1, 13)},
    "backspace": 0x08,
    "tab": 0x09,
    "enter": 0x0D,
    "shift": 0x10,
    "ctrl": 0x11,
    "alt": 0x12,
    "esc": 0x1B,
    "space": 0x20,
    "pageup": 0x21,
    "pagedown": 0x22,
    "end": 0x23,
    "home": 0x24,
    "left": 0x25,
    "up": 0x26,
    "right": 0x27,
    "down": 0x28,
    "insert": 0x2D,
    "delete": 0x2E,
    "multiply": 0x6A,
    "add": 0x6B,
    "subtract": 0x6D,
    "decimal": 0x6E,
    "divide": 0x6F,
}


class WindowFocus(NamedTuple):
    """Ephemeral identity of a keyboard target. Never include window text."""

    hwnd: int
    pid: int
    child: int
    rect: tuple[int, int, int, int]


class _GUIThreadInfo(ct.Structure):
    _fields_ = [
        ("cbSize", wt.DWORD),
        ("flags", wt.DWORD),
        ("hwndActive", wt.HWND),
        ("hwndFocus", wt.HWND),
        ("hwndCapture", wt.HWND),
        ("hwndMenuOwner", wt.HWND),
        ("hwndMoveSize", wt.HWND),
        ("hwndCaret", wt.HWND),
        ("rcCaret", wt.RECT),
    ]


class _Mouse(ct.Structure):
    _fields_ = [
        ("dx", wt.LONG),
        ("dy", wt.LONG),
        ("data", wt.DWORD),
        ("flags", wt.DWORD),
        ("time", wt.DWORD),
        ("extra", ct.c_size_t),
    ]


class _Keyboard(ct.Structure):
    _fields_ = [
        ("vk", wt.WORD),
        ("scan", wt.WORD),
        ("flags", wt.DWORD),
        ("time", wt.DWORD),
        ("extra", ct.c_size_t),
    ]


class _Payload(ct.Union):
    _fields_ = [("mouse", _Mouse), ("keyboard", _Keyboard)]


class _Input(ct.Structure):
    _anonymous_ = ("payload",)
    _fields_ = [("kind", wt.DWORD), ("payload", _Payload)]


def _mouse(flags: int, data: int = 0) -> _Input:
    return _Input(kind=0, mouse=_Mouse(flags=flags, data=data))


def _keyboard(vk: int, flags: int, scan: int = 0) -> _Input:
    return _Input(kind=1, keyboard=_Keyboard(vk, scan, flags))


def _rect(monitor: dict) -> dict:
    return {
        "x": monitor["left"],
        "y": monitor["top"],
        "width": monitor["width"],
        "height": monitor["height"],
    }


class WindowsAdapter:
    def __init__(self) -> None:
        if os.name != "nt":
            raise OSError("DotBridge requires an interactive Windows desktop")
        self._user = user = ct.WinDLL("user32", use_last_error=True)
        user.SetThreadDpiAwarenessContext.argtypes = [wt.HANDLE]
        user.SetThreadDpiAwarenessContext.restype = wt.HANDLE
        user.MonitorFromPoint.argtypes = [wt.POINT, wt.DWORD]
        user.MonitorFromPoint.restype = wt.HMONITOR
        user.SetPhysicalCursorPos.argtypes = [wt.INT, wt.INT]
        user.GetPhysicalCursorPos.argtypes = [wt.LPPOINT]
        user.GetForegroundWindow.argtypes = []
        user.GetForegroundWindow.restype = wt.HWND
        user.GetWindowThreadProcessId.argtypes = [wt.HWND, wt.LPDWORD]
        user.GetWindowThreadProcessId.restype = wt.DWORD
        user.GetGUIThreadInfo.argtypes = [wt.DWORD, ct.POINTER(_GUIThreadInfo)]
        user.GetWindowRect.argtypes = [wt.HWND, wt.LPRECT]
        user.SendInput.argtypes = [wt.UINT, ct.POINTER(_Input), wt.INT]
        user.SendInput.restype = wt.UINT
        self._dpi = ct.WinDLL("shcore").GetDpiForMonitor
        self._dpi.argtypes = [
            wt.HMONITOR,
            wt.INT,
            ct.POINTER(wt.UINT),
            ct.POINTER(wt.UINT),
        ]

        get_system_dir = ct.WinDLL("kernel32", use_last_error=True).GetSystemDirectoryW
        get_system_dir.argtypes = [wt.LPWSTR, wt.UINT]
        path = ct.create_unicode_buffer(32768)
        if not 0 < get_system_dir(path, len(path)) < len(path):
            raise OSError("Windows system directory unavailable")
        self._system = Path(path.value)

    @contextmanager
    def _physical_pixels(self):
        # FastAPI worker threads may have different DPI awareness. Restore on exit.
        previous = self._user.SetThreadDpiAwarenessContext(-4)  # PER_MONITOR_AWARE_V2
        if not previous:
            raise ct.WinError(ct.get_last_error())
        try:
            yield
        finally:
            self._user.SetThreadDpiAwarenessContext(previous)

    def device(self) -> dict:
        with self._physical_pixels(), MSS() as desktop:
            screen, *panels = desktop.monitors
            monitors = []
            for panel in panels:
                rect = _rect(panel)
                handle = self._user.MonitorFromPoint(wt.POINT(rect["x"], rect["y"]), 0)
                dx, dy = wt.UINT(), wt.UINT()
                if not handle or self._dpi(handle, 0, ct.byref(dx), ct.byref(dy)):
                    raise OSError("Display configuration unavailable")
                monitors.append(
                    {
                        **rect,
                        "dpi_x": dx.value,
                        "dpi_y": dy.value,
                        "primary": panel["is_primary"],
                    }
                )
        return {
            "name": platform.node(),
            "os": f"Windows {platform.release()}",
            "screen": _rect(screen),
            "monitors": monitors,
            "apps": list(_APPS),
        }

    def capture(self, region: dict) -> Image.Image:
        with self._physical_pixels(), MSS() as desktop:
            shot = desktop.grab(
                {
                    "left": region["x"],
                    "top": region["y"],
                    "width": region["width"],
                    "height": region["height"],
                }
            )
            return Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")

    def focus(self) -> WindowFocus | None:
        """Read the foreground thread without attaching to or activating it."""
        api = self._user
        info = _GUIThreadInfo(cbSize=ct.sizeof(_GUIThreadInfo))
        pid, rect = wt.DWORD(), wt.RECT()
        try:
            with self._physical_pixels():
                hwnd = api.GetForegroundWindow()
                if (
                    not hwnd
                    or not api.GetWindowThreadProcessId(hwnd, ct.byref(pid))
                    or not pid.value
                    or not api.GetGUIThreadInfo(0, ct.byref(info))
                    or info.hwndActive != hwnd
                    or not info.hwndFocus
                    or info.flags & 0x1E  # move/resize or menu mode, not caret blink
                    or info.hwndCapture
                    or not api.GetWindowRect(hwnd, ct.byref(rect))
                    or rect.left >= rect.right
                    or rect.top >= rect.bottom
                    or api.GetForegroundWindow() != hwnd
                ):
                    return None
                bounds = (rect.left, rect.top, rect.right, rect.bottom)
                return WindowFocus(hwnd, pid.value, info.hwndFocus, bounds)
        except OSError:
            return None

    def _position(self, x: int, y: int) -> None:
        # A virtual desktop can contain gaps. MONITOR_DEFAULTTONULL rejects them.
        if not all(type(v) is int and -(2**31) <= v < 2**31 for v in (x, y)):
            raise ValueError("Invalid Windows coordinates")
        with self._physical_pixels():
            if not self._user.MonitorFromPoint(wt.POINT(x, y), 0):
                raise ValueError("Point outside active displays")
            # Direct physical positioning avoids normalized absolute mouse rounding.
            if not self._user.SetPhysicalCursorPos(x, y):
                raise ct.WinError(ct.get_last_error())
            actual = wt.POINT()
            if not self._user.GetPhysicalCursorPos(ct.byref(actual)) or (
                actual.x,
                actual.y,
            ) != (x, y):
                raise OSError("Cursor position changed or clipped")

    def _send(self, events: list[_Input], *, chord: bool = False) -> None:
        # One SendInput batch keeps down/up events together. If Windows accepts
        # only a prefix, release just the held inputs without replaying the action.
        n = len(events)
        size = ct.sizeof(_Input)
        sent = self._user.SendInput(n, (_Input * n)(*events), size)
        if sent == n:
            return
        if sent:
            if chord:
                # Chords press all keys then release them in reverse order.
                held = min(sent, n - sent)
                releases = events[-held:]
            else:
                # Clicks and UTF-16 units are adjacent pairs.
                releases = events[sent : sent + sent % 2]
            if releases:
                count = len(releases)
                self._user.SendInput(count, (_Input * count)(*releases), size)
        raise OSError("Windows rejected one or more input events")

    def click(self, x: int, y: int, button: str, count: int) -> None:
        if button not in _BUTTONS or count not in (1, 2):
            raise ValueError("Unsupported click")
        events = [_mouse(flag) for flag in _BUTTONS[button]] * count
        self._position(x, y)
        self._send(events)

    def scroll(self, x: int, y: int, steps: int) -> None:
        if not 1 <= abs(steps) <= 20:
            raise ValueError("Invalid wheel count")
        self._position(x, y)
        self._send([_mouse(_WHEEL, steps * _WHEEL_DELTA)])

    def key(self, keys: list[str]) -> None:
        if not keys or any(k not in KEYS for k in keys) or len(set(keys)) != len(keys):
            raise ValueError("Invalid key combination")
        codes = [(KEYS[k], _EXTENDED if k in _EXTENDED_KEYS else 0) for k in keys]
        down = [_keyboard(vk, flags) for vk, flags in codes]
        up = [_keyboard(vk, flags | _KEYUP) for vk, flags in reversed(codes)]
        self._send(down + up, chord=True)

    def type_text(self, text: str) -> None:
        # VK_PACKET accepts UTF-16 code units, including both halves of a surrogate pair.
        if not text:
            raise ValueError("Empty input")
        data = text.replace("\r\n", "\r").replace("\n", "\r").encode("utf-16le")
        units = memoryview(data).cast("H")
        self._send(
            [
                _keyboard(0, flags, unit)
                for unit in units
                for flags in (_UNICODE, _UNICODE | _KEYUP)
            ]
        )

    def launch(self, app: str) -> None:
        if app not in _APPS:
            raise ValueError("Application not allowed")
        subprocess.Popen(
            [str(self._system / _APPS[app])], cwd=self._system, shell=False
        )
