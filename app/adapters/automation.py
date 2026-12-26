"""Windows UI Automation scoped to one verified foreground window.

COM objects never leave the calling apartment. Read the control view in one cache
request and use fresh provider objects when acting on a prior snapshot.
"""

import ctypes
import hashlib
import time
from contextlib import contextmanager

import comtypes
import comtypes.client

UI = comtypes.client.GetModule("UIAutomationCore.dll")
_TYPES = {
    v: k[4:-13]
    for k, v in vars(UI).items()
    if k.startswith("UIA_") and k.endswith("ControlTypeId")
}
_PROPS = (
    "RuntimeId",
    "ControlType",
    "BoundingRectangle",
    "Name",
    "IsOffscreen",
    "IsPassword",
    "IsEnabled",
    "HasKeyboardFocus",
    "IsKeyboardFocusable",
    "ValueValue",
    "ValueIsReadOnly",
    "LegacyIAccessibleValue",
    "AriaRole",
    "IsInvokePatternAvailable",
    "IsValuePatternAvailable",
    "IsTogglePatternAvailable",
    "IsSelectionItemPatternAvailable",
    "IsExpandCollapsePatternAvailable",
    "ToggleToggleState",
    "SelectionItemIsSelected",
    "ExpandCollapseExpandCollapseState",
)
_ERRORS = (OSError, comtypes.COMError, ctypes.ArgumentError, ValueError, TypeError)
_MAX_NODES = 600
_MAX_VISITED = 4000


@contextmanager
def _apartment():
    try:
        comtypes.CoInitializeEx(0)
    except OSError as exc:
        if exc.winerror != -2147417850:  # RPC_E_CHANGED_MODE, already initialized
            raise
        yield
    else:
        try:
            yield
        finally:
            comtypes.CoUninitialize()


def _property(item, key):
    return item.GetCachedPropertyValue(getattr(UI, "UIA_" + key + "PropertyId"))


def _string(value, limit=2048):
    if not isinstance(value, str):
        return ""
    return value.strip()[:limit].encode("utf8", "replace").decode("utf8")


def _intersect(r, region):
    x = max(r.left, region["x"])
    y = max(r.top, region["y"])
    w = min(r.right, region["x"] + region["width"]) - x
    h = min(r.bottom, region["y"] + region["height"]) - y
    if w > 0 and h > 0:
        return {"x": x, "y": y, "width": w, "height": h}
    return None


def _node(item, focus, parent, region):
    if item.CachedIsOffscreen:
        return None
    rect = item.CachedBoundingRectangle
    bounds = _intersect(rect, region)
    if not bounds:
        return None
    kind = _TYPES.get(item.CachedControlType, "Custom")
    secret = bool(item.CachedIsPassword)
    state = {
        "enabled": bool(item.CachedIsEnabled),
        "focused": bool(item.CachedHasKeyboardFocus),
        "password": secret,
    }
    name = "" if secret else _string(item.CachedName)
    role = _string(item.CachedAriaRole, 64)
    runtime = _property(item, "RuntimeId")
    if not isinstance(runtime, (tuple, list)):
        runtime = item.GetRuntimeId()
    token = (
        focus.hwnd,
        focus.pid,
        tuple(runtime),
        kind,
        rect.left,
        rect.top,
        rect.right,
        rect.bottom,
        name,
    )
    identity = (
        "e"
        + hashlib.blake2s(
            repr(token).encode("utf8", "replace"), digest_size=8
        ).hexdigest()
    )
    value = url = ""
    actions = []
    if not secret:
        if item.CachedIsKeyboardFocusable:
            actions.append("focus")
        if _property(item, "IsInvokePatternAvailable"):
            actions.append("invoke")
        if _property(item, "IsTogglePatternAvailable"):
            actions.append("toggle")
            state["checked"] = _property(item, "ToggleToggleState") == 1
        if _property(item, "IsSelectionItemPatternAvailable"):
            actions.append("select")
            state["selected"] = bool(_property(item, "SelectionItemIsSelected"))
        if _property(item, "IsExpandCollapsePatternAvailable"):
            expanded = _property(item, "ExpandCollapseExpandCollapseState")
            if expanded in (0, 1):
                state["expanded"] = expanded == 1
                actions.append("collapse" if expanded == 1 else "expand")
        if (
            _property(item, "IsValuePatternAvailable")
            and not _property(item, "ValueIsReadOnly")
            and kind in ("Edit", "ComboBox")
        ):
            actions.append("set_value")
        if kind in (
            "Hyperlink",
            "Image",
            "Document",
            "Edit",
            "ComboBox",
            "Text",
            "DataItem",
        ):
            value = _string(_property(item, "ValueValue")) or _string(
                _property(item, "LegacyIAccessibleValue")
            )
            if value.lower().startswith(("http://", "https://")):
                url, value = value, ""
        if kind in ("Text", "Hyperlink", "Image") and not value:
            value = name
        if kind not in ("Window", "Pane", "Document", "Group", "ToolBar", "TitleBar"):
            actions.append("click")
    return {
        "id": identity,
        "parent": parent,
        "type": kind,
        "role": role,
        "name": name,
        "text": value if value != name or kind == "Text" else "",
        "url": url,
        "bounds": bounds,
        "state": state,
        "actions": actions if state["enabled"] else [],
    }


def _walk(focus, region, target=None):
    uia = comtypes.client.CreateObject(UI.CUIAutomation8, interface=UI.IUIAutomation2)
    uia.ConnectionTimeout = 650
    uia.TransactionTimeout = 1500
    cache = uia.CreateCacheRequest()
    cache.TreeScope = UI.TreeScope_Subtree
    cache.TreeFilter = uia.ControlViewCondition
    for key in _PROPS:
        cache.AddProperty(getattr(UI, "UIA_" + key + "PropertyId"))
    root = uia.ElementFromHandleBuildCache(focus.hwnd, cache)
    nodes = []
    stack = [(root, None)]
    visited = 0
    deadline = time.monotonic() + 1.5
    truncated = False
    seen = set()
    while stack:
        if (
            len(nodes) >= _MAX_NODES
            or visited >= _MAX_VISITED
            or time.monotonic() > deadline
        ):
            truncated = True
            break
        item, parent = stack.pop()
        visited += 1
        try:
            row = _node(item, focus, parent, region)
            if row and row["id"] not in seen:
                if target and target["id"] == row["id"]:
                    return item, row
                nodes.append(row)
                seen.add(row["id"])
                parent = row["id"]
            if item.CachedIsPassword:
                continue
            children = item.GetCachedChildren()
            if children:
                count = min(children.Length, _MAX_VISITED - visited)
                truncated |= count < children.Length
                for n in reversed(range(count)):
                    stack.append((children.GetElement(n), parent))
        except _ERRORS:
            truncated = True
    if target:
        raise ValueError("element_changed")
    return {
        "status": ("partial" if truncated else "ok") if nodes else "unavailable",
        "window": _string(root.CachedName, 256),
        "nodes": nodes,
    }


def _pattern(item, name):
    obj = item.GetCurrentPattern(getattr(UI, "UIA_" + name + "PatternId"))
    if not obj:
        raise ValueError("unsupported_element_action")
    return obj.QueryInterface(getattr(UI, "IUIAutomation" + name + "Pattern"))


class Automation:
    def accessibility(self, focus, region):
        fallback = {"status": "unavailable", "window": "", "nodes": []}
        if not focus or self.focus() != focus:
            return fallback
        try:
            with _apartment(), self._physical_pixels():
                tree = _walk(focus, region)
                return tree if self.focus() == focus else fallback
        except _ERRORS:
            return fallback

    def element(self, focus, node, action, value):
        if not focus or self.focus() != focus:
            raise ValueError("focus_changed")
        with _apartment(), self._physical_pixels():
            try:
                self._act(focus, node, action, value)
            except (comtypes.COMError, ctypes.ArgumentError, TypeError):
                raise OSError("element_provider_failed") from None

    def _act(self, focus, node, action, value):
        item, current = _walk(focus, node["bounds"], node)
        if (
            current["bounds"] != node["bounds"]
            or current["url"] != node["url"]
            or current["text"] != node["text"]
            or action not in current["actions"]
            or self.focus() != focus
            or item.CurrentIsOffscreen
            or item.CurrentIsPassword
            or not item.CurrentIsEnabled
        ):
            raise ValueError("element_changed")
        match action:
            case "click":
                b = current["bounds"]
                x, y = b["x"] + b["width"] // 2, b["y"] + b["height"] // 2
                # Hit-test the visible centre; never send a click through an overlay.
                uia = comtypes.client.CreateObject(
                    UI.CUIAutomation8, interface=UI.IUIAutomation
                )
                hit = uia.ElementFromPoint(UI.tagPOINT(x, y))
                for _ in range(12):
                    if not hit:
                        break
                    if uia.CompareElements(item, hit):
                        if self.focus() != focus:
                            break
                        self.click(x, y, "left", 1)
                        return
                    hit = uia.ControlViewWalker.GetParentElement(hit)
                raise ValueError("element_occluded")
            case "focus":
                item.SetFocus()
            case "invoke":
                _pattern(item, "Invoke").Invoke()
            case "toggle":
                _pattern(item, "Toggle").Toggle()
            case "select":
                _pattern(item, "SelectionItem").Select()
            case "expand":
                _pattern(item, "ExpandCollapse").Expand()
            case "collapse":
                _pattern(item, "ExpandCollapse").Collapse()
            case "set_value":
                _pattern(item, "Value").SetValue(value)
            case _:
                raise ValueError("unsupported_element_action")
