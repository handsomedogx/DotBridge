"""Synthetic pixels and mocked Win32 state only."""

import ctypes as ct
from ctypes import wintypes as wt
from unittest.mock import Mock

import pytest
from mss.exception import ScreenShotError
from PIL import Image, ImageDraw

from app.adapters.windows import WindowFocus, WindowsAdapter, _GUIThreadInfo
from app.core.guard import changed, check, signature

FOCUS = WindowFocus(55, 121, 67, (-316, 0, 0, 524))
REGION = {"x": -316, "y": 0, "width": 316, "height": 524}


def test_signature_tolerates_digit_updates_but_detects_changes():
    image = Image.new("RGB", (316, 524), "#1b2031")
    base = signature(image)
    assert not changed(base, base)
    ImageDraw.Draw(image).text((200, 90), "3,611", fill="white", font_size=40)
    assert not changed(base, signature(image))
    assert changed(base, signature(Image.new("RGB", image.size, "#1b4031")))
    assert changed(base, b"malformed")


def test_dialog_below_global_threshold_still_pauses():
    image = Image.new("RGB", (1920, 1080), "white")
    base = signature(image)
    ImageDraw.Draw(image).rectangle((800, 400, 1040, 600), fill="#222")
    assert changed(base, signature(image))


@pytest.mark.parametrize(
    "focus", [None, FOCUS._replace(child=81), FOCUS._replace(pid=122)]
)
def test_focus_failure_does_not_capture(focus):
    desktop = Mock()
    desktop.focus.return_value = focus
    assert check(desktop, REGION, FOCUS, b"") == "focus_changed"
    desktop.capture.assert_not_called()


def test_region_and_target_must_intersect():
    desktop = Mock()
    desktop.focus.return_value = FOCUS
    assert check(desktop, {**REGION, "x": 0}, FOCUS, b"") == "screen_changed"
    desktop.capture.assert_not_called()


def test_batch_checks_again_after_capture_and_pauses_on_failure():
    image = Image.new("RGB", (316, 524))
    desktop = Mock()
    desktop.focus.side_effect = [FOCUS, FOCUS, FOCUS, None, FOCUS, FOCUS, FOCUS]
    desktop.capture.side_effect = [
        image.copy(),
        image.copy(),
        Image.new("RGB", image.size, "white"),
        Image.new("RGB", (318, 524)),
        ScreenShotError("unavailable"),
    ]
    base = signature(image)
    assert check(desktop, REGION, FOCUS, base) is None
    assert check(desktop, REGION, FOCUS, base) == "focus_changed"
    for _ in range(3):
        assert check(desktop, REGION, FOCUS, base) == "screen_changed"


def test_read_target_in_physical_pixels_and_reject_transitions():
    adapter = WindowsAdapter.__new__(WindowsAdapter)
    user = adapter._user = Mock()
    user.GetForegroundWindow.return_value = FOCUS.hwnd
    state = {"flags": 1}

    def process(hwnd, pointer):
        ct.cast(pointer, wt.LPDWORD).contents.value = FOCUS.pid
        return 22

    def gui(thread, pointer):
        info = ct.cast(pointer, ct.POINTER(_GUIThreadInfo)).contents
        assert thread == 0 and info.cbSize == ct.sizeof(_GUIThreadInfo)
        info.hwndActive, info.hwndFocus = FOCUS.hwnd, FOCUS.child
        info.flags = state["flags"]
        return True

    def bounds(hwnd, pointer):
        rect = ct.cast(pointer, wt.LPRECT).contents
        rect.left, rect.top, rect.right, rect.bottom = FOCUS.rect
        return True

    user.GetWindowThreadProcessId.side_effect = process
    user.GetGUIThreadInfo.side_effect = gui
    user.GetWindowRect.side_effect = bounds
    assert adapter.focus() == FOCUS
    state["flags"] = 4
    assert adapter.focus() is None
    state["flags"] = 0
    user.GetForegroundWindow.side_effect = [55, 77, OSError("unavailable")]
    assert adapter.focus() is None
    assert adapter.focus() is None
    user.SendInput.assert_not_called()
