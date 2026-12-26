"""Binary frame access and recovery of lost action replies on a fake desktop."""

import secrets
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from uuid import uuid4

import pytest
from test_api import PASSWORD, action, browser, instance, login, snapshot
from test_execute import CLICK, REGION, execute


@pytest.fixture
def owner():
    app, desktop = instance()
    with browser(app) as client:
        login(client)
        client.post("/api/control/acquire", json={}).raise_for_status()
        yield client, desktop, snapshot(client, region=REGION)


def observe(client):
    return (
        client.post("/api/observe", json={"region": REGION}).raise_for_status().json()
    )


def receipt(command):
    return "/api/actions/" + command["action_id"]


def test_binary_images_are_private_and_independently_replaced(owner):
    client, desktop, frame = owner
    hd = observe(client)
    with browser(client.app) as other:
        for item in frame, hd:
            assert "image" not in item and "base64" not in str(item)
            url = item["image_url"]
            assert url == "/api/frames/" + item["frame_id"]
            assert other.get(url).status_code == 401
            data = client.get(url).raise_for_status()
            assert data.headers["content-type"] == item["mime_type"]
            assert (
                len(data.content)
                == int(data.headers["content-length"])
                == item["image_bytes"]
            )
            assert data.headers["cache-control"] == "no-store"
            assert client.get(url).content == data.content
        login(other)
        assert other.get(frame["image_url"]).status_code == 423
        assert other.get(hd["image_url"]).status_code == 423
    desktop.now += 4
    new = snapshot(client, region=REGION)
    assert client.get(frame["image_url"]).status_code == 404
    assert client.get(hd["image_url"]).status_code == 200
    replacement = observe(client)
    assert client.get(hd["image_url"]).status_code == 404
    desktop.now += 29
    for item in new, replacement:
        assert client.get(item["image_url"]).status_code == 200
    desktop.now += 2
    for item in new, replacement:
        assert client.get(item["image_url"]).status_code == 404
    assert client.get("/api/status").json()["control"]["seconds"] == 59
    assert not desktop.events


@pytest.mark.parametrize("command", ["release", "stop"])
def test_revoked_control_clears_both_image_slots(owner, command):
    client, _, frame = owner
    hd = observe(client)
    client.post("/api/control/" + command, json={}).raise_for_status()
    for item in frame, hd:
        assert client.get(item["image_url"]).status_code == 423
    client.post("/api/control/acquire", json={}).raise_for_status()
    for item in frame, hd:
        assert client.get(item["image_url"]).status_code == 404


@pytest.mark.parametrize("endpoint", ["action", "execute"])
def test_receipt_is_session_private_and_read_only(owner, endpoint):
    client, desktop, frame = owner
    private = secrets.token_urlsafe(24)
    step = {"type": "text", "text": private}
    command = (
        execute(frame, step)
        if endpoint == "execute"
        else action(frame, "text", text=private)
    )
    path = "/api/" + endpoint
    url = receipt(command)
    assert client.get(url).status_code == 404
    client.post(path, json=command).raise_for_status()
    desktop.now += 8
    response = client.get(url).raise_for_status()
    assert response.headers["cache-control"] == "no-store"
    data = response.json()
    assert data["action_id"] == command["action_id"]
    assert data["status"] == "sent" and data["completed"] == data["total"] == 1
    assert data["elapsed_ms"] >= 0 and data["physical"] is None
    assert all(
        s not in response.text
        for s in (private, PASSWORD, client.headers["X-CSRF-Token"])
    )
    assert set(data).isdisjoint(
        {"image", "image_url", "frame", "text", "keys", "actions"}
    )
    assert client.get("/api/status").json()["control"]["seconds"] == 82
    assert client.post(path, json=command).status_code == 409
    client.post("/api/control/release", json={}).raise_for_status()
    assert client.get(url).json() == data
    with browser(client.app) as other:
        assert other.get(url).status_code == 401
        login(other)
        assert other.get(url).status_code == 404
    client.post("/api/logout", json={}).raise_for_status()
    assert client.get(url).status_code == 401
    login(client)
    assert client.get(url).status_code == 404
    assert client.get(f"/api/actions/{uuid4()}").status_code == 404
    assert desktop.events == [("text", private)]


def test_pending_receipt_then_one_delivery_even_with_lost_response(owner, monkeypatch):
    client, desktop, frame = owner
    command = execute(frame, CLICK)
    capturing, resume = Event(), Event()
    capture = desktop.capture

    def hold(region):
        capturing.set()
        assert resume.wait(timeout=3)
        return capture(region)

    monkeypatch.setattr(desktop, "capture", hold)
    with ThreadPoolExecutor(max_workers=1) as worker:
        pending = worker.submit(client.post, "/api/execute", json=command)
        try:
            assert capturing.wait(timeout=2)
            assert (
                client.get(receipt(command)).raise_for_status().json()["status"]
                == "pending"
            )
            assert client.post("/api/execute", json=command).status_code == 409
        finally:
            resume.set()
        # Deliberately discard the response body. The action ID is all the caller kept.
        pending.result(timeout=3).raise_for_status()
    data = client.get(receipt(command)).raise_for_status().json()
    assert data["status"] == "sent" and data["physical"] == [-75, 200]
    assert data["sent"] is True and data["captured"] is True
    assert data["goal"] == "unverified"
    assert data["frame_id"] == client.get("/api/status").json()["frame_id"]
    assert data["frame_id"] != frame["frame_id"]
    assert desktop.events == [("click", -75, 200, "left", 1)]


def test_partial_send_stays_unknown_on_lookup(owner, monkeypatch):
    client, desktop, frame = owner
    command = execute(frame, CLICK)

    def fail(*args):
        desktop.events.append("partial")
        raise OSError("private")

    monkeypatch.setattr(desktop, "click", fail)
    client.post("/api/execute", json=command).raise_for_status()
    response = client.get(receipt(command)).raise_for_status()
    assert response.json()["status"] == "unknown"
    assert response.json()["sent"] is None
    assert response.json()["goal"] == "unverified"
    assert "private" not in response.text
    assert client.post("/api/execute", json=command).status_code == 409
    assert desktop.events == ["partial"]


def test_paused_batch_lookup_does_not_resume_or_outlive_session(owner):
    # This fake has no trustworthy foreground window. The guard must fail closed.
    client, desktop, frame = owner
    command = execute(
        frame, {"type": "key", "keys": ["1"]}, {"type": "key", "keys": ["2"]}
    )
    client.post("/api/execute", json=command).raise_for_status()
    data = client.get(receipt(command)).raise_for_status().json()
    assert (data["status"], data["reason"]) == ("paused", "focus_changed")
    assert data["completed"] == 0 and data["total"] == 2
    desktop.now += 3601
    assert client.get(receipt(command)).status_code == 401
    assert not desktop.events
