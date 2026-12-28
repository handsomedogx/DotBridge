"""One ordered binary WebRTC data channel for the current exclusive owner."""

import asyncio
import json
import secrets
import struct
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime

from aiortc import (
    RTCConfiguration,
    RTCIceServer,
    RTCIceTransportPolicy,
    RTCPeerConnection,
    RTCSessionDescription,
)
from fastapi import HTTPException

from app.core.content import extract_content
from app.core.screen import Frame, _encode, _layout

FRESH = 1.6
CHUNK = 16383
MAX_PACKET = 96 * 1024 * 1024


def packet(header, payloads):
    raw = json.dumps(header, separators=(",", ":")).encode()
    size = len(raw) + sum(map(len, payloads)) + 4
    if size > MAX_PACKET:
        raise ValueError("Oversized desktop")
    return b"".join((struct.pack("!I", len(raw)), raw, *payloads))


def encode(header, patches, pointer):
    parts = []
    for x, y, image in patches:
        data = _encode(image, "raw")
        header["regions"].append([x, y, image.width, image.height, len(data)])
        parts.append(data)
    if pointer:
        details = pointer.copy()
        shape = details.pop("shape", None)
        if shape is not None:
            data = _encode(shape, "raw")
            details["size"] = len(data)
            parts.append(data)
        header["pointer"] = details
    return packet(header, parts)


class CaptureWorker:
    """DXGI creation, access and teardown stay on the same thread."""

    def __init__(self, adapter, factory):
        if factory is None:
            from app.adapters.dxgi import DxgiCapture

            factory = DxgiCapture
        self.factory = factory
        self.adapter = adapter
        self.source = None
        self.device = None
        self.next_layout = 0

    def close(self):
        if self.source:
            source, self.source = self.source, None
            source.close()

    def poll(self, reset):
        now = time.monotonic()
        if reset or not self.source or now >= self.next_layout:
            device = self.adapter.device()
            if reset or device != self.device:
                self.close()
            self.device = device
            self.next_layout = now + 0.35
        initial = self.source is None
        if initial:
            self.source = self.factory(self.device)
        before = self.adapter.focus()
        patches, pointer = self.source.poll(40)
        focus = self.adapter.focus()
        if focus != before:
            focus = None
        screen = self.device["screen"]
        full = (
            len(patches) == 1
            and patches[0][:2] == (0, 0)
            and (patches[0][2].size == (screen["width"], screen["height"]))
        )
        if initial and not full:
            raise RuntimeError("Expected a full first sample")
        for x, y, image in patches:
            if (
                x < 0
                or y < 0
                or x + image.width > screen["width"]
                or y + image.height > screen["height"]
            ):
                raise RuntimeError("Invalid patch bounds")
        return self.device, focus, patches, pointer, full


class LiveStream:
    def __init__(self, bridge, owner):
        self.bridge, self.owner = bridge, owner
        self.loop = asyncio.get_running_loop()
        self.id = secrets.token_urlsafe(16)
        self.pc = RTCPeerConnection(
            RTCConfiguration(
                iceServers=[RTCIceServer(**s) for s in bridge.config.ice_servers()],
                iceTransportPolicy=RTCIceTransportPolicy(bridge.config.ice_policy),
            )
        )
        self.channel = None
        self.frame = None
        self.window_id = None
        self.tree_until = 0
        self.ack = None
        self.sampled = self.pinged = float("-inf")
        self.reset = True
        self.closed = False
        self.sequence = self.polls = 0
        self.started = time.monotonic()
        self.task = self.loop.create_task(self._watch())
        self.capture_task = None
        self.pc.on("datachannel", self._open)
        self.pc.on("connectionstatechange", self._connection)

    def owns(self):
        b = self.bridge
        return (
            not self.closed
            and b.live is self
            and b.owner is self.owner
            and b.now() < b.until
        )

    def healthy(self):
        now = time.monotonic()
        return (
            self.owns()
            and not self.reset
            and self.frame is not None
            and self.pc.connectionState == "connected"
            and self.channel.readyState == "open"
            and now - min(self.sampled, self.pinged) < FRESH
        )

    def checked(self, frame_id):
        frame = self.frame
        if (
            not self.healthy()
            or not frame
            or frame.id != frame_id
            or self.ack != frame_id
        ):
            raise HTTPException(409, "stale_frame")
        if not frame.focus or frame.focus != self.bridge.adapter.focus():
            raise HTTPException(409, "focus_changed")
        if (
            not frame.matches(self.bridge.adapter.device())
            or frame is not self.frame
            or not self.healthy()
        ):
            raise HTTPException(409, "stale_frame")
        if self.bridge.now() >= self.tree_until:
            frame.tree = {"nodes": []}
        return frame

    def read_tree(self, frame_id):
        source = self.checked(frame_id)
        window = self.window_id
        adapter = self.bridge.adapter
        captured_at = datetime.now(UTC).isoformat()
        deadline = self.bridge.now() + self.bridge.config.frame_ttl
        tree = adapter.accessibility(source.focus, source.region)
        tree["content"] = extract_content(tree)
        current = self.frame
        if (
            not self.healthy()
            or window != self.window_id
            or not current
            or self.bridge.now() >= deadline
            or adapter.focus() != source.focus
            or not current.matches(adapter.device())
        ):
            raise HTTPException(409, "focus_changed")
        current.tree = tree
        self.tree_until = deadline
        return {
            "tree": tree,
            "captured_at": captured_at,
            "frame_id": source.id,
            "window_id": window,
            "seconds": deadline - self.bridge.now(),
        }

    async def negotiate(self, sdp):
        if [line.split()[0] for line in sdp.splitlines() if line.startswith("m=")] != [
            "m=application"
        ]:
            raise HTTPException(422, "invalid_offer")
        try:
            async with asyncio.timeout(12):
                await self.pc.setRemoteDescription(
                    RTCSessionDescription(sdp=sdp, type="offer")
                )
                await self.pc.setLocalDescription(await self.pc.createAnswer())
        except Exception:  # noqa: BLE001 - aiortc parser failures must not echo SDP
            raise HTTPException(422, "invalid_offer") from None
        if not self.owns():
            raise HTTPException(423, "no_control")
        return {"sdp": self.pc.localDescription.sdp, "session_id": self.id}

    def _connection(self):
        if self.pc.connectionState in ("failed", "closed"):
            self.stop()

    def _open(self, channel):
        if (
            not self.owns()
            or self.channel
            or channel.label != "desktop-v6"
            or not channel.ordered
            or channel.maxRetransmits is not None
            or channel.maxPacketLifeTime is not None
        ):
            channel.close()
            return
        self.channel = channel
        self.pinged = time.monotonic()
        channel.on("close", self.stop)
        channel.on("message", self._receive)
        self.capture_task = self.loop.create_task(self._pump())

    def _receive(self, data):
        # Only acknowledgements, resync and liveness probes. Input is HTTPS only.
        if not self.owns() or not isinstance(data, str) or len(data) > 128:
            self.stop()
            return
        if data == "reset":
            self.reset = True
            self.sampled = float("-inf")
            self.ack = None
        elif data.startswith("ack:") and self.frame and data[4:] == self.frame.id:
            self.ack = self.frame.id
        elif data.startswith("ping:") and data[5:].isdecimal():
            self.pinged = time.monotonic()
            if self.channel.bufferedAmount < 262144:
                self.channel.send(
                    b"\0"
                    + json.dumps(
                        {
                            "pong": data[5:],
                            "sample": self.polls,
                            "healthy": self.healthy(),
                            "session_id": self.id,
                            "frame_id": self.frame.id if self.frame else None,
                        },
                        separators=(",", ":"),
                    ).encode()
                )

    async def _watch(self):
        while self.owns():
            await asyncio.sleep(0.2)
            limit = self.pinged + 8 if self.channel else self.started + 24
            if time.monotonic() > limit:
                break
        if not self.closed:
            await self.close()

    def stop(self):
        # May be called from a synchronous API worker during emergency stop.
        if not self.closed:
            self.closed = True
            self.loop.call_soon_threadsafe(lambda: self.loop.create_task(self.close()))

    async def close(self):
        self.closed = True
        if self.bridge.live is self:
            self.bridge.live = None
        if self.capture_task and self.capture_task is not asyncio.current_task():
            self.capture_task.cancel()
            await asyncio.gather(self.capture_task, return_exceptions=True)
        await self.pc.close()

    async def _send(self, data):
        for pos in range(0, len(data), CHUNK):
            while self.channel.bufferedAmount > 196608:
                if not self.owns():
                    return
                await asyncio.sleep(0.004)
            if not self.owns() or self.reset:
                return
            end = pos + CHUNK
            flags = (1 if not pos else 0) | (2 if end >= len(data) else 0)
            self.channel.send(bytes([flags | 4]) + data[pos:end])

    async def _pump(self):
        pool = ThreadPoolExecutor(1, "DXGI")
        worker = CaptureWorker(self.bridge.adapter, self.bridge.capture_factory)
        try:
            while self.owns():
                started = time.monotonic()
                reset, self.reset = self.reset, False
                try:
                    sample = await self.loop.run_in_executor(pool, worker.poll, reset)
                    if time.monotonic() - started >= FRESH:
                        raise RuntimeError("Capture stalled")
                except (OSError, RuntimeError, ValueError):
                    self.sampled = float("-inf")
                    self.reset = True
                    self.ack = None
                    await asyncio.sleep(0.4)
                    continue
                if self.reset or not self.owns():
                    continue
                device, focus, patches, pointer, full = sample
                self.polls += 1
                self.sampled = time.monotonic()
                previous = self.frame
                changed_focus = not previous or focus != previous.focus
                screen = device["screen"]
                if changed_focus or patches:
                    if changed_focus or reset or not previous.matches(device):
                        self.window_id = secrets.token_urlsafe(12)
                        self.tree_until = 0
                    self.sequence += 1
                    # A new version invalidates coordinates before encoding starts.
                    self.frame = Frame(
                        screen,
                        screen,
                        screen["width"],
                        screen["height"],
                        _layout(device),
                        b"",
                        "live",
                        focus,
                        b"",
                        previous.tree
                        if self.tree_until and previous
                        else {"nodes": []},
                    )
                    self.frame.id = f"{self.id}.{self.sequence}"
                    self.ack = None
                if patches or changed_focus or pointer:
                    header = {
                        "session_id": self.id,
                        "frame_id": self.frame.id,
                        "base_frame_id": None if full else previous.id,
                        "window_id": self.window_id,
                        "controllable": bool(focus),
                        "screen": screen,
                        "encoding": "png",
                        "regions": [],
                        "kind": "frame" if (patches or changed_focus) else "pointer",
                    }
                    data = await self.loop.run_in_executor(
                        pool, encode, header, patches, pointer
                    )
                    await self._send(data)
                    interval = 0.12 if len(data) > 256000 else 1 / 30
                else:
                    interval = 1 / 30
                await asyncio.sleep(max(0, interval - (time.monotonic() - started)))
        except Exception as exc:  # noqa: BLE001 - fail closed at the capture task boundary
            # Never log SDP, window text, pixels or user input.
            self.bridge.log("stream", "error", reason=type(exc).__name__)
            self.stop()
        finally:
            pool.submit(worker.close)
            pool.shutdown(wait=False)
