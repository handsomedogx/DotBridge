"""Headless workbench checks. All desktop state, including clipboard data, is fake."""

import json
from math import ceil, floor

import pytest
from PIL import Image
from test_api import PASSWORD

pw = pytest.importorskip("playwright.sync_api")
pytest_plugins = ["test_console"]


@pytest.fixture
def workbench(page, console):
    origin, desktop = console
    errors = []
    page.on("pageerror", errors.append)
    page.goto(origin)
    page.get_by_label("访问口令", exact=True).fill(PASSWORD)
    page.get_by_role("button", name="登录", exact=True).click()
    page.locator("#acquire").click()
    page.locator("#readTree").click()
    pw.expect(page.locator("#aiMode")).to_have_attribute("aria-pressed", "true")
    pw.expect(page.locator("#treeState")).to_have_text("已同步")
    page.locator("#picture[aria-disabled=false]").wait_for(timeout=10000)
    yield desktop
    assert not errors


def execute(page):
    previous = page.locator("#frameId").text_content()
    with page.expect_response("**/api/execute") as response:
        page.locator("#executeCommand").click()
    assert response.value.ok
    data = response.value.json()
    assert response.value.request.post_data_json["frame_id"] == previous
    assert data["frame"] is None and data["captured"] is False
    assert response.value.request.post_data_json["refresh"] is False
    page.locator("#picture[aria-disabled=false]").wait_for(timeout=10000)
    return data


def test_region_drag_is_observation_only(page, workbench):
    before = page.locator("#frameId").text_content()
    sends = []
    page.on(
        "request", lambda r: sends.append(r) if r.url.endswith("/execute") else None
    )
    page.locator("#boxZoom").click()
    box = page.locator("#screen").bounding_box()
    # Drag in reverse on a downscaled, negative-origin virtual desktop.
    x, y = ceil(box["x"]) + 25, ceil(box["y"]) + 15
    x2, y2 = x + 91, y + 53
    with page.expect_response("**/api/observe") as response:
        page.mouse.move(x2, y2)
        page.mouse.down()
        page.mouse.move(x, y, steps=4)
        page.mouse.up()
    left = floor((x - box["x"]) / box["width"] * 3200)
    top = floor((y - box["y"]) / box["height"] * 900)
    width = ceil((x2 - box["x"]) / box["width"] * 3200) - left
    height = ceil((y2 - box["y"]) / box["height"] * 900) - top
    assert response.value.request.post_data_json["region"] == {
        "x": left - 1600,
        "y": top,
        "width": width,
        "height": height,
    }
    pw.expect(page.locator("#hdImage")).to_have_js_property("naturalWidth", width)
    pw.expect(page.locator("#hdImage")).to_have_js_property("naturalHeight", height)
    page.locator("#closeHD").click()
    assert page.locator("#frameId").text_content() == before
    assert not workbench.events and not sends


def test_element_dispatch_updates_tree_and_business_information(page, workbench):
    page.locator("#treeSearch").fill("商品")
    page.locator("#treeList .inspectItem").click()
    pw.expect(page.locator("#elementHighlight")).to_be_visible()
    page.locator("#elementFill").click()
    command = page.locator("#command")
    step = json.loads(command.input_value())
    assert step == {"type": "element", "element_id": "item-1", "action": "invoke"}
    assert not workbench.events
    command.fill(json.dumps({**step, "expect": {"text": "明信片"}}, ensure_ascii=False))
    execute(page)
    assert workbench.events == [("element", "item-1", "invoke")]
    pw.expect(page.locator("#treeList")).to_contain_text("item-1")
    page.locator("#readTree").click()
    pw.expect(page.locator("#treeList")).to_contain_text("item-2")
    pw.expect(page.locator("#sentStatus")).to_have_text("动作已发送")
    pw.expect(page.locator("#goalStatus")).to_have_text("符合预期")
    page.locator("#treeSearch").clear()
    page.locator("#infoTab").click()
    page.select_option("#infoFilter", "link")
    info = page.locator("#infoList")
    pw.expect(info).to_contain_text("明信片")
    pw.expect(info).to_contain_text("https://example.test/item")
    page.select_option("#infoFilter", "price")
    pw.expect(info).to_contain_text("¥25.00")
    page.locator("#release").click()
    pw.expect(info).to_be_empty()
    pw.expect(page.locator("#treeList")).to_be_empty()


def test_window_switch_requires_explicit_selection_and_execution(page, workbench):
    assert workbench.lists == 0
    page.locator("#openWindows").click()
    page.locator("#windowList button").filter(has_text="窗口 43").click()
    assert workbench.lists == 1 and not workbench.events
    step = json.loads(page.locator("#command").input_value())
    assert step["type"] == "window" and step["window_id"] != "43"
    execute(page)
    assert workbench.events == [("switch", 43)]
    pw.expect(page.locator("#treeList")).to_be_empty()
    pw.expect(page.locator("#sentStatus")).to_have_text("动作已发送")
    pw.expect(page.locator("#goalStatus")).to_have_text("目标未核实")


def test_visible_body_and_image_metadata_only_load_crop_on_request(page, workbench):
    original = workbench.accessibility
    region = {"x": -80, "y": 200, "width": 92, "height": 62}

    def article(focus, bounds):
        tree = original(focus, bounds)
        link = tree["nodes"][0]
        text = {
            **link,
            "id": "body",
            "type": "Text",
            "name": "可见的商品正文",
            "text": "",
            "url": "",
            "actions": [],
        }
        image = {
            **text,
            "id": "cover",
            "parent": link["id"],
            "type": "Image",
            "bounds": region,
            "name": "明信片封面",
            "url": "https://example.test/cover.png",
        }
        tree["nodes"].extend([text, image])
        return tree

    workbench.accessibility = article
    external, observations = [], []

    def block(route):
        external.append(route.request.url)
        route.abort()

    page.route("https://example.test/**", block)
    page.on(
        "request",
        lambda r: observations.append(r) if r.url.endswith("/observe") else None,
    )
    page.locator("#readTree").click()
    pw.expect(page.locator("#treeList")).to_contain_text("明信片封面")
    page.locator("#infoTab").click()
    page.select_option("#infoFilter", "article")
    info = page.locator("#infoList")
    pw.expect(info).to_contain_text("可见的商品正文")
    page.select_option("#infoFilter", "image")
    for label in (
        "明信片封面",
        "https://example.test/cover.png",
        "https://example.test/item",
    ):
        pw.expect(info).to_contain_text(label)
    info.get_by_role("button").click()
    assert not observations and not external
    page.locator("#elementHD").click()
    pw.expect(page.locator("#hdImage")).to_have_js_property(
        "naturalWidth", region["width"]
    )
    assert len(observations) == 1 and observations[0].post_data_json["region"] == region
    assert not external and not workbench.events


def test_clipboard_read_is_a_separate_explicit_request(page, workbench):
    reads = []
    page.on(
        "request", lambda r: reads.append(r) if r.url.endswith("/clipboard") else None
    )
    button = page.locator("#readClipboard")
    pw.expect(button).to_be_hidden()
    page.locator("#command").fill('{"type":"key","keys":["ctrl","c"]}')
    result = execute(page)
    pw.expect(button).to_be_visible()
    assert not reads and not workbench.reads
    assert workbench.clip not in page.content()
    button.click()
    pw.expect(page.locator("#clipboardText")).to_have_text(workbench.clip)
    assert len(reads) == 1 and reads[0].method == "POST"
    assert reads[0].post_data_json == {"action_id": result["action_id"]}
    assert workbench.reads == [workbench.sequence]
    page.get_by_role("button", name="关闭内容", exact=True).click()
    pw.expect(page.locator("#clipboardText")).to_be_empty()
    pw.expect(button).to_be_hidden()


def test_tree_same_window_snapshot_and_foreground_invalidation(page, workbench):
    tree = page.locator("#treeList")
    tree.get_by_role("button").click()
    page.locator("#elementFill").click()
    pw.expect(page.locator("#elementHighlight")).to_be_visible()
    workbench.patches.put(([(16, 16, Image.new("RGB", (4, 4), "red"))], None))
    pw.expect(page.locator("#treeState")).to_have_text("采集快照")
    pw.expect(page.locator("#elementHighlight")).to_be_hidden()
    pw.expect(page.locator("#executeCommand")).to_be_enabled()
    pw.expect(tree).to_contain_text("item-1")
    assert "测试窗口" in page.locator("#windowTitle").text_content()
    workbench.hwnd = 43
    pw.expect(tree).to_be_empty()
    pw.expect(page.locator("#executeCommand")).to_be_disabled()
    assert not workbench.events


def test_tree_basis_is_retained_after_unrelated_paint(page, workbench):
    original = page.locator("#frameId").text_content()
    workbench.patches.put(([(2600, 845, Image.new("RGB", (10, 12), "blue"))], None))
    pw.expect(page.locator("#treeState")).to_have_text("采集快照")
    page.locator("#treeList .inspectItem").click()
    page.locator("#elementFill").click()
    with page.expect_response("**/api/execute") as response:
        page.locator("#executeCommand").click()
    assert response.value.request.post_data_json["frame_id"] == original
    assert response.value.json()["status"] == "sent"
    assert workbench.events == [("element", "item-1", "invoke")]


def test_window_selection_survives_unverifiable_foreground(page, workbench):
    original = page.locator("#frameId").text_content()
    page.locator("#openWindows").click()
    page.locator("#windowList button").filter(has_text="窗口 43").click()
    workbench.focus = lambda: None
    pw.expect(page.locator("#frameId")).not_to_have_text(original)
    pw.expect(page.locator("#picture")).to_have_attribute("aria-disabled", "true")
    with page.expect_response("**/api/execute") as response:
        page.locator("#executeCommand").click()
    assert response.value.request.post_data_json["frame_id"] == original
    assert response.value.json()["status"] == "sent"
    assert workbench.events == [("switch", 43)]
