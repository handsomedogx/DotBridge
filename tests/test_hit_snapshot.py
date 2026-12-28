"""Window-stack simulation only; no calls to an actual input desktop."""

import ctypes as ct
from ctypes import wintypes as wt
from dataclasses import FrozenInstanceError
from unittest.mock import Mock

import pytest

from app.adapters.windows import WindowsAdapter, _GUIThreadInfo


class Stack:
    """Synthetic z-ordered top-level windows and independently hosted children."""

    def __init__(self):
        self.children = {0: [20, 10], 20: [25], 25: [26], 10: [12, 11]}
        self.rects = {
            10: (-200, -40, 300, 240),
            11: (-190, -20, 210, 190),
            12: (240, 100, 280, 138),
            20: (20, 20, 180, 190),
            25: (30, 30, 160, 170),
            26: (80, 50, 148, 98),
        }
        self.owners = {20: 10}
        self.disabled = set()
        self.hidden = set()
        self.cloaked = set()
        self.iconic = set()
        self.transparent = set()
        self.reused = {}
        self.force_hit = None
        self.capture = None
        self.flags = 0
        self.GetForegroundWindow = Mock(return_value=10)
        self.GetWindowTextW = Mock(side_effect=AssertionError("No caption reads"))

    def root(self, hwnd):
        p = self.parent(hwnd)
        return self.root(p) if p else hwnd

    def parent(self, hwnd):
        return next((k for k, v in self.children.items() if hwnd in v), 0)

    def SetThreadDpiAwarenessContext(self, value):
        return -4

    def GetGUIThreadInfo(self, thread, ptr):
        info = ct.cast(ptr, ct.POINTER(_GUIThreadInfo)).contents
        info.flags = self.flags
        info.hwndCapture = self.capture
        return True

    def GetTopWindow(self, hwnd):
        return next(iter(self.children.get(hwnd, ())), None)

    def GetWindow(self, hwnd, cmd):
        if cmd == 4:
            return self.owners.get(hwnd)
        assert cmd == 2
        siblings = self.children[self.parent(hwnd)]
        return next(iter(siblings[siblings.index(hwnd) + 1 :]), None)

    def GetWindowThreadProcessId(self, hwnd, ptr):
        pid, tid, _ = self.reused.get(hwnd, (hwnd + 200, hwnd + 100, hwnd))
        if ptr is not None:
            ct.cast(ptr, wt.LPDWORD).contents.value = pid
        return tid

    def GetClassLongW(self, hwnd, index):
        assert index == -32
        return self.reused.get(hwnd, (0, 0, hwnd))[2]

    def GetWindowRect(self, hwnd, ptr):
        rc = ct.cast(ptr, wt.LPRECT).contents
        rc.left, rc.top, rc.right, rc.bottom = self.rects[hwnd]
        return True

    def IsWindowVisible(self, hwnd):
        return hwnd not in self.hidden

    def IsWindowEnabled(self, hwnd):
        return hwnd not in self.disabled

    def IsIconic(self, hwnd):
        return hwnd in self.iconic

    def DwmGetWindowAttribute(self, hwnd, attribute, ptr, size):
        assert attribute == 14
        ct.cast(ptr, wt.LPDWORD).contents.value = int(hwnd in self.cloaked)
        return 0

    def GetAncestor(self, hwnd, flag):
        assert flag in (1, 2)
        return self.root(hwnd) if flag == 2 else self.parent(hwnd)

    def MonitorFromPoint(self, point, flag):
        return 1

    def WindowFromPhysicalPoint(self, point):
        if self.force_hit is not None:
            return self.force_hit

        def find(parent):
            for window in self.children.get(parent, ()):
                left, top, right, bottom = self.rects[window]
                if (
                    window
                    in self.hidden | self.cloaked | self.iconic | self.transparent
                ):
                    continue
                if left <= point.x < right and top <= point.y < bottom:
                    return find(window) or window
            return None

        return find(0)


@pytest.fixture
def machine():
    adapter = WindowsAdapter.__new__(WindowsAdapter)
    user = Stack()
    adapter._user = user
    adapter._dwm_attribute = user.DwmGetWindowAttribute
    yield adapter, user
    user.GetWindowTextW.assert_not_called()
    user.GetForegroundWindow.assert_not_called()


@pytest.mark.parametrize(
    ("x", "y", "hwnd"),
    [
        (25, 25, 20),
        (31, 31, 25),
        (96, 83, 26),
        (-155, -12, 11),
        (250, 110, 12),
        (219, 217, 10),
    ],
)
def test_visible_popup_or_child_is_independent_of_keyboard_focus(machine, x, y, hwnd):
    adapter, _ = machine
    observed = adapter.hit_snapshot()
    assert observed.at(x, y) == hwnd
    assert adapter.verify_hit(observed, x, y)
    assert adapter.hit_snapshot() is observed
    with pytest.raises(FrozenInstanceError):
        observed.windows[0].pid = 100


def test_start_like_host_needs_no_shared_owner_or_pid(machine):
    adapter, user = machine
    user.owners.clear()
    observed = adapter.hit_snapshot()
    assert observed.at(120, 68) == 26
    assert adapter.verify_hit(observed, 120, 68)


def test_closed_menu_never_justifies_clicking_the_underlying_window(machine):
    adapter, user = machine
    observed = adapter.hit_snapshot()
    user.hidden.add(20)
    assert adapter.hit_snapshot().at(96, 83) == 11
    with pytest.raises(ValueError, match="target_occluded"):
        adapter.verify_hit(observed, 96, 83)


def test_real_menu_capture_requires_matching_visible_child(machine):
    adapter, user = machine
    observed = adapter.hit_snapshot()
    user.flags = 0x14
    user.capture = 10
    assert adapter.verify_hit(observed, 96, 83)
    user.hidden.add(20)
    with pytest.raises(ValueError, match="target_occluded"):
        adapter.verify_hit(observed, 96, 83)


@pytest.mark.parametrize(("capture", "flags"), [(12, 0), (None, 2), (10, 2)])
def test_existing_capture_or_window_move_cannot_intercept_dispatch(
    machine, capture, flags
):
    adapter, user = machine
    observed = adapter.hit_snapshot()
    user.flags = flags
    user.capture = capture
    with pytest.raises(ValueError, match="target_occluded"):
        adapter.verify_hit(observed, 96, 83)


@pytest.mark.parametrize("parent", [0, 20, 25])
def test_new_overlay_is_rejected_old_unchanged_target_elsewhere_allowed(
    machine, parent
):
    adapter, user = machine
    observed = adapter.hit_snapshot()
    user.rects[31] = (40, 46, 116, 125)
    user.children[parent].insert(0, 31)
    user.owners[31] = 20
    with pytest.raises(ValueError, match="target_occluded"):
        adapter.verify_hit(observed, 96, 83)
    assert adapter.verify_hit(observed, 135, 87)
    assert adapter.verify_hit(adapter.hit_snapshot(), 96, 83)


@pytest.mark.parametrize("handle", [20, 25, 26])
@pytest.mark.parametrize("change", ["class", "thread", "pid", "disabled", "moved"])
def test_changed_or_recycled_targets_and_ancestors_are_rejected(
    machine, handle, change
):
    adapter, user = machine
    observed = adapter.hit_snapshot()
    if change == "disabled":
        user.disabled.add(handle)
    elif change == "moved":
        l, t, r, b = user.rects[handle]
        user.rects[handle] = (l + 3, t, r + 3, b)
    else:
        identity = [handle + 200, handle + 100, handle]
        identity[["pid", "thread", "class"].index(change)] += 100
        user.reused[handle] = tuple(identity)
    with pytest.raises(ValueError, match="window_changed|target_occluded"):
        adapter.verify_hit(observed, 96, 83)


def test_reparented_window_and_reowned_popup_are_rejected(machine):
    adapter, user = machine
    observed = adapter.hit_snapshot()
    user.owners[20] = 9
    with pytest.raises(ValueError, match="window_changed"):
        adapter.verify_hit(observed, 96, 83)
    user.owners[20] = 10
    user.children[25].clear()
    user.children[20].insert(0, 26)
    with pytest.raises(ValueError, match="window_changed"):
        adapter.verify_hit(observed, 96, 83)


def test_hit_uses_real_point_mapping_and_rechecks_before_returning(machine):
    adapter, user = machine
    user.transparent.add(20)
    observed = adapter.hit_snapshot()
    assert observed.at(96, 83) == 11
    assert adapter.verify_hit(observed, 96, 83)
    user.WindowFromPhysicalPoint = Mock(side_effect=[11, 26])
    with pytest.raises(ValueError, match="target_occluded"):
        adapter.verify_hit(observed, 96, 83)


def test_no_windows_missing_snapshot_or_cycle_fails_closed(machine):
    adapter, user = machine
    with pytest.raises(ValueError, match="window_changed"):
        adapter.verify_hit(None, 80, 80)
    user.hidden.add(20)
    user.cloaked.add(10)
    with pytest.raises(OSError, match="no_visible_window"):
        adapter.hit_snapshot()
    user.hidden.clear()
    user.children[25].append(20)
    with pytest.raises(OSError, match="unstable_window_stack"):
        adapter.hit_snapshot()


def test_physically_hit_popup_omitted_by_z_order_walk(machine):
    adapter, user = machine
    # Simulate the shell omitting a visible, independently hosted popup
    # from ordinary enumeration while WindowFromPhysicalPoint still hits it.
    user.GetSystemMetrics = lambda i: {76: 0, 77: 0, 78: 260, 79: 200}[i]
    user.rects[50] = (20, 15, 240, 180)
    user.rects[51] = (40, 35, 196, 160)
    user.children[50] = [51]
    original = user.WindowFromPhysicalPoint
    user.WindowFromPhysicalPoint = lambda p: (
        51 if 40 <= p.x < 196 and 35 <= p.y < 160 else original(p)
    )
    observed = adapter.hit_snapshot()
    assert observed.at(109, 101) == 51
    assert adapter.verify_hit(observed, 109, 101)
    user.WindowFromPhysicalPoint = original
    with pytest.raises(ValueError, match="target_occluded"):
        adapter.verify_hit(observed, 109, 101)


def test_inconsistent_physical_hits_deny_only_the_ambiguous_region(machine):
    adapter, user = machine
    user.GetSystemMetrics = lambda i: {76: 0, 77: 0, 78: 260, 79: 200}[i]
    original = user.WindowFromPhysicalPoint
    user.WindowFromPhysicalPoint = lambda p: (
        11 if (p.x, p.y) == (104, 104) else original(p)
    )
    observed = adapter.hit_snapshot()
    assert observed.at(106, 104) is None
    assert adapter.verify_hit(observed, 96, 83)


@pytest.mark.parametrize("action", ["click", "scroll", "drag"])
def test_popup_appearing_on_hover_prevents_button_or_wheel(machine, action):
    adapter, user = machine
    before = adapter.hit_snapshot()
    adapter._position = Mock(side_effect=lambda x, y: setattr(user, "force_hit", 11))
    adapter._send = Mock()
    with (
        adapter.guard_pointer(lambda: adapter.verify_hit(before, 96, 83)),
        pytest.raises(ValueError, match="target_occluded"),
    ):
        if action == "click":
            adapter.click(96, 83, "left", 1)
        elif action == "drag":
            adapter.drag(96, 83, 100, 80, 100, "left")
        else:
            adapter.scroll(96, 83, 1)
    adapter._send.assert_not_called()
