"""Target guards with stub Win32 and UI Automation providers only."""

from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from test_automation import FOCUS, REGION, fake_item

from app.adapters import automation
from app.adapters.windows import WindowFocus, WindowsAdapter


@pytest.fixture
def adapter(monkeypatch):
    desktop = WindowsAdapter.__new__(WindowsAdapter)
    desktop.focus = Mock(return_value=FOCUS)
    desktop._user = api = Mock()
    api.IsIconic.return_value = False
    api.WindowFromPhysicalPoint.return_value = FOCUS.child
    api.GetAncestor.return_value = FOCUS.hwnd
    api.GetWindow.return_value = None
    desktop._window_identity = Mock(return_value=(123, "TestWindow"))
    monkeypatch.setattr(automation, "_apartment", nullcontext)
    yield desktop
    api.SendInput.assert_not_called()
    api.SetPhysicalCursorPos.assert_not_called()
    api.SetForegroundWindow.assert_not_called()


def test_physical_hit_requires_foreground_root_or_its_child(adapter):
    assert adapter.target_visible(FOCUS, 10, 19)
    point = adapter._user.WindowFromPhysicalPoint.call_args.args[0]
    assert (point.x, point.y) == (10, 19)
    adapter._user.GetAncestor.return_value = 99
    assert not adapter.target_visible(FOCUS, 10, 19)
    adapter._user.GetWindow.return_value = FOCUS.hwnd
    adapter._window_pid = Mock(return_value=FOCUS.pid)
    # A popup outside the window is usable but cannot justify a hit through it.
    assert not adapter.target_visible(FOCUS, 10, 19)
    assert adapter.target_visible(FOCUS, -101, 19)
    adapter._window_pid.return_value = 999
    assert not adapter.target_visible(FOCUS, -101, 19)


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("IsIconic", True),
        ("IsWindowEnabled", False),
        ("IsWindowVisible", False),
        ("WindowFromPhysicalPoint", None),
        ("GetAncestor", None),
    ],
)
def test_missing_or_inactive_physical_target(adapter, name, value):
    getattr(adapter._user, name).return_value = value
    assert not adapter.target_visible(FOCUS, 12, 20)


def test_foreground_changed_during_point_lookup(adapter):
    adapter.focus.side_effect = [FOCUS, FOCUS._replace(pid=999)]
    assert not adapter.target_visible(FOCUS, 11, 20)


def test_native_edit_identity_uses_window_handle_and_thread(adapter, monkeypatch):
    create = Mock()
    monkeypatch.setattr(automation.comtypes.client, "CreateObject", create)
    adapter._window_identity.return_value = (123, "Edit")
    identity = adapter.keyboard_focus(FOCUS)
    assert identity and identity == adapter.keyboard_focus(FOCUS)
    adapter._window_identity.return_value = (456, "Edit")
    assert identity != adapter.keyboard_focus(FOCUS)
    adapter._user.IsWindowEnabled.return_value = False
    assert adapter.keyboard_focus(FOCUS) is None
    create.assert_not_called()


def test_virtual_focus_samples_only_identity_and_detects_changes(adapter, monkeypatch):
    uia = Mock()
    monkeypatch.setattr(
        automation.comtypes.client, "CreateObject", Mock(return_value=uia)
    )
    element = fake_item(CachedProcessId=41, CachedHasKeyboardFocus=True)
    uia.GetFocusedElementBuildCache.return_value = element
    identity = adapter.keyboard_focus(FOCUS)
    assert identity
    cache = uia.CreateCacheRequest.return_value
    assert cache.TreeScope == automation.UI.TreeScope_Element
    props = {call.args[0] for call in cache.AddProperty.call_args_list}
    assert not props.intersection(
        {
            automation.UI.UIA_NamePropertyId,
            automation.UI.UIA_ValueValuePropertyId,
            automation.UI.UIA_LegacyIAccessibleValuePropertyId,
        }
    )
    uia.ElementFromHandleBuildCache.assert_not_called()
    # Both document inputs can share the same browser HWND.
    element.GetCachedPropertyValue = lambda key: (1, 23)
    assert identity != adapter.keyboard_focus(FOCUS)
    element.CachedHasKeyboardFocus = False
    assert adapter.keyboard_focus(FOCUS) is None
    uia.GetFocusedElementBuildCache.side_effect = OSError("timeout")
    assert adapter.keyboard_focus(FOCUS) is None


def test_foreground_changed_during_virtual_focus_lookup(adapter, monkeypatch):
    other = WindowFocus(13, 41, 14, (0, 0, 100, 100))
    monkeypatch.setattr(automation, "_focused_id", Mock(return_value=(1, 2, (3, 4))))
    adapter.focus.side_effect = [FOCUS, FOCUS, other]
    assert adapter.keyboard_focus(FOCUS) is None


@pytest.fixture
def target(adapter, monkeypatch):
    client, pattern = Mock(), Mock()
    item = fake_item(GetRuntimeId=lambda: (1, 22), SetFocus=Mock())
    item.CurrentBoundingRectangle = item.CachedBoundingRectangle
    row = automation._node(item, FOCUS, None, REGION)
    monkeypatch.setattr(automation, "_walk", lambda *_: (item, row.copy()))
    monkeypatch.setattr(automation, "_pattern", Mock(return_value=pattern))
    monkeypatch.setattr(
        automation.comtypes.client, "CreateObject", Mock(return_value=client)
    )
    child = object()
    client.ElementFromPoint.return_value = child
    client.ControlViewWalker.GetParentElement.return_value = item
    client.CompareElements.side_effect = lambda a, b: a is b
    return item, row, client, pattern


@pytest.mark.parametrize(
    "action",
    ["invoke", "set_value", "toggle", "expand", "collapse", "select", "focus", "click"],
)
def test_all_element_actions_reject_an_overlay(adapter, target, action):
    item, row, client, pattern = target
    row["actions"] = [action]
    client.ControlViewWalker.GetParentElement.return_value = None
    with pytest.raises(ValueError, match="element_occluded"):
        adapter.element(FOCUS, row, action, None)
    item.SetFocus.assert_not_called()
    assert not pattern.mock_calls


@pytest.mark.parametrize(
    "change",
    ["offscreen", "enabled", "password", "moved", "identity", "window", "expired"],
)
def test_provider_mutated_while_fetching_pattern(adapter, target, change):
    item, row, _, pattern = target

    def change_target(*_args):
        if change == "moved":
            # The clipped rectangle would look identical to the caller.
            item.CurrentBoundingRectangle = SimpleNamespace(
                left=8, top=10, right=160, bottom=45
            )
        elif change == "identity":
            item.GetRuntimeId = lambda: (1, 99)
        elif change == "window":
            adapter._user.GetAncestor.return_value = 77
        elif change == "offscreen":
            item.CurrentIsOffscreen = True
        elif change == "enabled":
            item.CurrentIsEnabled = False
        elif change == "password":
            item.CurrentIsPassword = True
        return pattern

    automation._pattern.side_effect = change_target
    with pytest.raises(ValueError, match="element_(changed|occluded)"):
        adapter.element(FOCUS, row, "set_value", "abc", lambda: change != "expired")
    pattern.SetValue.assert_not_called()


def test_visible_descendant_and_final_guard_permit_one_action(adapter, target):
    _, row, client, pattern = target
    sequence = []

    def final_check():
        sequence.append("validated")

    pattern.SetValue.side_effect = lambda value: sequence.append(value)
    adapter.element(FOCUS, row, "set_value", "hello", final_check)
    assert sequence == ["validated", "hello"]
    client.ControlViewWalker.GetParentElement.assert_called_once()
    pattern.SetValue.assert_called_once_with("hello")


def test_focused_child_can_change_before_but_not_during_relocation(adapter, target):
    _, row, _, pattern = target
    other = FOCUS._replace(child=47)
    adapter.focus.return_value = other
    adapter.element(FOCUS, row, "set_value", "hello")
    pattern.SetValue.assert_called_once_with("hello")
    adapter.focus.side_effect = [other, FOCUS]
    with pytest.raises(ValueError, match="element_changed"):
        adapter.element(FOCUS, row, "set_value", "blocked")
    pattern.SetValue.assert_called_once_with("hello")


def test_observed_popup_still_needs_both_uia_and_physical_hit(adapter, target):
    _, row, client, pattern = target
    adapter._user.GetAncestor.return_value = 99
    final = Mock(return_value=True)
    final.verifies_hit = True
    adapter.element(FOCUS, row, "set_value", "hello", final)
    final.assert_called_once()
    pattern.SetValue.assert_called_once_with("hello")
    final.return_value = False
    with pytest.raises(ValueError, match="element_changed"):
        adapter.element(FOCUS, row, "set_value", "blocked", final)
    client.ControlViewWalker.GetParentElement.return_value = None
    with pytest.raises(ValueError, match="element_occluded"):
        adapter.element(FOCUS, row, "set_value", "blocked", final)
    pattern.SetValue.assert_called_once_with("hello")
