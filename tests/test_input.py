"""Synthetic Win32 window identities, input events, and clipboard buffers only."""

import ctypes as ct
from ctypes import wintypes as wt
from unittest.mock import Mock, call, patch

import pytest

from app.adapters.windows import WindowsAdapter


@pytest.fixture
def adapter():
    obj = WindowsAdapter.__new__(WindowsAdapter)
    obj._kernel = Mock()
    obj._user = user = Mock()
    user.SendInput.side_effect = lambda n, *_: n
    return obj


@pytest.fixture
def desktop(adapter):
    user = adapter._user
    user.GetShellWindow.return_value = 1
    user.GetForegroundWindow.return_value = 14
    user.IsWindowVisible.side_effect = lambda hwnd: hwnd != 2
    user.IsWindowEnabled.side_effect = lambda hwnd: hwnd != 3
    user.GetWindowLongW.side_effect = lambda hwnd, _: {
        4: 0x80,
        5: 0x8000000,
        12: 0x40000,
    }.get(hwnd, 0)
    user.GetWindow.side_effect = lambda hwnd, _: 2 if hwnd in (6, 12) else None
    user.GetAncestor.side_effect = lambda hwnd, _: 20 if hwnd == 7 else hwnd
    user.IsHungAppWindow.side_effect = lambda hwnd: hwnd == 8
    user.IsIconic.side_effect = lambda hwnd: hwnd == 13
    user.GetWindowThreadProcessId.side_effect = lambda hwnd, _: hwnd + 500
    adapter._window_pid = Mock(side_effect=lambda hwnd: hwnd + 50)

    def enumerate_windows(callback, arg):
        for hwnd in range(1, 15):
            callback(hwnd, arg)
        return True

    def dwm_attribute(hwnd, attr, ptr, size):
        assert attr == 14
        ct.cast(ptr, wt.LPDWORD).contents.value = 1 if hwnd == 9 else 0
        return 0

    def caption(hwnd, buf, capacity):
        buf.value = " " if hwnd == 10 else f"示例 {hwnd}"
        return len(buf.value)

    def class_name(hwnd, buf, capacity):
        buf.value = "TestWindow"
        return len(buf.value)

    def bounds(hwnd, ptr):
        rect = ct.cast(ptr, wt.LPRECT).contents
        rect.left, rect.top, rect.right, rect.bottom = -300, 10, 500, 700
        return hwnd != 11

    user.EnumWindows.side_effect = enumerate_windows
    adapter._dwm_attribute = Mock(side_effect=dwm_attribute)
    user.GetWindowTextW.side_effect = caption
    user.GetClassNameW.side_effect = class_name
    user.GetWindowRect.side_effect = bounds
    yield adapter
    user.SendInput.assert_not_called()
    user.OpenClipboard.assert_not_called()


def test_list_only_switchable_windows_in_z_order(desktop):
    windows = desktop.windows()
    assert [w["hwnd"] for w in windows] == [12, 13, 14]
    assert windows[1]["minimized"]
    assert windows[2] == {
        "hwnd": 14,
        "pid": 64,
        "identity": (514, "TestWindow"),
        "title": "示例 14",
        "active": True,
        "minimized": False,
        "rect": {"x": -300, "y": 10, "width": 800, "height": 690},
    }
    assert [c.args[0] for c in desktop._user.GetWindowTextW.call_args_list] == [
        10,
        12,
        13,
        14,
    ]
    desktop._user.SetForegroundWindow.assert_not_called()


def test_restore_and_switch_only_the_selected_window(desktop):
    user = desktop._user
    user.IsIconic.side_effect = [True, False, False]

    def activate(hwnd):
        user.GetForegroundWindow.return_value = hwnd
        return True

    user.SetForegroundWindow.side_effect = activate
    desktop.switch_window({"hwnd": 13, "pid": 63, "identity": (513, "TestWindow")})
    user.ShowWindowAsync.assert_called_once_with(13, 9)
    user.SetForegroundWindow.assert_called_once_with(13)
    user.EnumWindows.assert_not_called()
    assert all(c.args[0] == 13 for c in user.GetWindowTextW.call_args_list)


@pytest.mark.parametrize(
    "hwnd,pid", [(True, 51), (13, 999), (2, 52), (9, 59), (2**70, 1)]
)
def test_reject_invalid_hidden_or_recycled_window(desktop, hwnd, pid):
    with pytest.raises(ValueError):
        desktop.switch_window({"hwnd": hwnd, "pid": pid})
    desktop._user.ShowWindowAsync.assert_not_called()
    desktop._user.SetForegroundWindow.assert_not_called()


def test_switch_rechecks_identity_and_foreground(desktop):
    window = {"hwnd": 12, "pid": 62, "identity": (512, "TestWindow")}
    with (
        patch("app.adapters.windows.time.monotonic", side_effect=[0, 1]),
        pytest.raises(OSError, match="foreground"),
    ):
        desktop.switch_window(window)
    desktop._window_pid.side_effect = [62, 62, 123]
    with pytest.raises(OSError, match="changed"):
        desktop.switch_window(window)


@pytest.mark.parametrize("identity", [None, (514, "ChangedClass"), (33, "TestWindow")])
def test_switch_refuses_a_recycled_handle_in_the_same_process(desktop, identity):
    window = desktop.windows()[-1]
    desktop._window_identity = Mock(return_value=identity)
    with pytest.raises(ValueError, match="unavailable"):
        desktop.switch_window(window)
    desktop._user.ShowWindowAsync.assert_not_called()
    desktop._user.SetForegroundWindow.assert_not_called()


def test_switch_does_not_depend_on_caption_or_position(desktop):
    window = desktop.windows()[-1]
    window.update(
        title="previous title", rect={"x": 200, "y": 300, "width": 50, "height": 60}
    )
    desktop.switch_window(window)
    desktop._user.SetForegroundWindow.assert_not_called()


def test_move_and_wheel_axis(adapter):
    adapter._position = Mock()
    adapter.move(-12, 23)
    adapter._user.SendInput.assert_not_called()
    adapter.scroll(-13, 18, 2, "horizontal")
    assert adapter._position.call_args_list == [call(-12, 23), call(-13, 18)]
    event = adapter._user.SendInput.call_args.args[1][0].mouse
    assert (event.flags, event.data) == (0x1000, 240)
    with pytest.raises(ValueError):
        adapter.scroll(0, 0, 2, "diagonal")
    adapter._user.SendInput.assert_called_once()


def test_drag_preflight_rejects_display_gap_before_press(adapter):
    adapter._user.MonitorFromPoint.side_effect = lambda point, _: int(point.x != 0)
    with pytest.raises(ValueError):
        adapter.drag(-100, 10, 100, 10, 64, "left")
    adapter._user.SetPhysicalCursorPos.assert_not_called()
    adapter._user.SendInput.assert_not_called()


@pytest.mark.parametrize("outcome", ["ok", "cancel", "lost"])
def test_drag_releases_button_on_success_or_failure(adapter, outcome):
    adapter._position = Mock()
    stop = Mock(return_value=False)
    if outcome == "lost":
        adapter._position.side_effect = [None, OSError("lost")]
    if outcome == "cancel":
        stop.side_effect = [False, True]

    with patch("app.adapters.windows.time.sleep"):
        if outcome == "ok":
            adapter.drag(-100, 32, 100, 48, 64, "right", cancelled=stop)
            assert adapter._position.call_args_list == [
                call(-100, 32),
                call(-50, 36),
                call(0, 40),
                call(50, 44),
                call(100, 48),
            ]
        else:
            with pytest.raises(OSError if outcome == "lost" else InterruptedError):
                adapter.drag(-100, 32, 100, 48, 64, "right", cancelled=stop)
    assert [
        c.args[1][0].mouse.flags for c in adapter._user.SendInput.call_args_list
    ] == [8, 16]


def test_clipboard_text_bound_to_explicit_version(adapter):
    user, kernel = adapter._user, adapter._kernel
    user.GetClipboardSequenceNumber.return_value = 0xFFFFFFFE
    assert adapter.clipboard_sequence() == 0xFFFFFFFE
    user.OpenClipboard.assert_not_called()
    raw = "豆 🌱\x00ignored".encode("utf-16le")
    buf = ct.create_string_buffer(raw)
    kernel.GlobalSize.return_value = len(raw)
    kernel.GlobalLock.return_value = ct.addressof(buf)
    assert adapter.read_clipboard(0xFFFFFFFE) == "豆 🌱"
    user.GetClipboardData.assert_called_once_with(13)
    kernel.GlobalUnlock.assert_called_once_with(user.GetClipboardData.return_value)
    user.CloseClipboard.assert_called_once()


def test_clipboard_busy_or_changed_fails_closed(adapter):
    user, kernel = adapter._user, adapter._kernel
    with pytest.raises(ValueError):
        adapter.read_clipboard(0)
    user.OpenClipboard.assert_not_called()
    user.OpenClipboard.return_value = False
    with pytest.raises(OSError):
        adapter.read_clipboard(3)
    user.CloseClipboard.assert_not_called()
    user.OpenClipboard.return_value = True
    user.GetClipboardSequenceNumber.side_effect = [4, 3, 4]
    with pytest.raises(ValueError):
        adapter.read_clipboard(3)
    user.GetClipboardData.assert_not_called()
    with pytest.raises(ValueError):
        adapter.read_clipboard(3)
    kernel.GlobalLock.assert_not_called()
    assert user.CloseClipboard.call_count == 2


@pytest.mark.parametrize(
    "raw",
    [b"\x00\x00", b"\x41\x00", b"\x00\xd8\x00\x00", b"a\x00" * 65537 + b"\x00\x00"],
    ids=["empty", "unterminated", "malformed", "oversize"],
)
def test_clipboard_refuses_missing_terminator_or_bad_text(adapter, raw):
    user, kernel = adapter._user, adapter._kernel
    user.GetClipboardSequenceNumber.return_value = 44
    buf = ct.create_string_buffer(raw)
    kernel.GlobalSize.return_value = len(raw)
    kernel.GlobalLock.return_value = ct.addressof(buf)
    with pytest.raises(ValueError):
        adapter.read_clipboard(44)
    kernel.GlobalUnlock.assert_called_once()
    user.CloseClipboard.assert_called_once()
