"""Windows interactive-desktop adapter. Coordinates are physical virtual-screen pixels."""

import ctypes as ct
import os
import platform
import string
import time
from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar
from ctypes import wintypes as wt
from typing import NamedTuple

from mss import MSS
from PIL import Image

from app.adapters import hits
from app.adapters.automation import Automation

_ENUM_PROC = getattr(ct, "WINFUNCTYPE", ct.CFUNCTYPE)(wt.BOOL, wt.HWND, wt.LPARAM)
_BUTTONS = {"left": (0x02, 0x04), "right": (0x08, 0x10), "middle": (0x20, 0x40)}
_pointer_check = ContextVar("pointer_check", default=None)
_WHEELS = {"vertical": 0x0800, "horizontal": 0x1000}
_WHEEL_DELTA = 120
_CF_UNICODETEXT = 13
_MAX_CLIPBOARD_UNITS = 65536
_WS_EX_TOOLWINDOW = 0x80
_WS_EX_APPWINDOW = 0x40000
_WS_EX_NOACTIVATE = 0x08000000
_GA_ROOT = 2
_GW_OWNER = 4
_GUI_INMOVESIZE = 0x0002
_GUI_MENU_FLAGS = 0x0004 | 0x0008 | 0x0010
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
    "numlock",
    "printscreen",
    "browser_back",
    "browser_forward",
    "browser_refresh",
    "browser_stop",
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
    "pause": 0x13,
    "capslock": 0x14,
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
    "printscreen": 0x2C,
    "insert": 0x2D,
    "delete": 0x2E,
    "multiply": 0x6A,
    "add": 0x6B,
    "subtract": 0x6D,
    "decimal": 0x6E,
    "divide": 0x6F,
    "numlock": 0x90,
    "scrolllock": 0x91,
    "browser_back": 0xA6,
    "browser_forward": 0xA7,
    "browser_refresh": 0xA8,
    "browser_stop": 0xA9,
    # OEM virtual keys refer to positions on a US keyboard. Use type_text
    # instead when an exact character is needed on any installed layout.
    "semicolon": 0xBA,
    "equal": 0xBB,
    "comma": 0xBC,
    "minus": 0xBD,
    "period": 0xBE,
    "slash": 0xBF,
    "backtick": 0xC0,
    "bracketleft": 0xDB,
    "backslash": 0xDC,
    "bracketright": 0xDD,
    "quote": 0xDE,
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


class WindowsAdapter(Automation):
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
        user.GetClassNameW.argtypes = [wt.HWND, wt.LPWSTR, wt.INT]
        user.WindowFromPhysicalPoint.argtypes = [wt.POINT]
        user.WindowFromPhysicalPoint.restype = wt.HWND
        user.GetTopWindow.argtypes = [wt.HWND]
        user.GetTopWindow.restype = wt.HWND
        user.GetClassLongW.argtypes = [wt.HWND, wt.INT]
        user.GetClassLongW.restype = wt.DWORD
        user.EnumWindows.argtypes = [_ENUM_PROC, wt.LPARAM]
        user.GetAncestor.argtypes = [wt.HWND, wt.UINT]
        user.GetAncestor.restype = wt.HWND
        user.GetShellWindow.argtypes = []
        user.GetShellWindow.restype = wt.HWND
        user.GetWindowLongW.argtypes = [wt.HWND, wt.INT]
        user.GetWindowLongW.restype = wt.LONG
        user.GetWindowTextW.argtypes = [wt.HWND, wt.LPWSTR, wt.INT]
        user.GetWindow.argtypes = [wt.HWND, wt.UINT]
        user.GetWindow.restype = wt.HWND
        user.IsWindowVisible.argtypes = [wt.HWND]
        user.IsWindowEnabled.argtypes = [wt.HWND]
        user.IsIconic.argtypes = [wt.HWND]
        user.IsHungAppWindow.argtypes = [wt.HWND]
        user.ShowWindowAsync.argtypes = [wt.HWND, wt.INT]
        user.SetForegroundWindow.argtypes = [wt.HWND]
        user.SendInput.argtypes = [wt.UINT, ct.POINTER(_Input), wt.INT]
        user.SendInput.restype = wt.UINT
        self._dpi = ct.WinDLL("shcore").GetDpiForMonitor
        self._dpi.argtypes = [
            wt.HMONITOR,
            wt.INT,
            ct.POINTER(wt.UINT),
            ct.POINTER(wt.UINT),
        ]

        self._dwm_attribute = ct.WinDLL("dwmapi").DwmGetWindowAttribute
        self._dwm_attribute.argtypes = [wt.HWND, wt.DWORD, wt.LPVOID, wt.DWORD]
        user.GetClipboardSequenceNumber.argtypes = []
        user.GetClipboardSequenceNumber.restype = wt.DWORD
        user.OpenClipboard.argtypes = [wt.HWND]
        user.CloseClipboard.argtypes = []
        user.IsClipboardFormatAvailable.argtypes = [wt.UINT]
        user.GetClipboardData.argtypes = [wt.UINT]
        user.GetClipboardData.restype = wt.HANDLE
        self._kernel = kernel = ct.WinDLL("kernel32", use_last_error=True)
        kernel.GlobalSize.argtypes = [wt.HGLOBAL]
        kernel.GlobalSize.restype = ct.c_size_t
        kernel.GlobalLock.argtypes = [wt.HGLOBAL]
        kernel.GlobalLock.restype = wt.LPVOID
        kernel.GlobalUnlock.argtypes = [wt.HGLOBAL]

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

    def _validate_point(self, x: int, y: int) -> None:
        # A virtual desktop can contain gaps. MONITOR_DEFAULTTONULL rejects them.
        if not all(type(v) is int and -(2**31) <= v < 2**31 for v in (x, y)):
            raise ValueError("Invalid Windows coordinates")
        if not self._user.MonitorFromPoint(wt.POINT(x, y), 0):
            raise ValueError("Point outside active displays")

    def keyboard_focus(self, focus: WindowFocus) -> tuple | None:
        """A real native edit has its own HWND. Virtual controls need UIA."""
        if not focus or self.focus() != focus:
            return None
        api = self._user
        try:
            identity = self._window_identity(focus.child)
            if not identity:
                return None
            thread, name = identity
            if name.lower() in {
                "edit",
                "richedit",
                "richedit20a",
                "richedit20w",
                "richedit50w",
            }:
                if (
                    api.GetAncestor(focus.child, _GA_ROOT) != focus.hwnd
                    or not api.IsWindowEnabled(focus.child)
                    or not api.IsWindowVisible(focus.child)
                    or self.focus() != focus
                ):
                    return None
                return "native", focus.hwnd, focus.pid, focus.child, thread, name
        except OSError:
            return None
        return super().keyboard_focus(focus)

    def hit_snapshot(self) -> hits.HitSnapshot:
        """Record dispatch identities without window titles or UIA tree reads."""
        with self._physical_pixels():
            previous = getattr(self, "_last_hits", None)
            observed = hits.observe(self._user, self._dwm_attribute, previous)
            self._last_hits = observed
            return observed

    def verify_hit(self, snapshot: hits.HitSnapshot, x: int, y: int) -> bool:
        """Before pressing a button, reject unrelated mouse capture and resize."""
        with self._physical_pixels():
            self._validate_point(x, y)
            info = _GUIThreadInfo(cbSize=ct.sizeof(_GUIThreadInfo))
            if not self._user.GetGUIThreadInfo(0, ct.byref(info)):
                raise ValueError("window_changed")
            # Ordinary capture redirects input irrespective of the pointer.
            # A menu loop may itself hold capture for the visible popup.
            if (info.flags & _GUI_INMOVESIZE) or (
                info.hwndCapture and not info.flags & _GUI_MENU_FLAGS
            ):
                raise ValueError("target_occluded")
            return hits.verify(self._user, snapshot, x, y)

    def target_visible(self, focus: WindowFocus, x: int, y: int) -> bool:
        """Check a physical hit without moving the pointer or activating a window."""
        if not focus or self.focus() != focus:
            return False
        user = self._user
        with self._physical_pixels():
            try:
                self._validate_point(x, y)
            except ValueError:
                return False
            hit = user.WindowFromPhysicalPoint(wt.POINT(x, y))
            if (
                not hit
                or not user.IsWindowVisible(hit)
                or not user.IsWindowEnabled(hit)
            ):
                return False
            root = user.GetAncestor(hit, _GA_ROOT)
            if not root or user.IsIconic(root) or not user.IsWindowEnabled(root):
                return False
            if root != focus.hwnd:
                # An owned popup can itself cover the original target. Only
                # accept an auxiliary hit outside the foreground rectangle.
                left, top, right, bottom = focus.rect
                if (left <= x < right and top <= y < bottom) or (
                    user.GetWindow(root, _GW_OWNER) != focus.hwnd
                    or self._window_pid(root) != focus.pid
                ):
                    return False
            return self.focus() == focus

    def _position(self, x: int, y: int) -> None:
        with self._physical_pixels():
            self._validate_point(x, y)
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

    @contextmanager
    def guard_pointer(self, check):
        token = _pointer_check.set(check)
        try:
            yield
        finally:
            _pointer_check.reset(token)

    def _aim(self, x, y):
        self._position(x, y)
        # Hover may have opened another window. Revalidate before pressing
        # or scrolling, and ensure the pointer stayed put during that check.
        if check := _pointer_check.get():
            check()
            with self._physical_pixels():
                actual = wt.POINT()
                if not self._user.GetPhysicalCursorPos(ct.byref(actual)) or (
                    actual.x,
                    actual.y,
                ) != (x, y):
                    raise ValueError("invalid_point")

    def click(self, x: int, y: int, button: str, count: int) -> None:
        if button not in _BUTTONS or count not in (1, 2):
            raise ValueError("Unsupported click")
        events = [_mouse(flag) for flag in _BUTTONS[button]] * count
        self._aim(x, y)
        self._send(events)

    def move(self, x: int, y: int) -> None:
        """Hover by positioning without injecting any button event."""
        self._position(x, y)

    def drag(
        self,
        x: int,
        y: int,
        to_x: int,
        to_y: int,
        duration_ms: int,
        button: str,
        *,
        cancelled: Callable[[], bool] | None = None,
    ) -> None:
        if (
            button not in ("left", "right")
            or type(duration_ms) is not int
            or not 50 <= duration_ms <= 1000
        ):
            raise ValueError("Invalid drag button or duration")
        count = max(4, round(duration_ms / 16))
        with self._physical_pixels():
            self._validate_point(x, y)
            self._validate_point(to_x, to_y)
            points = [
                (x + round((to_x - x) * i / count), y + round((to_y - y) * i / count))
                for i in range(1, count + 1)
            ]
            # Do not press the button before checking every planned sample.
            for point in points:
                self._validate_point(*point)
        if cancelled and cancelled():
            raise InterruptedError("Drag stopped")
        self._aim(x, y)
        down, up = _BUTTONS[button]
        self._send([_mouse(down)])
        try:
            start = time.monotonic()
            for i, point in enumerate(points, 1):
                target = start + i * duration_ms / (1000 * count)
                time.sleep(max(0, target - time.monotonic()))
                if cancelled and cancelled():
                    raise InterruptedError("Drag stopped")
                self._position(*point)
        finally:
            self._send([_mouse(up)])

    def scroll(self, x: int, y: int, steps: int, axis: str = "vertical") -> None:
        if type(steps) is not int or not 1 <= abs(steps) <= 20 or axis not in _WHEELS:
            raise ValueError("Invalid wheel count or axis")
        self._aim(x, y)
        self._send([_mouse(_WHEELS[axis], steps * _WHEEL_DELTA)])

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

    def _window_pid(self, hwnd: int) -> int:
        pid = wt.DWORD()
        self._user.GetWindowThreadProcessId(hwnd, ct.byref(pid))
        return pid.value

    def _window_identity(self, hwnd: int) -> tuple[int, str] | None:
        """Only kept behind a short-lived selection token. Captions may change."""
        thread = self._user.GetWindowThreadProcessId(hwnd, None)
        name = ct.create_unicode_buffer(257)
        if not thread or not self._user.GetClassNameW(hwnd, name, len(name)):
            return None
        return thread, name.value

    def _window(self, hwnd: int, expected_pid: int | None = None) -> dict | None:
        """Inspect one switchable top-level window in the current desktop."""
        user = self._user
        pid = self._window_pid(hwnd)
        if not pid or expected_pid is not None and pid != expected_pid:
            return None
        style = user.GetWindowLongW(hwnd, -20)  # GWL_EXSTYLE
        cloaked = wt.DWORD()
        rect = wt.RECT()
        if (
            hwnd == user.GetShellWindow()
            or user.GetAncestor(hwnd, _GA_ROOT) != hwnd
            or not user.IsWindowVisible(hwnd)
            or not user.IsWindowEnabled(hwnd)
            or style & (_WS_EX_TOOLWINDOW | _WS_EX_NOACTIVATE)
            or (user.GetWindow(hwnd, _GW_OWNER) and not style & _WS_EX_APPWINDOW)
            or user.IsHungAppWindow(hwnd)
            or self._dwm_attribute(hwnd, 14, ct.byref(cloaked), ct.sizeof(cloaked))
            or cloaked.value  # DWMWA_CLOAKED includes other virtual desktops.
            or not user.GetWindowRect(hwnd, ct.byref(rect))
            or rect.right <= rect.left
            or rect.bottom <= rect.top
        ):
            return None
        title = ct.create_unicode_buffer(513)
        if not user.GetWindowTextW(hwnd, title, len(title)):
            return None
        # A caption may have been truncated between UTF-16 surrogate halves.
        name = title.value.strip().encode("utf-8", "replace").decode("utf-8")
        identity = self._window_identity(hwnd)
        if not name or not identity or self._window_pid(hwnd) != pid:
            return None
        return {
            "hwnd": hwnd,
            "pid": pid,
            "identity": identity,
            "title": name,
            "rect": {
                "x": rect.left,
                "y": rect.top,
                "width": rect.right - rect.left,
                "height": rect.bottom - rect.top,
            },
            "active": user.GetForegroundWindow() == hwnd,
            "minimized": bool(user.IsIconic(hwnd)),
        }

    def windows(self) -> list[dict]:
        """Only called on explicit window-list requests. Preserve Windows Z order."""
        handles = []

        @_ENUM_PROC
        def collect(hwnd, _):
            handles.append(hwnd)
            return True

        with self._physical_pixels():
            if not self._user.EnumWindows(collect, 0):
                raise OSError("Cannot enumerate windows")
            return [w for hwnd in handles if (w := self._window(hwnd)) is not None]

    def switch_window(self, window: dict) -> None:
        """Revalidate the server-side identity and confirm focus after activation."""
        hwnd, pid = window.get("hwnd"), window.get("pid")
        if (
            type(hwnd) is not int
            or not 0 < hwnd <= ct.c_size_t(-1).value
            or type(pid) is not int
            or not 0 < pid <= 0xFFFFFFFF
        ):
            raise ValueError("Invalid window identity")
        with self._physical_pixels():
            target = self._window(hwnd, pid)
            if target is None or target["identity"] != window.get("identity"):
                raise ValueError("Window unavailable")
            user = self._user
            if target["minimized"] and not user.ShowWindowAsync(hwnd, 9):  # SW_RESTORE
                raise OSError("Cannot restore window")
            if not target["active"] or target["minimized"]:
                user.SetForegroundWindow(hwnd)
            deadline = time.monotonic() + 0.5
            while True:
                if (
                    self._window_pid(hwnd) != pid
                    or self._window_identity(hwnd) != target["identity"]
                ):
                    raise OSError("Window changed during activation")
                if user.GetForegroundWindow() == hwnd and not user.IsIconic(hwnd):
                    current = self._window(hwnd, pid)
                    if (
                        current
                        and current["identity"] == target["identity"]
                        and current["active"]
                        and not current["minimized"]
                    ):
                        return
                if time.monotonic() >= deadline:
                    raise OSError("Windows did not grant foreground activation")
                time.sleep(0.02)

    def clipboard_sequence(self) -> int:
        """Version only. This does not open or inspect clipboard contents."""
        return self._user.GetClipboardSequenceNumber()

    def read_clipboard(self, sequence: int) -> str:
        """Read Unicode text once, only for the approved explicit copy version."""
        if type(sequence) is not int or not 0 < sequence <= 0xFFFFFFFF:
            raise ValueError("Invalid clipboard version")
        user, kernel = self._user, self._kernel
        if not user.OpenClipboard(None):
            raise OSError("Clipboard is busy")
        try:
            if self.clipboard_sequence() != sequence:
                raise ValueError("Clipboard changed")
            if not user.IsClipboardFormatAvailable(_CF_UNICODETEXT):
                raise ValueError("Clipboard has no Unicode text")
            handle = user.GetClipboardData(_CF_UNICODETEXT)
            if not handle or self.clipboard_sequence() != sequence:
                raise ValueError("Clipboard text unavailable")
            size = min(kernel.GlobalSize(handle), 2 * (_MAX_CLIPBOARD_UNITS + 1))
            if size < 2:
                raise ValueError("Invalid clipboard text size")
            address = kernel.GlobalLock(handle)
            if not address:
                raise OSError("Cannot lock clipboard data")
            try:
                raw = ct.string_at(address, size)
            finally:
                kernel.GlobalUnlock(handle)
            # CF_UNICODETEXT is a bounded UTF-16LE buffer, often with padding.
            # Only consider a terminator aligned to a full UTF-16 code unit.
            end = next(
                (i for i in range(0, len(raw) - 1, 2) if raw[i : i + 2] == b"\x00\x00"),
                None,
            )
            if not end or self.clipboard_sequence() != sequence:
                raise ValueError("Clipboard text missing, changed or too long")
            try:
                return raw[:end].decode("utf-16le")
            except UnicodeDecodeError:
                raise ValueError("Malformed clipboard text") from None
        finally:
            user.CloseClipboard()
