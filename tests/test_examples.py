"""Copy and validate command examples locally without writing to the OS clipboard."""

import json

import pytest
from test_api import PASSWORD

pw = pytest.importorskip("playwright.sync_api")
pytest_plugins = ["test_console"]


def test_examples_and_validation(page, console):
    origin, desktop = console
    page.add_init_script(
        """Object.defineProperty(navigator, 'clipboard', {value: {
            writeText: async text => {window.exampleCopy = text;}
        }})"""
    )
    page.goto(origin)
    page.get_by_label("访问口令", exact=True).fill(PASSWORD)
    page.get_by_role("button", name="登录", exact=True).click()
    page.locator("#acquire").click()
    page.locator("#picture[aria-disabled=false]").wait_for(timeout=10000)
    command = page.locator("#command")
    validation = page.locator("#validation")
    run = page.locator("#executeCommand")
    for name in ("单击", "双击", "键盘", "文字", "批量按键"):
        page.locator("#example").click()
        copy = page.get_by_role("button", name=f"复制{name}示例")
        copy.click()
        copied = page.evaluate("window.exampleCopy")
        page.get_by_role("button", name=f"填入{name}示例").click()
        assert command.input_value() == copied
        value = json.loads(copied)
        if name in ("单击", "双击"):
            assert value.get("count", 1) == (2 if name == "双击" else 1)
        pw.expect(run).to_be_enabled()

    for value, path in (
        ({"type": "click", "x": 3200, "y": 10}, "x"),
        ({"type": "click", "x": 0}, "y"),
        ({"type": "click", "x": 0, "y": 8, "count": True}, "count"),
        ({"type": "scroll", "x": 1, "y": 9, "steps": 0}, "steps"),
        ({"type": "text", "text": "private\u0000"}, "text"),
        ({"type": "key", "keys": ["a", "ctrl"]}, "keys[0]"),
        ({"type": "launch", "app": "private"}, "type"),
        ({"type": "text", "text": "private", "args": "private"}, "args"),
        (
            [{"type": "key", "keys": ["7"]}, {"type": "key", "keys": ["bad-key"]}],
            "actions[1].keys[0]",
        ),
    ):
        command.fill(json.dumps(value))
        assert validation.inner_text().startswith(path + " · ")
        assert "private" not in validation.inner_text()
        pw.expect(run).to_be_disabled()
    command.fill('{"type":"text","text": private}')
    assert (
        "JSON" in validation.inner_text() and "private" not in validation.inner_text()
    )
    pw.expect(run).to_be_disabled()
    assert desktop.events == []
