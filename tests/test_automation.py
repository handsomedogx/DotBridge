"""Test the UIA boundary without interacting with any real window."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from test_api import Desktop

from app.adapters import automation
from app.adapters.windows import WindowFocus
from app.core.content import extract_content
from app.core.screen import capture_frame

FOCUS = WindowFocus(11, 40, 12, (0, 0, 100, 100))
REGION = {"x": 0, "y": 0, "width": 100, "height": 100}


def fake_item(**updates):
    state = {
        "CachedControlType": automation.UI.UIA_EditControlTypeId,
        "CachedBoundingRectangle": SimpleNamespace(
            left=8, top=10, right=130, bottom=45
        ),
        "CachedName": "查询",
        "CachedAriaRole": "textbox",
        "CachedIsEnabled": True,
        "CachedIsOffscreen": False,
        "CachedIsKeyboardFocusable": True,
        "CachedHasKeyboardFocus": False,
        "CachedIsPassword": False,
        "CurrentIsPassword": False,
        "CurrentIsEnabled": True,
        "CurrentIsOffscreen": False,
        "GetCachedPropertyValue": lambda key: {
            automation.UI.UIA_RuntimeIdPropertyId: (1, 22),
            automation.UI.UIA_ValueValuePropertyId: "abc",
            automation.UI.UIA_IsValuePatternAvailablePropertyId: True,
        }.get(key, False),
    }
    return SimpleNamespace(**{**state, **updates})


def test_bounds_password_and_visible_actions():
    assert (
        automation._node(fake_item(CachedIsOffscreen=True), FOCUS, None, REGION) is None
    )
    row = automation._node(fake_item(), FOCUS, None, REGION)
    assert row["bounds"] == dict(REGION, x=8, y=10, width=92, height=35)
    assert "set_value" in row["actions"] and row["text"] == "abc"
    hidden = automation._node(fake_item(CachedIsPassword=True), FOCUS, None, REGION)
    assert hidden["name"] == hidden["text"] == hidden["url"] == ""
    assert not hidden["actions"]


@pytest.mark.parametrize("change", ["text", "url", "bounds", "focus", "disabled"])
def test_revalidate_before_acting(monkeypatch, change):
    client = automation.Automation()
    client.focus = lambda: None if change == "focus" else FOCUS
    item = fake_item(CurrentIsEnabled=change != "disabled")
    row = automation._node(item, FOCUS, None, REGION)
    actual = row.copy()
    if change in ("url", "text", "bounds"):
        actual[change] = "changed"
    monkeypatch.setattr(automation, "_walk", lambda *args: (item, actual))
    pattern = Mock()
    monkeypatch.setattr(automation, "_pattern", pattern)
    with pytest.raises(ValueError, match="element_changed"):
        client._act(FOCUS, row, "set_value", "value")
    pattern.assert_not_called()


def test_no_provider_still_returns_screenshot():
    desktop = Desktop()
    desktop.focus = lambda: FOCUS
    desktop.accessibility = Mock(side_effect=OSError("unavailable"))
    frame = capture_frame(desktop, desktop.device(), "raw", REGION)
    assert frame.tree["status"] == "unavailable" and frame.tree["nodes"] == []
    assert frame.data.startswith(b"\x89PNG")


def test_document_text_links_images_and_prices_are_visible_and_separate():
    def node(key, parent, kind, name, x, url="", private=False):
        return {
            "id": key,
            "parent": parent,
            "type": kind,
            "state": {"password": private},
            "name": name,
            "url": url,
            "bounds": {"x": x, "y": 0, "width": 30, "height": 24},
        }

    doc = node("D", None, "Document", "展览", "0", "https://example.test")
    page = {
        "window": "Browser",
        "nodes": [
            node("bar", None, "Text", "地址栏", 0),
            doc,
            node("n", "D", "Text", "票价", 0),
            node("y", "D", "Text", "￥", 30),
            node("p", "D", "Text", "28.00", 60),
            node("l", "D", "Hyperlink", "海报", 150, "https://example.test/item"),
            node("i", "l", "Image", "展览海报", 150),
            node("password", "D", "Text", "机密", 260, private=True),
        ],
    }
    content = extract_content(page)
    assert content["prices"] == ["￥28.00"]
    assert "地址栏" not in str(content) and "机密" not in str(content)
    assert content["links"][0]["url"] == content["images"][0]["link"]
    assert not content["images"][0]["url"]
