"""V6 defaults, including paths that must not fall back to V4 input."""

import json
import struct
from io import BytesIO

import pytest
from PIL import Image
from test_api import PASSWORD, Desktop, action, browser, login
from test_execute import CLICK, execute

from app.core.config import Settings
from app.core.stream import CaptureWorker, encode
from app.main import create_app


@pytest.fixture
def isolated():
    settings = Settings(
        password=PASSWORD,
        port=8765,
        turn_url="turn:127.0.0.1:43000",
        turn_user="test",
        turn_credential="temporary",
        ice_policy="relay",
    )
    desktop = Desktop()
    app = create_app(settings, adapter=desktop)
    with browser(app) as tab:
        yield tab, desktop


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("live/config", {}),
        ("live/offer", {"sdp": "not-sdp"}),
        ("tree", {"frame_id": "missing"}),
    ],
)
def test_live_authorization(isolated, path, body):
    tab, desktop = isolated
    path = "/api/" + path
    assert tab.post(path, json=body).status_code == 401
    login(tab)
    assert tab.post(path, json=body).status_code == 423
    tab.post("/api/control/acquire", json={}).raise_for_status()
    for headers in ({"X-CSRF-Token": "bad"}, {"Origin": "https://not-this.test"}):
        assert tab.post(path, json=body, headers=headers).status_code == 403
    with browser(tab.app) as other:
        login(other)
        assert other.post(path, json=body).status_code == 423
    response = tab.post(path, json=body)
    if path.endswith("config"):
        assert response.json()["iceTransportPolicy"] == "relay"
        assert response.json()["iceServers"][0]["credential"] == "temporary"
        assert response.headers["cache-control"] == "no-store"
    elif path.endswith("offer"):
        assert response.status_code == 422
        assert "not-sdp" not in response.text
    else:
        assert response.status_code == 409
    assert not desktop.events


def test_hd_cannot_authorize_input(isolated):
    tab, desktop = isolated
    login(tab)
    tab.post("/api/control/acquire", json={}).raise_for_status()
    assert tab.post("/api/screen", json={}).status_code == 409
    details = (
        tab.post(
            "/api/observe", json={"region": {"x": 0, "y": 0, "width": 8, "height": 8}}
        )
        .raise_for_status()
        .json()
    )
    assert tab.get(details["image_url"]).status_code == 200
    assert tab.post("/api/execute", json=execute(details, CLICK)).status_code == 409
    assert tab.post("/api/action", json=action(details, x=1, y=1)).status_code == 409
    tab.post("/api/control/stop", json={}).raise_for_status()
    assert tab.get(details["image_url"]).status_code == 423
    assert not desktop.events


def test_binary_regions_and_cursor():
    raw = encode(
        {"regions": []},
        [(2, 3, Image.new("RGB", (10, 8), "red"))],
        {
            "visible": True,
            "x": 2,
            "y": 0,
            "hot_x": 0,
            "hot_y": 0,
            "shape": Image.new("RGBA", (7, 6), (1, 2, 3, 4)),
        },
    )
    start = 4 + struct.unpack("!I", raw[:4])[0]
    header = json.loads(raw[4:start])
    x, y, w, h, size = header["regions"][0]
    assert (x, y, w, h) == (2, 3, 10, 8)
    assert len(raw) == start + size + header["pointer"]["size"]
    assert Image.open(BytesIO(raw[start : start + size])).getpixel((0, 0)) == (
        255,
        0,
        0,
    )
    assert Image.open(BytesIO(raw[start + size :])).getpixel((0, 0)) == (1, 2, 3, 4)


def test_reopened_capture_refuses_partial_baseline():
    class Adapter(Desktop):
        def focus(self):
            return (1, 2, 3)

    class Partial:
        def __init__(self, device):
            self.closed = False

        def poll(self, timeout_ms):
            return [(1, 2, Image.new("RGB", (4, 4)))], None

        def close(self):
            self.closed = True

    worker = CaptureWorker(Adapter(), Partial)
    with pytest.raises(RuntimeError):
        worker.poll(True)
    source = worker.source
    with pytest.raises(RuntimeError):
        worker.poll(True)
    assert source.closed
    worker.close()


@pytest.mark.parametrize(
    "params",
    [
        {"ice_policy": "relay"},
        {"ice_policy": "other"},
        {"turn_url": "turn:example.test"},
        {"stun_url": "https://example.test"},
    ],
)
def test_invalid_ice_fails_closed(params):
    with pytest.raises(ValueError):
        Settings(password=PASSWORD, **params)


def test_direct_first_and_expiring_turn(monkeypatch):
    settings = Settings(
        password=PASSWORD,
        stun_url="stun:stun.example.test:3478",
        turn_url="turn:relay.example.test:3478?transport=udp",
        turn_user="evaluation",
        turn_credential="temporary",
        turn_expires_at=900,
    )
    monkeypatch.setattr("app.core.config.time.time", lambda: 899)
    direct = [{"urls": settings.stun_url}]
    assert settings.ice_plan("host") == ([], "all")
    assert settings.ice_plan("direct") == (direct, "all")
    servers, policy = settings.ice_plan("relay")
    assert (
        policy == "relay"
        and len(servers) == 1
        and servers[0]["urls"] == settings.turn_url
    )
    assert settings.ice_plan("auto") == (direct + servers, "all")
    monkeypatch.setattr("app.core.config.time.time", lambda: 900)
    assert settings.ice_servers() == direct
    with pytest.raises(ValueError, match="turn_unavailable"):
        settings.ice_plan("relay")


def test_forced_relay_cannot_be_downgraded():
    settings = Settings(
        password=PASSWORD,
        ice_policy="relay",
        stun_url="stun:stun.example.test:3478",
        turn_url="turn:relay.example.test:3478",
        turn_user="test",
        turn_credential="temporary",
    )
    for mode in ("auto", "direct", "host", "relay"):
        servers, policy = settings.ice_plan(mode)
        assert policy == "relay" and [s["urls"] for s in servers] == [settings.turn_url]
