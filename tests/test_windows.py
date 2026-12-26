"""Windows boundary tests. Never inject input, capture a desktop or start a program."""

import ctypes as ct
from ctypes import wintypes as wt
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from app.adapters.windows import WindowsAdapter


@pytest.fixture
def adapter():
    obj = WindowsAdapter.__new__(WindowsAdapter)
    obj._user = Mock()
    obj._user.SendInput.side_effect = lambda n, events, size: n
    return obj


def test_physical_position_and_wheel(adapter):
    def read_cursor(pointer):
        pos = ct.cast(pointer, wt.LPPOINT).contents
        pos.x, pos.y = -1544, 720
        return True

    api = adapter._user
    api.GetPhysicalCursorPos.side_effect = read_cursor
    adapter.click(-1544, 720, "left", 2)
    api.SetPhysicalCursorPos.assert_called_once_with(-1544, 720)
    count, events, _ = api.SendInput.call_args.args
    assert count == 4
    assert [event.mouse.flags for event in events] == [2, 4, 2, 4]

    adapter.scroll(-1544, 720, -3)
    count, events, _ = api.SendInput.call_args.args
    assert count == 1
    assert events[0].mouse.flags == 0x0800
    assert ct.c_int32(events[0].mouse.data).value == -360


def test_refuse_wrapped_offscreen_and_clipped_positions(adapter):
    api = adapter._user
    with pytest.raises(ValueError):
        adapter.click(2**32 + 3, 100, "right", 1)
    api.MonitorFromPoint.return_value = None
    with pytest.raises(ValueError):
        adapter.click(-100, 100, "right", 1)
    api.SetPhysicalCursorPos.assert_not_called()
    api.MonitorFromPoint.return_value = 1
    with pytest.raises(OSError):
        adapter.click(5, 100, "right", 1)  # Read-back remains (0, 0).
    api.SendInput.assert_not_called()


def test_partial_chord_releases_only_still_held_keys(adapter):
    send = adapter._user.SendInput
    send.side_effect = [4, 2]
    with pytest.raises(OSError):
        adapter.key(["ctrl", "shift", "left"])
    first, cleanup = send.call_args_list
    assert [e.keyboard.vk for e in first.args[1]] == [17, 16, 37, 37, 16, 17]
    assert [e.keyboard.flags for e in first.args[1]] == [0, 0, 1, 3, 2, 2]
    assert [e.keyboard.vk for e in cleanup.args[1]] == [16, 17]


def test_unicode_units_and_partial_release(adapter):
    send = adapter._user.SendInput
    send.side_effect = [3, 1]
    with pytest.raises(OSError):
        adapter.type_text("小豆🌱")
    first, cleanup = send.call_args_list
    assert [e.keyboard.flags for e in first.args[1]] == [4, 6] * 4
    assert [e.keyboard.scan for e in first.args[1][::2]] == [
        ord("小"),
        ord("豆"),
        0xD83C,
        0xDF31,
    ]
    assert [e.keyboard.scan for e in cleanup.args[1]] == [ord("豆")]
    assert cleanup.args[1][0].keyboard.flags == 6


def test_only_allowlisted_system_binaries(adapter):
    adapter._system = Path("system-directory")
    with patch("app.adapters.windows.subprocess.Popen") as start:
        for value in ("calc.exe", "calculator --arg", "../notepad", "cmd"):
            with pytest.raises(ValueError):
                adapter.launch(value)
        start.assert_not_called()
        adapter.launch("calculator")
        start.assert_called_once_with(
            [str(adapter._system / "calc.exe")], cwd=adapter._system, shell=False
        )
