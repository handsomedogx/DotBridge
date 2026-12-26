"""Exercise the same HTTP boundary as the console without touching the host desktop."""

import secrets
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app.core.config import Settings
from app.main import create_app

ORIGIN = "http://127.0.0.1:8765"
REMOTE = "https://bridge.test"
PASSWORD = secrets.token_urlsafe(32)


class Desktop:
    now = 1000.0
    dpi = 120

    def __init__(self):
        self.events = []

    def device(self):
        return {
            "name": "test-pc",
            "os": "Windows",
            "screen": {"x": -1600, "y": 0, "width": 3200, "height": 900},
            "monitors": [
                {
                    "x": x,
                    "y": 0,
                    "width": 1600,
                    "height": 900,
                    "primary": x == 0,
                    "dpi_x": self.dpi,
                    "dpi_y": self.dpi,
                }
                for x in (-1600, 0)
            ],
            "apps": ["calculator", "notepad"],
        }

    def capture(self, region):
        return Image.new("RGB", (region["width"], region["height"]))

    def click(self, x, y, button, count):
        self.events.append(("click", x, y, button, count))

    def scroll(self, x, y, steps):
        self.events.append(("scroll", x, y, steps))

    def key(self, keys):
        self.events.append(("key", list(keys)))

    def type_text(self, text):
        self.events.append(("text", text))

    def launch(self, app):
        self.events.append(("launch", app))


def browser(app, origin=ORIGIN):
    return TestClient(
        app, base_url=origin, headers={"Origin": origin}, client=("127.0.0.1", 49000)
    )


def instance(public_origin=None):
    desktop = Desktop()
    settings = Settings(password=PASSWORD, frame_ttl=30, lease_ttl=90, session_ttl=3600)
    app = create_app(
        settings,
        adapter=desktop,
        clock=lambda: desktop.now,
        public_origin=public_origin,
    )
    return app, desktop


@pytest.fixture
def bridge():
    app, desktop = instance()
    with browser(app) as client:
        yield client, desktop


def login(client):
    response = client.post("/api/login", json={"password": PASSWORD}).raise_for_status()
    client.headers["X-CSRF-Token"] = response.json()["csrf"]
    return response


def snapshot(client, **params):
    return (
        client.post("/api/screen", json={"mode": "auto", **params})
        .raise_for_status()
        .json()
    )


@pytest.fixture
def controlled(bridge):
    client, desktop = bridge
    login(client)
    client.post("/api/control/acquire", json={}).raise_for_status()
    return client, desktop, snapshot(client)


def action(frame, kind="click", **fields):
    return dict(frame_id=frame["frame_id"], action_id=str(uuid4()), type=kind, **fields)


def test_authentication_origin_and_csrf(bridge):
    client, desktop = bridge
    for route in ("status", "logs"):
        assert client.get(f"/api/{route}").status_code == 401
    for route in ("screen", "action", "control/acquire", "control/stop"):
        assert client.post(f"/api/{route}", json={}).status_code == 401

    wrong = secrets.token_urlsafe(32)
    denied = client.post("/api/login", json={"password": wrong})
    assert denied.status_code == 401 and wrong not in denied.text
    del client.headers["Origin"]
    assert client.post("/api/login", json={"password": PASSWORD}).status_code == 403
    client.headers["Origin"] = ORIGIN
    login(client)
    acquire = "/api/control/acquire"
    assert (
        client.post(
            acquire, json={}, headers={"Origin": "https://other.test"}
        ).status_code
        == 403
    )
    assert (
        client.post(acquire, json={}, headers={"X-CSRF-Token": "bad"}).status_code
        == 403
    )
    del client.headers["X-CSRF-Token"]
    assert client.post(acquire, json={}).status_code == 403
    assert not desktop.events


def test_exclusive_lease_and_emergency_stop(controlled):
    owner, desktop, frame = controlled
    move = action(frame, x=100, y=100)
    with browser(owner.app) as other:
        login(other)
        assert other.post("/api/control/acquire", json={}).status_code == 423
        assert other.post("/api/screen", json={"mode": "auto"}).status_code == 423
        assert other.post("/api/action", json=move).status_code == 423
        assert other.post("/api/control/release", json={}).status_code == 423
        other.post("/api/control/stop", json={}).raise_for_status()
        assert owner.post("/api/action", json=move).status_code == 423
    owner.post("/api/control/acquire", json={}).raise_for_status()
    assert owner.post("/api/action", json=move).status_code == 409
    owner.post("/api/control/release", json={}).raise_for_status()
    assert owner.post("/api/screen", json={"mode": "auto"}).status_code == 423
    assert not desktop.events


def test_expiry_and_layout_changes(controlled):
    client, desktop, frame = controlled
    click = action(frame, x=10, y=20)
    desktop.now += 31
    assert client.post("/api/action", json=click).status_code == 409
    new = snapshot(client)
    desktop.dpi = 144
    assert client.post("/api/action", json=action(new, x=10, y=20)).status_code == 409
    desktop.now += 91
    assert client.post("/api/action", json=click).status_code == 423
    desktop.now += 3601
    assert client.get("/api/status").status_code == 401
    assert not desktop.events


def test_scaled_click_replay_and_crop(controlled):
    client, desktop, full = controlled
    assert (full["width"], full["height"]) == (1600, 450)
    assert full["screen"] == full["region"] == desktop.device()["screen"]
    click = action(full, x=200, y=100, count=2)
    client.post("/api/action", json=click).raise_for_status()
    assert client.post("/api/action", json=click).status_code == 409
    region = {"x": -400, "y": 300, "width": 320, "height": 160}
    crop = snapshot(client, mode="raw", region=region)
    assert crop["region"] == region
    assert crop["mime_type"] == "image/png" and "image" not in crop
    assert (
        client.get(crop["image_url"]).raise_for_status().content.startswith(b"\x89PNG")
    )
    assert client.post("/api/action", json=action(full, x=1, y=1)).status_code == 409
    scroll = action(crop, "scroll", x=319, y=159, steps=-3)
    client.post("/api/action", json=scroll).raise_for_status()
    assert desktop.events == [
        ("click", -1199, 201, "left", 2),
        ("scroll", -81, 459, -3),
    ]


def test_only_explicit_valid_actions_and_no_text_in_logs(controlled):
    client, desktop, frame = controlled
    private = secrets.token_urlsafe(24)
    for invalid in (
        action(frame, x=-1, y=0),
        action(frame, x=frame["width"], y=0),
        action(frame, x=0, y=frame["height"]),
        action(frame, x=0.5, y=0),
        action(frame, x=True, y=0),
        action(frame, "key", keys=["unknown"]),
        action(frame, "launch", app="cmd.exe"),
        action(frame, "launch", app="calculator", args=private),
        action(frame, "shell", command=private),
    ):
        response = client.post("/api/action", json=invalid)
        assert response.status_code == 422 and private not in response.text
    for valid in (
        action(frame, "launch", app="calculator"),
        action(frame, "key", keys=["ctrl", "a"]),
        action(frame, "text", text=private),
    ):
        response = client.post("/api/action", json=valid).raise_for_status()
        assert private not in response.text
    assert desktop.events == [
        ("launch", "calculator"),
        ("key", ["ctrl", "a"]),
        ("text", private),
    ]
    logs = client.get("/api/logs").raise_for_status().text
    assert private not in logs and PASSWORD not in logs
    assert client.headers["X-CSRF-Token"] not in logs


def test_logout_revokes_saved_cookie(controlled):
    client, _, _ = controlled
    old_cookies = dict(client.cookies)
    assert old_cookies
    client.post("/api/logout", json={}).raise_for_status()
    client.cookies.update(old_cookies)
    assert client.get("/api/status").status_code == 401


def test_local_only_rejects_untrusted_host_and_proxy_headers(bridge):
    client, _ = bridge
    login(client)
    for headers in (
        {"Host": "other.test"},
        {"CF-Connecting-IP": "192.0.2.1"},
        {"X-Forwarded-For": "192.0.2.1"},
        {"Forwarded": "for=192.0.2.1"},
    ):
        assert client.get("/api/status", headers=headers).status_code == 403
    with browser(client.app, REMOTE) as remote:
        remote.headers["X-Forwarded-Proto"] = "https"
        assert remote.post("/api/login", json={"password": PASSWORD}).status_code == 403


def test_https_only_remote_cookie_and_origin_isolation():
    app, _ = instance(public_origin=REMOTE)
    with browser(app, REMOTE) as remote, browser(app) as local:
        for proto in ("", "http"):
            remote.headers["X-Forwarded-Proto"] = proto
            assert (
                remote.post("/api/login", json={"password": PASSWORD}).status_code
                == 403
            )
        remote.headers["X-Forwarded-Proto"] = "https"
        assert remote.get("/api/status").status_code == 401
        response = login(remote)
        cookie = response.headers["set-cookie"]
        assert cookie.startswith("__Host-dotbridge=")
        flags = set(cookie.lower().split("; ")[1:])
        assert {"httponly", "secure", "path=/", "samesite=strict"} <= flags
        assert "domain=" not in cookie.lower()
        assert (
            remote.get("/api/status").raise_for_status().headers["cache-control"]
            == "no-store"
        )
        local.cookies.set("dotbridge", remote.cookies["__Host-dotbridge"])
        assert local.get("/api/status").status_code == 401


def test_login_rate_limit_resets(bridge):
    client, desktop = bridge
    for _ in range(8):
        assert client.post("/api/login", json={"password": ""}).status_code == 401
    assert client.post("/api/login", json={"password": PASSWORD}).status_code == 429
    desktop.now += 61
    login(client)


def test_partial_dispatch_is_never_retried(controlled, monkeypatch):
    client, desktop, frame = controlled
    private = secrets.token_urlsafe(24)

    def interrupted(text):
        desktop.events.append(("partial", text[0]))
        raise OSError(text)

    monkeypatch.setattr(desktop, "type_text", interrupted)
    request = action(frame, "text", text=private)
    response = client.post("/api/action", json=request)
    assert response.status_code == 503 and private not in response.text
    assert private not in client.get("/api/logs").raise_for_status().text
    request["frame_id"] = snapshot(client)["frame_id"]
    retry = client.post("/api/action", json=request)
    assert retry.status_code == 409 and retry.json()["detail"] == "duplicate_action"
    assert desktop.events == [("partial", private[0])]


def test_action_id_survives_owner_change(controlled):
    client, desktop, frame = controlled
    request = action(frame, "launch", app="calculator")
    client.post("/api/action", json=request).raise_for_status()
    client.post("/api/logout", json={}).raise_for_status()
    with browser(client.app) as other:
        login(other)
        other.post("/api/control/acquire", json={}).raise_for_status()
        request["frame_id"] = snapshot(other)["frame_id"]
        retry = other.post("/api/action", json=request)
        assert retry.status_code == 409 and retry.json()["detail"] == "duplicate_action"
    assert desktop.events == [("launch", "calculator")]
