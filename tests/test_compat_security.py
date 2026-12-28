"""In-memory compatibility stream tests. No external relay or real Windows input."""

import json
import struct
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from starlette.websockets import WebSocketDisconnect
from test_api import ORIGIN, PASSWORD, REMOTE, browser, login
from test_execute import CLICK, FocusedDesktop, execute

from app.core import compat
from app.core.config import Settings
from app.main import create_app

CONNECT = "/api/live/connect"
POLL = "/api/live/poll"
WS = ORIGIN.replace("http:", "ws:") + "/api/live/ws"
WSS = REMOTE.replace("https:", "wss:") + "/api/live/ws"
LEASE = 30


@pytest.fixture
def lab():
    desktop = FocusedDesktop()
    desktop.capturing = threading.Event()

    class Capture:
        def __init__(self, device):
            self.first = True
            self.screen = device["screen"]
            desktop.capturing.set()

        def poll(self, timeout_ms):
            if self.first:
                self.first = False
                return [(0, 0, desktop.capture(self.screen))], None
            time.sleep(timeout_ms / 1000)
            return [], None

        def close(self):
            desktop.capturing.clear()

    settings = Settings(password=PASSWORD, port=8765, lease_ttl=LEASE)
    app = create_app(
        settings,
        adapter=desktop,
        clock=lambda: desktop.now,
        capture_factory=Capture,
        public_origin=REMOTE,
    )
    return app, desktop


def acquire(tab):
    login(tab)
    tab.post("/api/control/acquire", json={}).raise_for_status()


def connect(tab, transport):
    data = tab.post(CONNECT, json={"transport": transport}).raise_for_status().json()
    assert data["session_id"] and bool(data.get("ticket")) == (transport == "ws")
    return data


def packets(response):
    response.raise_for_status()
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["content-type"] == "application/octet-stream"
    stream = response.content
    assert stream
    while stream:
        length = struct.unpack_from("!I", stream)[0]
        assert 0 < length <= len(stream) - 4
        yield stream[4 : 4 + length]
        stream = stream[4 + length :]


def frame_header(packet):
    if packet[0] == 0:
        assert "sample" in json.loads(packet[1:])
        return None
    # Only the initial chunk of this plain, static test image carries metadata.
    assert packet[0] in (4, 5, 6, 7)
    if packet[0] & 1:
        length = struct.unpack_from("!I", packet, 1)[0]
        metadata = json.loads(packet[5 : 5 + length])
        assert packet[5 + length :].startswith(b"\x89PNG")
        assert metadata["base_frame_id"] is None
        return metadata
    return None


def first_http(tab, sid):
    for ping in range(1, 6):
        response = tab.post(POLL, json={"session_id": sid, "ping": ping})
        for packet in packets(response):
            if header := frame_header(packet):
                assert header["session_id"] == sid
                return header
    pytest.fail("No binary baseline from HTTP")


def first_ws(socket, link):
    socket.send_text("ticket:" + link["ticket"])
    socket.send_text("ping:1")
    header = None
    pong = complete = False
    for _ in range(12):
        packet = socket.receive_bytes()
        header = frame_header(packet) or header
        if packet[0] == 0:
            pong = json.loads(packet[1:])["pong"] == "1"
        if packet[0] & 2:
            complete = True
        if header and complete and pong:
            assert header["session_id"] == link["session_id"]
            return header
    pytest.fail("No binary baseline from WebSocket")


@pytest.mark.parametrize(
    ("path", "body"),
    [
        (CONNECT, {"transport": "ws"}),
        (CONNECT, {"transport": "http"}),
        (POLL, {"session_id": "missing", "ping": 1}),
    ],
)
def test_compat_http_boundary(lab, path, body):
    app, desktop = lab
    with browser(app) as tab:
        assert tab.post(path, json=body).status_code == 401
        login(tab)
        assert tab.post(path, json=body).status_code == 423
        tab.post("/api/control/acquire", json={}).raise_for_status()
        for headers in ({"X-CSRF-Token": "bad"}, {"Origin": "https://elsewhere.test"}):
            assert tab.post(path, json=body, headers=headers).status_code == 403
        assert tab.post(path, json={**body, "actions": [CLICK]}).status_code == 422
        assert not desktop.events and not desktop.capturing.is_set()


def test_http_authorizes_only_current_acknowledged_version(lab):
    app, desktop = lab
    with browser(app) as tab:
        acquire(tab)
        sid = connect(tab, "http")["session_id"]
        header = first_http(tab, sid)
        cmd = execute(header, CLICK, refresh=False)
        assert tab.post("/api/execute", json=cmd).status_code == 409
        body = {"session_id": sid, "ping": 42, "ack": header["frame_id"]}
        assert list(packets(tab.post(POLL, json=body)))
        assert (
            tab.post("/api/execute", json=cmd).raise_for_status().json()["status"]
            == "sent"
        )
        assert tab.post("/api/execute", json=cmd).status_code == 409
        replacement = connect(tab, "http")["session_id"]
        assert replacement != sid
        assert tab.post(POLL, json=body).status_code == 409
        assert tab.post("/api/execute", json=execute(header, CLICK)).status_code == 409
        assert first_http(tab, replacement)["frame_id"] != header["frame_id"]
        assert len(desktop.events) == 1


def test_http_polling_does_not_renew_or_survive_a_lease(lab):
    app, desktop = lab
    with browser(app) as tab:
        acquire(tab)
        desktop.now += LEASE - 2
        sid = connect(tab, "http")["session_id"]
        header = first_http(tab, sid)
        body = {"session_id": sid, "ping": 50, "ack": header["frame_id"]}
        assert list(packets(tab.post(POLL, json=body)))
        desktop.now += 3
        assert tab.post(POLL, json=body).status_code == 423
        tab.post("/api/control/acquire", json={}).raise_for_status()
        assert tab.post(POLL, json=body).status_code == 409
        assert not desktop.events


def test_other_session_can_stop_but_neither_poll_nor_inherit_pixels(lab):
    app, desktop = lab
    with browser(app) as tab:
        acquire(tab)
        sid = connect(tab, "http")["session_id"]
        frame = first_http(tab, sid)
        tab.cookies.clear()
        login(tab)
        body = {"session_id": sid, "ping": 50, "ack": frame["frame_id"]}
        assert tab.post(POLL, json=body).status_code == 423
        assert tab.post(CONNECT, json={"transport": "ws"}).status_code == 423
        tab.post("/api/control/stop", json={}).raise_for_status()
        tab.post("/api/control/acquire", json={}).raise_for_status()
        assert tab.post(POLL, json=body).status_code == 409
        assert tab.post("/api/execute", json=execute(frame, CLICK)).status_code == 409
        assert not desktop.events


def test_waiting_poll_does_not_block_stop_or_return_after_revocation(lab, monkeypatch):
    app, desktop = lab
    entered = threading.Event()
    original = compat.PollStream.poll

    async def observe_poll(stream, body):
        if body.ping == 99:
            entered.set()
        return await original(stream, body)

    monkeypatch.setattr(compat.PollStream, "poll", observe_poll)
    monkeypatch.setattr(compat, "POLL_WAIT", 5)
    with browser(app) as tab, ThreadPoolExecutor(1) as pool:
        acquire(tab)
        sid = connect(tab, "http")["session_id"]
        frame = first_http(tab, sid)
        body = {"session_id": sid, "ping": 99, "ack": frame["frame_id"]}
        # The first acknowledgment is confirmed without waiting for new pixels.
        assert list(packets(tab.post(POLL, json={**body, "ping": 98})))
        pending = pool.submit(tab.post, POLL, json=body)
        assert entered.wait(2)
        duplicate = tab.post(POLL, json={**body, "ping": 100})
        assert (
            duplicate.status_code == 409 and duplicate.json()["detail"] == "in_progress"
        )
        tab.post("/api/control/stop", json={}).raise_for_status()
        stopped = pending.result(timeout=2)
        assert stopped.status_code in (409, 423)
        assert stopped.headers["content-type"].startswith("application/json")
        assert not desktop.events


def test_changing_transport_revokes_previous_ticket_and_session(lab):
    app, desktop = lab
    with browser(app) as tab:
        acquire(tab)
        stale = connect(tab, "ws")
        sid = connect(tab, "http")["session_id"]
        with pytest.raises(WebSocketDisconnect), tab.websocket_connect(WS) as ws:
            ws.send_text("ticket:" + stale["ticket"])
            ws.receive_bytes()
        frame = first_http(tab, sid)
        new = connect(tab, "ws")
        with tab.websocket_connect(WS) as ws:
            current = first_ws(ws, new)
            assert current["frame_id"] != frame["frame_id"]
            assert (
                tab.post(POLL, json={"session_id": sid, "ping": 2}).status_code == 409
            )
            assert (
                tab.post("/api/execute", json=execute(frame, CLICK)).status_code == 409
            )
        assert not desktop.events


@pytest.mark.parametrize(
    "headers",
    [
        {"Host": "other.test"},
        {"Origin": "https://other.test"},
        {"Origin": "null"},
        {"CF-Connecting-IP": "192.0.2.42"},
        {"CF-Ray": "example"},
        {"X-Forwarded-For": "192.0.2.42"},
        {"Forwarded": "for=192.0.2.42"},
    ],
)
def test_websocket_rejects_foreign_origin_or_disguised_proxy(lab, headers):
    app, desktop = lab
    with browser(app) as tab:
        acquire(tab)
        connect(tab, "ws")
        with (
            pytest.raises(WebSocketDisconnect),
            tab.websocket_connect(WS, headers=headers),
        ):
            pytest.fail("Untrusted WebSocket upgrade accepted")
        assert not desktop.capturing.is_set()


def test_wss_requires_https_forwarding_and_cookie_from_matching_origin(lab):
    app, desktop = lab
    with browser(app, REMOTE) as tab:
        tab.headers["X-Forwarded-Proto"] = "https"
        acquire(tab)
        link = connect(tab, "ws")
        del tab.headers["X-CSRF-Token"]  # Real browser upgrades cannot add this header.
        for headers in ({"X-Forwarded-Proto": "http"}, {"Origin": ORIGIN}):
            with (
                pytest.raises(WebSocketDisconnect),
                tab.websocket_connect(WSS, headers=headers),
            ):
                pytest.fail("Missing HTTPS forwarding or wrong origin")
        with tab.websocket_connect(WSS) as socket:
            first_ws(socket, link)
        assert not desktop.events


def test_ws_rejects_missing_login_control_or_origin(lab):
    app, _ = lab
    with browser(app) as tab:
        with pytest.raises(WebSocketDisconnect), tab.websocket_connect(WS):
            pytest.fail("Unauthenticated WebSocket accepted")
        login(tab)
        with pytest.raises(WebSocketDisconnect), tab.websocket_connect(WS):
            pytest.fail("No lease")
        tab.post("/api/control/acquire", json={}).raise_for_status()
        connect(tab, "ws")
        del tab.headers["Origin"]
        with pytest.raises(WebSocketDisconnect), tab.websocket_connect(WS):
            pytest.fail("Missing origin")


def test_ticket_is_single_use_owner_bound_and_not_logged(lab):
    app, desktop = lab
    with browser(app) as tab:
        acquire(tab)
        owner_cookie = dict(tab.cookies)
        owner_csrf = tab.headers["X-CSRF-Token"]
        link = connect(tab, "ws")
        tab.cookies.clear()
        login(tab)
        with pytest.raises(WebSocketDisconnect), tab.websocket_connect(WS):
            pytest.fail("Another session cannot attach to the owner's stream")
        tab.cookies.clear()
        tab.cookies.update(owner_cookie)
        tab.headers["X-CSRF-Token"] = owner_csrf
        # Both upgrades are already accepted when the first socket consumes
        # the ticket. Its use must still be atomic across both handshakes.
        with tab.websocket_connect(WS) as live, tab.websocket_connect(WS) as second:
            first_ws(live, link)
            second.send_text("ticket:" + link["ticket"])
            with pytest.raises(WebSocketDisconnect):
                second.receive_bytes()
            live.send_text("ping:44")
            assert json.loads(live.receive_bytes()[1:])["pong"] == "44"
        for path in ("/api/logs", "/api/live/diagnostics"):
            text = tab.get(path).raise_for_status().text
            assert link["ticket"] not in text and owner_csrf not in text
        assert not desktop.events


def test_ws_rechecks_ownership_after_the_upgrade(lab):
    app, desktop = lab
    with browser(app) as tab:
        acquire(tab)
        link = connect(tab, "ws")
        with tab.websocket_connect(WS) as pending:
            tab.post("/api/control/release", json={}).raise_for_status()
            tab.post("/api/control/acquire", json={}).raise_for_status()
            fresh = connect(tab, "ws")
            pending.send_text("ticket:" + link["ticket"])
            with pytest.raises(WebSocketDisconnect):
                pending.receive_bytes()
        assert not desktop.capturing.is_set()
        with tab.websocket_connect(WS) as socket:
            first_ws(socket, fresh)
        assert not desktop.events


@pytest.mark.parametrize("message", ["ping:1", "ticket:invalid", b"ticket:invalid"])
def test_ws_does_not_send_pixels_before_ticket(lab, message):
    app, desktop = lab
    with browser(app) as tab:
        acquire(tab)
        connect(tab, "ws")
        with tab.websocket_connect(WS) as socket:
            if isinstance(message, bytes):
                socket.send_bytes(message)
            else:
                socket.send_text(message)
            with pytest.raises(WebSocketDisconnect):
                socket.receive_bytes()
        assert not desktop.events and not desktop.capturing.is_set()


@pytest.mark.parametrize("binary", [True, False])
def test_ws_allows_no_desktop_input(lab, binary):
    app, desktop = lab
    with browser(app) as tab:
        acquire(tab)
        link = connect(tab, "ws")
        with tab.websocket_connect(WS) as socket:
            frame = first_ws(socket, link)
            command = execute(frame, CLICK)
            if binary:
                socket.send_bytes(json.dumps(command).encode())
            else:
                socket.send_json(command)
            with pytest.raises(WebSocketDisconnect):
                socket.receive_bytes()
        assert not desktop.events


@pytest.mark.parametrize("reason", ["release", "stop", "logout", "expired"])
def test_ws_revoked_immediately_on_control_loss(lab, reason):
    app, desktop = lab
    with browser(app) as tab:
        acquire(tab)
        desktop.now += LEASE - 2
        link = connect(tab, "ws")
        with tab.websocket_connect(WS) as socket:
            header = first_ws(socket, link)
            socket.send_text("ack:" + header["frame_id"])
            if reason == "expired":
                desktop.now += 3
            else:
                path = "/api/logout" if reason == "logout" else "/api/control/" + reason
                tab.post(path, json={}).raise_for_status()
            with pytest.raises(WebSocketDisconnect):
                socket.receive_bytes()
        assert not desktop.events


@pytest.mark.parametrize(
    "reason", ["release", "stop", "expired", "replacement", "timeout"]
)
def test_renew_requires_current_acknowledged_stream_and_cannot_reacquire(lab, reason):
    app, desktop = lab
    path = "/api/control/renew"
    with browser(app) as tab:
        assert tab.post(path, json={}).status_code == 401
        acquire(tab)
        sid = connect(tab, "http")["session_id"]
        frame = first_http(tab, sid)
        body = {"frame_id": frame["frame_id"]}
        assert tab.post(path, json=body).status_code == 409
        poll = {"session_id": sid, "ping": 50, "ack": frame["frame_id"]}
        assert list(packets(tab.post(POLL, json=poll)))
        desktop.now += LEASE - 2
        assert (
            tab.post(path, json=body, headers={"X-CSRF-Token": "bad"}).status_code
            == 403
        )
        owner_cookie, owner_csrf = dict(tab.cookies), tab.headers["X-CSRF-Token"]
        tab.cookies.clear()
        login(tab)
        assert tab.post(path, json=body).status_code == 423
        tab.cookies.clear()
        tab.cookies.update(owner_cookie)
        tab.headers["X-CSRF-Token"] = owner_csrf
        assert tab.get("/api/status").json()["control"]["seconds"] == 2
        renewed = tab.post(path, json=body).raise_for_status().json()
        assert renewed == {"state": "mine", "seconds": LEASE}
        desktop.now += 5
        if reason in ("release", "stop"):
            tab.post("/api/control/" + reason, json={}).raise_for_status()
        elif reason == "expired":
            desktop.now += LEASE
        elif reason == "replacement":
            connect(tab, "http")
        else:
            app.state.bridge.live.pinged = float("-inf")
        if reason in ("replacement", "timeout"):
            assert tab.post(path, json=body).status_code == 409
            assert tab.get("/api/status").json()["control"]["seconds"] == LEASE - 5
            desktop.now += LEASE
        assert tab.post(path, json=body).status_code == 423
        assert tab.get("/api/status").json()["control"]["state"] == "free"
        assert not desktop.events
