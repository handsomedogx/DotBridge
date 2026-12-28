"""Protocol boundaries and race tests with synthetic pixels and no OS input."""

import asyncio
import io
import json
import struct
import threading
import time
import zlib
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from PIL import Image
from test_api import PASSWORD, browser
from test_compat_security import CONNECT, POLL, acquire, packets
from test_execute import CLICK, FocusedDesktop, execute

from app.core.compat import SocketStream
from app.core.config import Settings
from app.core.stream import ScreenStream
from app.main import create_app


class Colors(FocusedDesktop):
    color = "blue"
    seen = None
    opens = 0

    def device(self):
        s = {"x": 0, "y": 0, "width": 128, "height": 80}
        return {
            "screen": s,
            "monitors": [{**s, "dpi_x": 96, "dpi_y": 96, "primary": True}],
        }


@pytest.fixture
def trial():
    desk = Colors()

    class Capture:
        def __init__(self, device):
            self.color = None
            desk.opens += 1

        def poll(self, timeout_ms):
            color = desk.color
            changed = color != self.color
            self.color = desk.seen = color
            if not changed:
                time.sleep(0.005)
                return [], None
            return [(0, 0, Image.new("RGB", (128, 80), color))], None

        def close(self):
            pass

    app = create_app(
        Settings(password=PASSWORD, port=8765), adapter=desk, capture_factory=Capture
    )
    with browser(app) as tab:
        acquire(tab)
        assert tab.get("/api/status").json()["sync_protocol"] == 1
        yield tab, desk


def connect(tab):
    return (
        tab.post(
            CONNECT,
            json={
                "transport": "http",
                "sync_protocol": 1,
                "profile": "balanced",
                "codecs": ["png"],
            },
        )
        .raise_for_status()
        .json()["session_id"]
    )


def ack(h):
    return f"{h['session_id']}:{h['version']}:{h['frame_id']}"


def poll(tab, sid, **kwargs):
    messages = list(
        packets(tab.post(POLL, json={"session_id": sid, "ping": 42, **kwargs}))
    )
    pong = json.loads(messages[0][1:])
    assert pong["session_id"] == sid
    if len(messages) == 1:
        return pong, None
    assert len(messages) == 2 and messages[1][0] == 7
    n = struct.unpack_from("!I", messages[1], 1)[0]
    h = json.loads(messages[1][5 : 5 + n])
    data = messages[1][5 + n :]
    assert zlib.crc32(data) == h["crc32"]
    assert h["frame_id"] == f"{sid}.{h['version']}"
    h["pixel"] = Image.open(io.BytesIO(data)).getpixel((0, 0))
    return pong, h


def next_picture(tab, sid):
    # Idle HTTP polls end at 400 ms, before a 500 ms background interval.
    for _ in range(4):
        _, picture = poll(tab, sid)
        if picture:
            return picture
    pytest.fail("No updated picture")


def test_latest_returns_to_original_color_while_red_waits_for_ack(trial):
    tab, d = trial
    sid = connect(tab)
    pong, a = poll(tab, sid)
    assert pong["syncing"] and a["sync_id"] == "" and a["pixel"] == (0, 0, 255)
    assert not poll(tab, sid, ack=ack(a))[0]["syncing"]
    d.color = "red"
    b = next_picture(tab, sid)
    assert b["pixel"] == (255, 0, 0) and b["base_frame_id"] == a["frame_id"]
    d.color = "blue"
    pong, none = poll(tab, sid, ack=ack(a))
    assert d.seen == "blue" and none is None and pong["ack"] == a["frame_id"]
    pong, c = poll(tab, sid, ack=ack(b))
    assert pong["ack"] == b["frame_id"]
    if not c:
        _, c = poll(tab, sid)
    assert c["pixel"] == (0, 0, 255) and c["base_frame_id"] == b["frame_id"]
    assert poll(tab, sid, ack=ack(c))[0]["ack"] == c["frame_id"]
    other = connect(tab)
    _, new = poll(tab, other)
    status, _ = poll(tab, other, ack=ack(c))
    assert status["syncing"] and not status["ack"]
    assert poll(tab, other, ack=ack(new))[0]["ack"] == new["frame_id"]
    assert poll(tab, other, ack=ack(b))[0]["ack"] == new["frame_id"]
    assert not d.events


def test_resync_invalidates_old_reference_and_preserves_profile(trial):
    tab, d = trial
    sid = connect(tab)
    _, old = poll(tab, sid)
    poll(tab, sid, ack=ack(old))
    d.color = "red"
    pending = next_picture(tab, sid)
    d.color = "blue"
    token = "fresh-123"
    kwargs = {"reset": True, "sync_id": token}
    pong, new = poll(tab, sid, **kwargs)
    assert pong["syncing"] and pong["sync_id"] == token and not pong["ack"]
    assert tab.post("/api/execute", json=execute(old, CLICK)).status_code == 409
    for _ in range(7):
        if new:
            break
        pong, new = poll(tab, sid, ack=ack(pending))
        assert pong["syncing"] and not pong["ack"]
    assert new and new["sync_id"] == token and new["epoch"] != old["epoch"]
    assert new["base_frame_id"] is None and new["pixel"] == (0, 0, 255)
    status, _ = poll(tab, sid, ack=ack(new))
    assert not status["syncing"] and status["metrics"]["profile"] == "balanced"
    pong, picture = poll(tab, sid, **kwargs)
    assert not picture and pong["ack"] == new["frame_id"] and d.opens == 2
    assert not d.events


@pytest.mark.parametrize("kind", ["confirm", "target", "stop", "missing"])
def test_action_can_wait_for_exact_ack_without_locking_stop(trial, monkeypatch, kind):
    tab, d = trial
    sid = connect(tab)
    _, h = poll(tab, sid)
    entered = threading.Event()
    original = ScreenStream.wait_for_observation

    async def enter(stream, basis):
        entered.set()
        return await original(stream, basis)

    monkeypatch.setattr(ScreenStream, "wait_for_observation", enter)
    cmd = execute(h, CLICK)
    with ThreadPoolExecutor(1) as pool:
        waiting = pool.submit(tab.post, "/api/execute", json=cmd)
        assert entered.wait(1)
        if kind == "stop":
            tab.post("/api/control/stop", json={}).raise_for_status()
        elif kind != "missing":
            if kind == "target":
                d.color = "red"
            time.sleep(0.11)
            assert not waiting.done() and not d.events
            poll(tab, sid, ack=ack(h))
        response = waiting.result(timeout=2)
    result = response.json()
    if kind == "confirm":
        assert result["status"] == "sent"
        assert tab.post("/api/execute", json=cmd).json()["detail"] == "duplicate_action"
        assert len(d.events) == 1
    else:
        assert result.get("reason") or result.get("detail")
        if kind == "target":
            assert result.get("reason", result.get("detail")) == "target_changed"
        assert not d.events


@pytest.mark.parametrize(
    "extra",
    [
        {"sync_id": "x"},
        {"sync_id": "abc abc abc", "reset": True},
        {"sync_id": "abcdefgh"},
        {"sync_id": "abcdefgh", "ack": "x", "reset": True},
    ],
)
def test_bad_reset_options_rejected(trial, extra):
    tab, _ = trial
    assert (
        tab.post(
            POLL, json={"session_id": connect(tab), "ping": 4, **extra}
        ).status_code
        == 422
    )


def test_reset_during_socket_write_lock_drops_unsent_old_fragment():
    async def exercise():
        stream = SimpleNamespace(
            writer=asyncio.Lock(),
            socket=SimpleNamespace(send_bytes=AsyncMock()),
            owns=lambda: True,
            _is_open=lambda: True,
            delivery=SimpleNamespace(generation=1),
        )
        async with stream.writer:
            blocked = asyncio.create_task(SocketStream._write(stream, b"old"))
            await asyncio.sleep(0)
            stream.delivery.generation += 1
        await blocked
        await SocketStream._write(stream, b"new")
        stream.socket.send_bytes.assert_awaited_once_with(b"new")

    asyncio.run(exercise())
