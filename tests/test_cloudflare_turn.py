"""Exercise Cloudflare integration without sending any network requests."""

import json
from io import BytesIO
from unittest.mock import Mock
from urllib.error import HTTPError

import pytest
from test_api import PASSWORD, Desktop, browser, login

from app.core import cloudflare_turn as cf
from app.core.config import Settings
from app.main import create_app

KEY = "a1" * 16
SECRET = "k1-test-secret-only"
RESPONSE = {
    "iceServers": [
        {"urls": ["stun:stun.cloudflare.com:3478"]},
        {
            "urls": [
                "turn:turn.cloudflare.com:3478?transport=udp",
                "turn:turn.cloudflare.com:3478?transport=tcp",
                "turn:turn.cloudflare.com:80?transport=tcp",
                "turns:turn.cloudflare.com:5349?transport=tcp",
                "turns:turn.cloudflare.com:443?transport=tcp",
                "turn:untrusted.invalid:3478",
            ],
            "username": "short-user",
            "credential": "short-password",
            "extra": "hidden",
        },
    ]
}


def settings(**extra):
    return Settings(
        password=PASSWORD,
        port=8765,
        cf_turn_key_id=KEY,
        cf_turn_key_api_token=SECRET,
        **extra,
    )


@pytest.fixture
def opener(monkeypatch):
    def post(request, timeout):
        assert timeout <= 8
        assert request.get_header("User-agent") == "DotBridge/6.0"
        assert (
            request.full_url
            == f"https://rtc.live.cloudflare.com/v1/turn/keys/{KEY}/credentials/generate-ice-servers"
        )
        assert request.get_header("Authorization") == "Bearer " + SECRET
        assert "Authorization" not in request.headers
        assert json.loads(request.data) == {"ttl": 3900}
        response = BytesIO(json.dumps(RESPONSE).encode())
        response.status = 201
        return response

    fake = Mock()
    fake.open.side_effect = post
    monkeypatch.setattr(cf, "build_opener", lambda *_: fake)
    return fake


def test_server_key_is_distinct_from_client_credentials(opener):
    config = settings()
    assert KEY not in repr(config) and SECRET not in repr(config)
    assert all("credential" not in s for s in config.ice_servers())
    issued = cf.resolve_turn(config)
    assert not issued.cf_turn_key_api_token and not issued.cf_turn_key_id
    assert (
        issued.turn_user == "short-user" and issued.turn_credential == "short-password"
    )
    assert issued.turn_tls_url == "turns:turn.cloudflare.com:5349?transport=tcp"
    assert issued.turn_tcp_url == "turn:turn.cloudflare.com:80?transport=tcp"
    assert set(issued.turn_endpoints()) == {"udp", "tcp", "tls"}
    assert (
        cf._NoRedirect().redirect_request(
            None, None, 302, None, None, "https://other.invalid"
        )
        is None
    )


def test_authorized_lease_caches_only_issued_credentials(opener):
    app = create_app(settings(), adapter=Desktop())
    with browser(app) as client:
        endpoint = "/api/live/config"
        assert client.post(endpoint, json={}).status_code == 401
        login(client)
        assert client.post(endpoint, json={}).status_code == 423
        opener.open.assert_not_called()
        for calls in (1, 2):
            client.post("/api/control/acquire", json={}).raise_for_status()
            for _ in range(2):
                response = client.post(endpoint, json={}).raise_for_status()
                assert response.json()["turnTransports"] == ["udp", "tcp", "tls"]
                assert not response.json()["turnError"]
                assert "short-password" in response.text
                assert not any(
                    secret in response.text
                    for secret in (SECRET, KEY, "hidden", "untrusted.invalid")
                )
                assert response.headers["cache-control"] == "no-store"
            assert opener.open.call_count == calls
            client.post("/api/control/release", json={}).raise_for_status()


def test_failed_exchange_never_reverts_to_old_trial(opener):
    opener.open.side_effect = HTTPError(
        "https://example.invalid", 403, SECRET, {}, None
    )
    app = create_app(
        settings(
            ice_policy="relay",
            turn_url="turn:old.invalid:3478",
            turn_user="old-user",
            turn_credential="old-password",
        ),
        adapter=Desktop(),
    )
    with browser(app) as client:
        login(client)
        client.post("/api/control/acquire", json={}).raise_for_status()
        result = client.post("/api/live/config", json={}).raise_for_status()
        assert result.json()["turnError"] == "cf_turn_auth"
        assert result.json()["turnTransports"] == []
        assert "old-" not in result.text and SECRET not in result.text
        assert (
            client.post("/api/live/prepare", json={"transport": "tcp"}).status_code
            == 409
        )


@pytest.mark.parametrize(
    "raw",
    [
        b"not json",
        b'{"iceServers":{}}',
        b'{"iceServers":[{"urls":"turn:bad.invalid","username":"u","credential":"t"}]}',
    ],
)
def test_invalid_reply_rejected(opener, raw):
    response = BytesIO(raw)
    response.status = 200
    opener.open.side_effect = None
    opener.open.return_value = response
    with pytest.raises(cf.TurnIssueError, match="cf_turn_invalid_response"):
        cf.resolve_turn(settings())


def test_incomplete_key_is_rejected():
    with pytest.raises(ValueError):
        Settings(password=PASSWORD, cf_turn_key_id=KEY)
    with pytest.raises(ValueError):
        Settings(password=PASSWORD, cf_turn_key_api_token=SECRET)
