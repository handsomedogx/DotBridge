"""Execute and observe via the HTTP boundary, always on a simulated desktop."""

import secrets
import time
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from threading import Event
from uuid import uuid4

import pytest
from PIL import Image
from test_api import PASSWORD, Desktop, browser, login, snapshot

from app.core import execution
from app.core.config import Settings
from app.main import create_app

REGION = {"x": -75, "y": 200, "width": 320, "height": 160}
CLICK = {"type": "click", "x": 0, "y": 0}


class FocusedDesktop(Desktop):
    hwnd = 42
    color = "black"
    after_key = None

    def focus(self):
        return self.hwnd, 90, 101, (-1600, 0, 1600, 900)

    def capture(self, region):
        return Image.new("RGB", (region["width"], region["height"]), self.color)

    def click(self, *args):
        super().click(*args)
        self.color = "green"

    def key(self, keys):
        super().key(keys)
        if self.after_key == "focus_changed":
            self.hwnd += 1
        if self.after_key == "screen_changed":
            self.color = "white"


@pytest.fixture
def bridge():
    desktop = FocusedDesktop()
    app = create_app(
        Settings(password=PASSWORD), adapter=desktop, clock=lambda: desktop.now
    )
    with browser(app) as client:
        yield client, desktop


@pytest.fixture
def owner(bridge):
    client, desktop = bridge
    login(client)
    client.post("/api/control/acquire", json={}).raise_for_status()
    return client, desktop, snapshot(client, mode="raw", region=REGION)


def execute(frame, *commands, **options):
    return {
        "action_id": str(uuid4()),
        "frame_id": frame["frame_id"],
        "actions": list(commands),
        "wait_ms": 0,
        **options,
    }


def key(name):
    return {"type": "key", "keys": [name]}


@pytest.mark.parametrize("path", ["/api/execute", "/api/observe"])
def test_security_boundary(bridge, path):
    client, desktop = bridge
    body = (
        execute({"frame_id": "missing"}, CLICK)
        if path.endswith("execute")
        else {"mode": "raw"}
    )
    assert client.post(path, json=body).status_code == 401
    assert client.post(path, json={}).status_code == 401
    login(client)
    for headers in ({"X-CSRF-Token": "bad"}, {"Origin": "https://other.test"}):
        assert client.post(path, json=body, headers=headers).status_code == 403
    assert client.post(path, json=body).status_code == 423
    assert not desktop.events


def test_post_click_image_and_replay(owner):
    client, desktop, frame = owner
    request = execute(frame, {"type": "click", "x": 319, "y": 159})
    result = client.post("/api/execute", json=request).raise_for_status().json()
    assert result["action_id"] == request["action_id"]
    assert result["status"] == "sent" and result["completed"] == 1
    assert result["elapsed_ms"] >= 0 and result["physical"] == [244, 359]
    fresh = result["frame"]
    assert fresh["frame_id"] != frame["frame_id"] and fresh["seconds"] > 0
    assert fresh["region"] == REGION and fresh["screen"] == desktop.device()["screen"]
    assert (fresh["width"], fresh["height"]) == (320, 160)
    assert "image" not in fresh
    binary = client.get(fresh["image_url"]).raise_for_status()
    assert binary.headers["content-type"] == fresh["mime_type"] == "image/png"
    assert len(binary.content) == fresh["image_bytes"]
    with Image.open(BytesIO(binary.content)) as image:
        assert image.getpixel((319, 159)) == (0, 128, 0)
    # Test the frame and request ID independently.
    assert client.post("/api/execute", json=execute(frame, CLICK)).status_code == 409
    request["frame_id"] = fresh["frame_id"]
    assert client.post("/api/execute", json=request).status_code == 409
    assert desktop.events == [("click", 244, 359, "left", 1)]


def test_observe_is_separate_from_scaled_frame(owner):
    client, desktop, _ = owner
    full = snapshot(client)
    hd = (
        client.post("/api/observe", json={"mode": "raw", "region": REGION})
        .raise_for_status()
        .json()
    )
    assert "image" not in hd and hd["mime_type"] == "image/png"
    assert client.get(hd["image_url"]).raise_for_status().content.startswith(b"\x89PNG")
    assert hd["region"] == REGION and hd["frame_id"] != full["frame_id"]
    assert client.post("/api/execute", json=execute(hd, CLICK)).status_code == 409
    request = execute(full, {"type": "scroll", "x": 1599, "y": 449, "steps": -2})
    result = client.post("/api/execute", json=request).raise_for_status().json()
    assert result["frame"]["mime_type"] == "image/jpeg"
    assert (
        client.get(result["frame"]["image_url"])
        .raise_for_status()
        .content.startswith(b"\xff\xd8")
    )
    assert result["physical"] == [1599, 899]
    assert desktop.events == [("scroll", 1599, 899, -2)]


def test_active_lease_expires_while_polling(owner):
    client, desktop, frame = owner
    desktop.now += 20
    private = secrets.token_urlsafe(34)
    request = execute(frame, {"type": "text", "text": private}, refresh=False)
    response = client.post("/api/execute", json=request).raise_for_status()
    assert response.json()["frame"] is None
    assert response.json()["control"]["seconds"] == 90
    assert private not in response.text and private not in client.get("/api/logs").text
    desktop.now += 80
    assert client.get("/api/status").json()["control"]["seconds"] == 10
    desktop.now += 11
    assert client.get("/api/status").json()["control"]["state"] == "free"
    assert client.post("/api/execute", json=execute(frame, CLICK)).status_code == 423
    assert desktop.events == [("text", private)]


def test_invalid_input_rejected_before_any_dispatch(owner):
    client, desktop, frame = owner
    digit = key("7")
    for request in (
        execute(frame),
        execute(frame, {"type": "shell", "command": "invalid"}),
        execute(frame, {"type": "launch", "app": "cmd.exe"}),
        execute(frame, {**CLICK, "args": "extra"}),
        execute(frame, {**CLICK, "x": 320}),
        execute(frame, {**CLICK, "y": -1}),
        execute(frame, digit, wait_ms=1001),
        execute(frame, digit, unexpected="extra"),
        execute(frame, digit, key("f4")),
        execute(frame, digit, CLICK),
        execute(frame, *([digit] * 9)),
    ):
        assert client.post("/api/execute", json=request).status_code == 422
    desktop.now += 31
    assert client.post("/api/execute", json=execute(frame, digit)).status_code == 409
    assert not desktop.events


@pytest.mark.parametrize("fault", [None, "focus_changed", "screen_changed"])
def test_only_continue_batch_when_target_matches(owner, fault):
    client, desktop, frame = owner
    desktop.after_key = fault
    request = execute(frame, key("1"), key("5"), key("7"))
    result = client.post("/api/execute", json=request).raise_for_status().json()
    expected = "1" if fault else "157"
    assert result["completed"] == len(expected)
    assert result["status"] == ("paused" if fault else "sent")
    if fault:
        assert result["reason"] == fault
    assert client.post("/api/execute", json=request).status_code == 409
    assert desktop.events == [("key", [ch]) for ch in expected]


def test_stop_interrupts_wait_and_reacquiring_does_not_revive_batch(
    bridge, monkeypatch
):
    client, desktop = bridge
    # Share one TestClient portal so both sessions use the same ASGI event loop.
    login(client)
    emergency = client.build_request("POST", "/api/control/stop", json={})
    client.cookies.clear()
    login(client)
    client.post("/api/control/acquire", json={}).raise_for_status()
    frame = snapshot(client, mode="raw", region=REGION)
    batch = execute(frame, key("1"), key("5"), key("7"), wait_ms=700)
    first_key = Event()
    send_key = desktop.key

    def notify(keys):
        send_key(keys)
        first_key.set()

    monkeypatch.setattr(desktop, "key", notify)
    with ThreadPoolExecutor(max_workers=1) as worker:
        pending = worker.submit(client.post, "/api/execute", json=batch)
        assert first_key.wait(timeout=2)
        start = time.monotonic()
        stopped = client.send(emergency).raise_for_status()
        assert time.monotonic() - start < 0.6
        assert stopped.json()["state"] == "free"
        client.post("/api/control/acquire", json={}).raise_for_status()
        result = pending.result(timeout=3).raise_for_status().json()

    assert result["status"] == "paused" and result["reason"] == "stopped"
    assert result["frame"] is None and result["completed"] == 1
    assert client.get("/api/status").json()["frame_id"] is None
    assert client.post("/api/execute", json=batch).status_code == 409
    assert desktop.events == [("key", ["1"])]


def test_unknown_and_failed_capture_never_reuse_the_input_frame(owner, monkeypatch):
    client, desktop, frame = owner

    def unavailable(*_):
        raise OSError("private")

    with monkeypatch.context() as patch:
        patch.setattr(desktop, "click", unavailable)
        command = execute(frame, CLICK)
        result = client.post("/api/execute", json=command).raise_for_status().json()
        assert result["status"] == "unknown" and result["frame"] is None
        assert client.post("/api/execute", json=command).status_code == 409
    new = snapshot(client, region=REGION)
    monkeypatch.setattr(desktop, "capture", unavailable)
    command = execute(new, CLICK)
    result = client.post("/api/execute", json=command).raise_for_status().json()
    assert result["status"] == "sent" and result["reason"] == "capture_failed"
    assert result["frame"] is None
    assert client.post("/api/execute", json=execute(new, CLICK)).status_code == 409
    assert len(desktop.events) == 1


@pytest.mark.parametrize("case", ["ready", "timeout", "lost"])
def test_launch_waits_for_real_focus_and_never_returns_a_wrong_window(
    owner, monkeypatch, case
):
    client, desktop, frame = owner
    ticket = object()
    probes = []
    captured_at = []
    capture = desktop.capture

    def ready(probe, *, activate=False):
        assert probe is ticket
        probes.append(activate)
        if case == "timeout":
            return False
        if case == "lost" and captured_at:
            return False
        return len(probes) >= 3

    def tracked_capture(region):
        captured_at.append(len(probes))
        return capture(region)

    monkeypatch.setattr(execution, "PROBE_INTERVAL", 0.001)
    monkeypatch.setattr(execution, "LAUNCH_TIMEOUT", 0.05 if case == "timeout" else 2.0)
    monkeypatch.setattr(desktop, "launch", lambda _: ticket)
    monkeypatch.setattr(desktop, "launch_ready", ready, raising=False)
    monkeypatch.setattr(desktop, "capture", tracked_capture)
    command = execute(frame, {"type": "launch", "app": "calculator"})
    response = client.post("/api/execute", json=command).raise_for_status().json()
    assert response["completed"] == 1
    if case == "timeout":
        assert response["reason"] == "launch_timeout" and not captured_at
    else:
        assert len(captured_at) == 1 and captured_at[0] >= 5
        assert probes[-2:] == [False, False]
        if case == "lost":
            assert response["reason"] == "launch_focus_lost"
    if case == "ready":
        assert response["status"] == "sent" and response["frame"]["image_url"]
    else:
        assert response["status"] == "paused" and response["frame"] is None
    assert client.post("/api/execute", json=command).status_code == 409


def test_invalid_field_path_never_echoes_values(owner):
    client, _, frame = owner
    invalid = execute(frame, key("1"), {"type": "key", "keys": [True]})
    result = client.post("/api/execute", json=invalid)
    assert result.status_code == 422
    assert result.json()["errors"][0]["field"] == "actions[1].keys[0]"
    assert "input" not in result.json()["errors"][0]
