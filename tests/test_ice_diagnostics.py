"""No desktop, credentials, or external ICE services are used in these tests."""

import json
import secrets

import pytest
from test_api import PASSWORD, Desktop, browser, login

from app.core.config import Settings
from app.core.ice_trace import IceTrace, relay_families, summary
from app.core.stream import LiveStream
from app.main import create_app


def configured(**more):
    return Settings(
        password=PASSWORD,
        port=8765,
        turn_url="turn:example.test:3478?transport=udp",
        turn_tcp_url="turn:example.test:3478?transport=tcp",
        turn_tls_url="turns:example.test:5349?transport=tcp",
        turn_user="private-name",
        turn_credential="private-secret",
        **more,
    )


def test_candidates_are_counts_only():
    first = "a=candidate:0 1 udp 100 203.0.113.4 25001 typ relay raddr 192.168.0.1 rport 1436"
    second = "a=candidate:1 1 udp 200 2001:db8::1 28102 typ relay"
    third = "a=candidate:2 1 udp 300 secret.local 43590 typ host"
    sdp = f"{first}\r\n{second}\r\n{third}\r\na=ice-pwd:secret\r\na=candidate:bad 1 udp 0 secret 9 typ other"
    assert relay_families(first) == {4}
    assert relay_families(second) == {6}
    assert relay_families(sdp) == {4, 6}
    assert summary(sdp) == "host=1 srflx=0 prflx=0 relay=2 IPv4=1 IPv6=1 mDNS=1 udp=3"
    trace = IceTrace()
    for _ in range(100):
        trace.add("候选", summary(sdp), once=True)
    assert len(trace.events) == 1
    for _ in range(90):
        trace.add("测试")
    assert len(trace.events) == 64
    assert "secret" not in json.dumps(trace.payload())


@pytest.mark.parametrize(
    "protocol,expected",
    [
        ("udp", "turn:example.test:3478?transport=udp"),
        ("tcp", "turn:example.test:3478?transport=tcp"),
        ("tls", "turns:example.test:5349?transport=tcp"),
    ],
)
def test_single_transport_is_selected(protocol, expected):
    for policy in ("relay", "all"):
        config = configured(ice_policy=policy)
        servers, actual = config.ice_plan("relay", protocol)
        assert actual == "relay"
        assert [item["urls"] for item in servers] == [expected]


def test_refuse_mislabeled_transport():
    with pytest.raises(ValueError):
        Settings(
            password=PASSWORD,
            turn_user="user",
            turn_credential="secret",
            turn_tls_url="turn:host.test:5349?transport=tcp",
        )
    with pytest.raises(ValueError):
        configured(turn_expires_at=1).ice_plan("relay", "tcp")


def test_diagnostics_and_reservation_require_active_owner(monkeypatch):
    async def fake_prepare(stream):
        stream.reservation = secrets.token_urlsafe(16)
        return {"reservation": stream.reservation}

    monkeypatch.setattr(LiveStream, "prepare", fake_prepare)
    app = create_app(configured(), adapter=Desktop())
    with browser(app) as client:
        endpoint = "/api/live/diagnostics"
        prep = "/api/live/prepare"
        cancel = "/api/live/cancel"
        body = {"transport": "tcp"}
        assert client.get(endpoint).status_code == 401
        assert client.post(prep, json=body).status_code == 401
        login(client)
        assert client.get(endpoint).status_code == 423
        assert client.post(prep, json=body).status_code == 423
        client.post("/api/control/acquire", json={}).raise_for_status()
        assert client.get(endpoint).json()["events"] == []
        assert (
            client.post(prep, json=body, headers={"X-CSRF-Token": "wrong"}).status_code
            == 403
        )
        assert (
            client.post(prep, json={"transport": "turn:other.test"}).status_code == 422
        )
        assert (
            client.post(prep, json={**body, "url": "turn:other.test"}).status_code
            == 422
        )
        cfg = client.post("/api/live/config", json={}).json()
        assert cfg["turnTransports"] == ["udp", "tcp", "tls"] and cfg["prepareRelay"]
        reservation = client.post(prep, json=body).raise_for_status().json()
        trace = client.get(endpoint).raise_for_status()
        assert trace.headers["cache-control"] == "no-store"
        assert "TCP" in trace.text
        assert all(
            v not in trace.text
            for v in ("private-", "example.test", reservation["reservation"])
        )
        with browser(app) as other:
            login(other)
            assert other.get(endpoint).status_code == 423
            assert other.post(cancel, json=reservation).status_code == 423
        model = {
            **reservation,
            "route": "relay",
            "transport": "tls",
            "sdp": "private-sdp",
        }
        assert client.post("/api/live/offer", json=model).status_code == 409
        assert (
            client.post(
                "/api/live/offer", json={**model, "route": "direct"}
            ).status_code
            == 422
        )
        client.post(cancel, json=reservation).raise_for_status()
        assert (
            client.post(
                "/api/live/offer", json={**model, "transport": "tcp"}
            ).status_code
            == 409
        )
        client.post("/api/control/release", json={}).raise_for_status()
        client.post("/api/control/acquire", json={}).raise_for_status()
        assert client.get(endpoint).json()["events"] == []
