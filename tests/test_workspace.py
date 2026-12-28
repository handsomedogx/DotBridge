"""Exercise the workbench against a synthetic foreground window and clipboard."""

import secrets
from uuid import uuid4

import pytest
from test_api import PASSWORD, browser, login, snapshot
from test_execute import REGION, FocusedDesktop, execute, key

from app.adapters.windows import WindowFocus
from app.core.config import Settings
from app.main import create_app


class Workspace(FocusedDesktop):
    def __init__(self):
        super().__init__()
        self.page = "首页"
        self.node_id = "item-1"
        self.enabled = True
        self.lists = 0
        self.sequence = 20
        self.clip = secrets.token_urlsafe(20)
        self.reads = []

    def focus(self):
        return WindowFocus(self.hwnd, 90, 101, (-1600, 0, 1600, 900))

    def accessibility(self, focus, region):
        assert focus == self.focus()
        node = {
            "id": self.node_id,
            "parent": None,
            "name": "商品详情",
            "text": self.page,
            "type": "Hyperlink",
            "url": "https://example.test/item",
            "state": {"enabled": self.enabled, "focused": False, "password": False},
            "bounds": {"x": 1, "y": 210, "width": 80, "height": 30},
            "actions": ["invoke", "focus"] if self.enabled else [],
        }
        return {"status": "ok", "window": "测试窗口", "nodes": [node]}

    def element(self, focus, node, action, value):
        assert focus == self.focus() and node["id"] == self.node_id and self.enabled
        self.events.append(("element", node["id"], action))
        if action == "invoke":
            self.page = "明信片 ¥25.00"
            self.node_id = "item-2"

    def windows(self):
        self.lists += 1
        return [
            {
                "hwnd": hwnd,
                "pid": 90,
                "title": f"窗口 {hwnd}",
                "rect": REGION.copy(),
                "active": hwnd == self.hwnd,
                "minimized": False,
            }
            for hwnd in (42, 43)
        ]

    def switch_window(self, window):
        self.hwnd = window["hwnd"]
        self.events.append(("switch", self.hwnd))

    def key(self, keys):
        super().key(keys)
        if keys == ["ctrl", "c"]:
            self.sequence += 1

    def clipboard_sequence(self):
        return self.sequence

    def read_clipboard(self, sequence):
        self.reads.append(sequence)
        if sequence != self.sequence:
            raise ValueError("clipboard_changed")
        return self.clip

    def move(self, x, y):
        self.events.append(("move", x, y))

    def drag(self, x, y, to_x, to_y, duration_ms, button, *, cancelled=None):
        assert cancelled is None or not cancelled()
        self.events.append(("drag", x, y, to_x, to_y, duration_ms, button))


@pytest.fixture
def workspace():
    fake = Workspace()
    app = create_app(
        Settings(password=PASSWORD, port=8765),
        adapter=fake,
        clock=lambda: fake.now,
        legacy_snapshots=True,
    )
    with browser(app) as client:
        login(client)
        client.post("/api/control/acquire", json={}).raise_for_status()
        yield client, fake, snapshot(client, region=REGION)


def submit(client, frame, *steps, **options):
    body = execute(frame, *steps, **options)
    return client.post("/api/execute", json=body).raise_for_status().json()


def element(node_id, action="invoke"):
    return {"type": "element", "element_id": node_id, "action": action}


def test_accessible_content_and_action_results_are_distinct(workspace):
    client, desktop, frame = workspace
    assert not desktop.lists and not desktop.reads
    node = frame["tree"]["nodes"][0]
    assert node["name"] == "商品详情" and node["text"] == "首页"
    assert node["url"] == "https://example.test/item"
    step = element(node["id"])
    step["expect"] = {"text": "¥25.00", "window": "测试"}
    result = submit(client, frame, step)
    assert result["sent"] is True and result["captured"] is True
    assert result["goal"] == "matched"
    new = result["frame"]
    assert new["tree"]["nodes"][0]["text"] == desktop.page == "明信片 ¥25.00"
    assert new["frame_id"] != frame["frame_id"]
    assert client.post("/api/execute", json=execute(frame, step)).status_code == 409
    assert client.post("/api/execute", json=execute(new, step)).status_code in (
        409,
        422,
    )
    receipt = client.get("/api/actions/" + result["action_id"]).raise_for_status()
    assert receipt.json()["goal"] == "matched"
    logs = client.get("/api/logs").raise_for_status()
    assert any(
        e.get("image_bytes") == new["image_bytes"] and "elapsed_ms" in e
        for e in logs.json()["logs"]
    )
    for private in ("¥25.00", "商品详情", "example.test"):
        assert private not in logs.text and private not in receipt.text
    assert desktop.events == [("element", "item-1", "invoke")]


def test_forged_disabled_or_wrong_capability_never_dispatches(workspace):
    client, desktop, frame = workspace
    for step in (
        element("unseen"),
        element("item-1", "toggle"),
        {**element("item-1", "set_value"), "value": "private"},
    ):
        assert client.post("/api/execute", json=execute(frame, step)).status_code in (
            409,
            422,
        )
    desktop.enabled = False
    disabled = snapshot(client, region=REGION)
    step = element(disabled["tree"]["nodes"][0]["id"])
    assert client.post("/api/execute", json=execute(disabled, step)).status_code in (
        409,
        422,
    )
    assert not desktop.events


def test_failed_expectation_interrupts_a_mixed_batch(workspace):
    client, desktop, frame = workspace
    first = {**element("item-1"), "expect": {"text": "缺货"}}
    result = submit(client, frame, first, key("enter"))
    assert result["goal"] == "mismatch" and result["status"] == "paused"
    assert result["completed"] == 1 and result["reason"]
    assert desktop.events == [("element", "item-1", "invoke")]
    assert any(
        e.get("reason") == result["reason"]
        for e in client.get("/api/logs").json()["logs"]
    )


def test_general_pointer_batch_maps_both_ends_and_rejects_invalid_targets(workspace):
    client, desktop, _ = workspace
    frame = snapshot(client)
    move = {"type": "move", "x": 200, "y": 100}
    drag = {
        "type": "drag",
        "x": 200,
        "y": 100,
        "to_x": 1599,
        "to_y": 449,
        "duration_ms": 100,
        "button": "left",
    }
    scroll = {"type": "scroll", "x": 0, "y": 0, "axis": "horizontal", "steps": 2}
    bad = execute(frame, {**drag, "to_x": 1600})
    assert client.post("/api/execute", json=bad).status_code == 422
    result = submit(client, frame, move, drag, scroll, key("enter"))
    assert result["completed"] == 4 and result["goal"] == "unverified"
    assert desktop.events == [
        ("move", -1199, 201),
        ("drag", -1199, 201, 1599, 899, 100, "left"),
        ("scroll", -1599, 1, "horizontal", 2),
        ("key", ["enter"]),
    ]


def test_switch_only_a_listed_window_from_the_current_lease(workspace):
    client, desktop, frame = workspace
    with browser(client.app) as other:
        assert other.get("/api/windows").status_code == 401
        login(other)
        assert other.get("/api/windows").status_code == 423
    assert desktop.lists == 0
    items = client.get("/api/windows").raise_for_status().json()["windows"]
    target = next(item for item in items if not item["active"])
    assert "hwnd" not in target and "pid" not in target
    step = {"type": "window", "window_id": target["window_id"]}
    assert step["window_id"] != "43"
    assert (
        client.post("/api/execute", json=execute(frame, step, key("1"))).status_code
        == 422
    )
    assert submit(client, frame, step)["sent"] is True
    client.post("/api/control/release", json={}).raise_for_status()
    client.post("/api/control/acquire", json={}).raise_for_status()
    fresh = snapshot(client)
    assert client.post("/api/execute", json=execute(fresh, step)).status_code in (
        409,
        422,
    )
    assert desktop.events == [("switch", 43)]


def test_clipboard_is_explicit_and_single_use(workspace):
    client, desktop, frame = workspace
    path = "/api/clipboard"
    fake = {"action_id": str(uuid4())}
    with browser(client.app) as other:
        assert other.post(path, json=fake).status_code == 401
        login(other)
        assert other.post(path, json=fake).status_code == 423
    assert client.post(path, json=fake).status_code in (403, 404, 409)
    result = submit(client, frame, {"type": "key", "keys": ["ctrl", "c"]})
    body = {"action_id": result["action_id"]}
    assert not desktop.reads
    assert (
        client.post(path, json=body, headers={"X-CSRF-Token": "bad"}).status_code == 403
    )
    assert (
        client.post(path, json=body).raise_for_status().json()["text"] == desktop.clip
    )
    assert client.post(path, json=body).status_code in (403, 404, 409)
    assert desktop.reads == [desktop.sequence]
    assert desktop.clip not in client.get("/api/logs").text
    assert desktop.clip not in client.get("/api/actions/" + body["action_id"]).text


@pytest.mark.parametrize("fault", ["replaced", "released", "not_copy", "no_new_copy"])
def test_do_not_reveal_unrelated_clipboard(workspace, fault):
    client, desktop, frame = workspace
    if fault == "no_new_copy":
        # An empty selection need not replace earlier, unrelated clipboard data.
        desktop.key = lambda keys: desktop.events.append(("key", keys))
    keys = ["ctrl", "a" if fault == "not_copy" else "c"]
    result = submit(client, frame, {"type": "key", "keys": keys})
    if fault == "replaced":
        desktop.sequence += 1
    elif fault == "released":
        client.post("/api/control/release", json={}).raise_for_status()
        client.post("/api/control/acquire", json={}).raise_for_status()
    response = client.post("/api/clipboard", json={"action_id": result["action_id"]})
    assert response.status_code in (403, 404, 409)
    assert desktop.clip not in response.text
