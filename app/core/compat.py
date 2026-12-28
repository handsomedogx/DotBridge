"""Authenticated binary screen delivery over the same origin as the workbench."""

import asyncio
import secrets
import struct
import time
from contextlib import suppress

from fastapi import HTTPException, WebSocketDisconnect

from app.core.adaptive import MAX_AGE
from app.core.stream import ScreenStream

WS_CHUNK = 16383
POLL_WAIT = 0.4


class SocketStream(ScreenStream):
    def transmission_cost(self, length):
        return length + (length + WS_CHUNK - 1) // WS_CHUNK

    def __init__(self, bridge, owner):
        super().__init__(bridge, owner)
        self.ticket = secrets.token_urlsafe(32)
        self.socket = None
        self.writer = asyncio.Lock()
        self.trace.add("等待 WebSocket 鉴权")

    def attach(self, socket, message):
        if (
            not self.owns()
            or self.ticket is None
            or not isinstance(message, str)
            or not message.isascii()
            or len(message) > 128
            or not secrets.compare_digest(message, "ticket:" + self.ticket)
        ):
            return False
        self.ticket = None
        self.socket = socket
        self.trace.add("WebSocket 已鉴权")
        self.start_capture()
        return True

    def _is_open(self):
        return self.socket is not None and self.socket.client_state.name == "CONNECTED"

    async def _write(self, chunk):
        generation = self.delivery.generation
        async with self.writer:
            if (
                generation == self.delivery.generation
                and self.owns()
                and self._is_open()
            ):
                await self.socket.send_bytes(chunk)

    async def _send(self, data):
        # A bounded write yields between chunks so health replies can interleave.
        generation = self.delivery.generation
        try:
            for pos in range(0, len(data), WS_CHUNK):
                if (
                    not self.owns()
                    or self.reset
                    or generation != self.delivery.generation
                ):
                    return
                end = pos + WS_CHUNK
                flags = 4 | int(pos == 0) | (2 if end >= len(data) else 0)
                self.buffered_bytes = len(data) - pos
                await self._write(bytes([flags]) + data[pos:end])
                if end < len(data):
                    await asyncio.sleep(0)
        finally:
            self.buffered_bytes = 0

    async def receive(self):
        while self.owns():
            message = await asyncio.wait_for(self.socket.receive(), timeout=9)
            if message["type"] == "websocket.disconnect":
                return
            # Binary uploads and action commands are never interpreted as input.
            reply = self._control(message.get("text"))
            if reply:
                await self._write(reply)

    async def _close_transport(self):
        self.ticket = None
        if self.socket:
            async with self.writer:
                with suppress(RuntimeError, OSError, WebSocketDisconnect):
                    await self.socket.close()
                self.socket = None


def record(*parts):
    return b"".join(
        chunk for part in parts for chunk in (struct.pack("!I", len(part)), part)
    )


class PollStream(ScreenStream):
    """One outstanding request and one pending update, with no unbounded backlog."""

    def __init__(self, bridge, owner):
        super().__init__(bridge, owner)
        self.updates = asyncio.Queue(maxsize=1)
        self.delivered = asyncio.Event()
        self.polling = False
        self.trace.add("等待二进制长轮询")

    def _is_open(self):
        return self.capture_task is not None

    def transmission_cost(self, length):
        return length + 5

    async def _send(self, data):
        self.delivered.clear()
        self.buffered_bytes = len(data)
        flight = self.delivery.flight
        captured = flight.reference.captured if flight else self.sampled
        await self.updates.put((self.delivery.generation, captured, b"\x07" + data))
        await self.delivered.wait()
        self.buffered_bytes = 0

    async def poll(self, body):
        if self.polling:
            raise HTTPException(409, "in_progress")
        self.polling = True
        try:
            if not self.capture_task:
                self.start_capture()
                self.trace.add("长轮询已连接")
            old_ack = self.ack
            if body.reset:
                if body.sync_id is not None and not self.sync_protocol:
                    raise HTTPException(409, "stale_frame")
                changed = self.client_reset(body.sync_id)
                if changed and not self.updates.empty():
                    self.updates.get_nowait()
                    self.delivered.set()
            elif body.ack:
                self._control("ack:" + body.ack)
            self.pinged = time.monotonic()
            started = time.monotonic()
            # Confirm a fresh paint immediately; the next idle request can
            # wait. Otherwise a blinking caret can keep the UI unconfirmed.
            update = None
            if not self.ack or old_ack == self.ack or not self.updates.empty():
                try:
                    update = await asyncio.wait_for(self.updates.get(), POLL_WAIT)
                except TimeoutError:
                    pass
            if not self.owns():
                raise HTTPException(409, "stale_frame")
            if update:
                generation, captured, update = update
                if generation != self.delivery.generation:
                    update = None
                elif time.monotonic() - captured > MAX_AGE:
                    self.request_reset("轮询待取画面过期")
                    update = None
                self.delivered.set()
            elapsed = round((time.monotonic() - started) * 1000)
            pong = self._control(f"ping:{body.ping}", wait_ms=elapsed)
            if update:
                return record(pong, update)
            return record(pong)
        finally:
            self.polling = False

    async def _close_transport(self):
        if not self.updates.empty():
            self.updates.get_nowait()
        self.updates.put_nowait(None)
        self.delivered.set()
