"""All window, focus and process interactions are mocked."""

import ctypes as ct
from ctypes import wintypes as wt
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from app.adapters.windows import WindowFocus, WindowsAdapter


def focused(hwnd, pid):
    return WindowFocus(hwnd, pid, hwnd, (0, 0, 500, 500))


@pytest.fixture
def windows():
    adapter = WindowsAdapter.__new__(WindowsAdapter)
    adapter._system = Path("system")
    adapter._user = user = Mock()
    adapter._dwm_attribute = Mock(return_value=0)
    user.GetForegroundWindow.return_value = 10
    user.IsIconic.return_value = user.IsHungAppWindow.return_value = False
    user.GetWindow.return_value = None
    state = {10: 100, 20: 200}

    def enumerate_windows(callback, arg):
        for hwnd in state:
            callback(hwnd, arg)
        return True

    user.EnumWindows.side_effect = enumerate_windows
    adapter._window_pid = state.get
    adapter._process_app = {
        100: "notepad",
        200: "calculator",
        300: "host",
        310: "calculator",
        320: "notepad",
        400: "notepad",
    }.get
    adapter.focus = Mock(return_value=focused(10, 100))
    with patch("app.adapters.windows.subprocess.Popen") as popen:
        popen.return_value.pid = 400
        yield adapter, state
    user.SendInput.assert_not_called()


def test_uwp_requires_new_frame_matching_package_and_real_keyboard_focus(windows):
    adapter, state = windows
    user = adapter._user
    ticket = adapter.launch("calculator")
    adapter.focus.return_value = focused(20, 200)
    assert not adapter.launch_ready(ticket, activate=True)  # Existing calculator.
    state[30] = 300
    adapter.focus.return_value = focused(30, 300)
    assert not adapter.launch_ready(ticket)  # Host alone.
    adapter._window_pid = {**state, 31: 310, 32: 320}.get
    user.EnumChildWindows.side_effect = lambda hwnd, cb, arg: cb(32, arg)
    assert not adapter.launch_ready(ticket)  # Wrong package.
    user.EnumChildWindows.side_effect = lambda hwnd, cb, arg: cb(31, arg)
    adapter.focus.return_value = None
    assert not adapter.launch_ready(ticket, activate=True)
    assert not adapter.launch_ready(ticket, activate=True)
    user.SetForegroundWindow.assert_called_once_with(30)
    adapter.focus.return_value = focused(30, 300)
    assert adapter.launch_ready(ticket)
    adapter.focus.return_value = focused(20, 200)
    assert not adapter.launch_ready(ticket, activate=True)
    user.SetForegroundWindow.assert_called_once()


def test_native_process_identity_and_visibility(windows):
    adapter, state = windows
    user = adapter._user
    ticket = adapter.launch("notepad")
    state.update({40: 400, 41: 320})
    adapter.focus.return_value = focused(41, 320)
    user.GetForegroundWindow.return_value = 41
    assert not adapter.launch_ready(ticket, activate=True)
    user.SetForegroundWindow.assert_not_called()  # Another app gained focus.
    adapter.focus.return_value = focused(40, 400)
    for api, denied in [
        (user.IsWindowVisible, False),
        (user.IsWindowEnabled, False),
        (user.IsIconic, True),
        (user.IsHungAppWindow, True),
        (user.GetWindow, 41),
        (adapter._dwm_attribute, 1),
    ]:
        saved = api.return_value
        api.return_value = denied
        assert not adapter.launch_ready(ticket)
        api.return_value = saved
    assert adapter.launch_ready(ticket)
    # Even the same HWND is rejected if a different process now owns it.
    state[40] = 320
    adapter.focus.return_value = focused(40, 320)
    assert not adapter.launch_ready(ticket)


def test_ambiguous_new_targets_do_not_activate(windows):
    adapter, state = windows
    ticket = adapter.launch("calculator")
    state.update({40: 310, 50: 200})
    adapter.focus.return_value = focused(40, 310)
    assert not adapter.launch_ready(ticket, activate=True)
    adapter._user.SetForegroundWindow.assert_not_called()


@pytest.mark.parametrize(
    "family,path,expected",
    [
        ("Microsoft.WindowsCalculator_8wekyb3d8bbwe", None, "calculator"),
        ("Microsoft.WindowsNotepad_8wekyb3d8bbwe", None, "notepad"),
        ("Microsoft.WindowsCalculator_other", None, None),
        (None, "system/notepad.exe", "notepad"),
        (None, "system/ApplicationFrameHost.exe", "host"),
        (None, "user/notepad.exe", None),
    ],
)
def test_process_identity_uses_package_or_full_system_path(family, path, expected):
    obj = WindowsAdapter.__new__(WindowsAdapter)
    obj._system = Path("system")
    obj._kernel = kernel = Mock()
    kernel.OpenProcess.return_value = 99

    def package_name(handle, size, buf):
        if family is None:
            return 15700
        buf.value = family
        return 0

    def path_name(handle, flags, buf, size):
        ct.cast(size, wt.LPDWORD).contents.value = len(path)
        buf.value = path
        return True

    kernel.GetPackageFamilyName.side_effect = package_name
    kernel.QueryFullProcessImageNameW.side_effect = path_name
    assert obj._process_app(51) == expected
    kernel.CloseHandle.assert_called_once_with(99)
