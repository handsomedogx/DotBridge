"""One mutable latest surface, one immutable flight, one ACK reference."""

import asyncio
import secrets
import time
import zlib
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

from app.core.adaptive import (
    ACK_TIMEOUT,
    MAX_AGE,
    REPAIR_AFTER,
    RESERVE,
    RESYNC_INTERVAL,
    Budget,
    Encoder,
    Reference,
    area,
)
from app.core.screen import _encode


@dataclass(slots=True)
class Flight:
    reference: Reference
    size: int
    submitted: float = 0.0
    sending: float = 0.0


def pointer_payload(pointer):
    if not pointer:
        return {}, b""
    meta = pointer.copy()
    shape = meta.pop("shape", None)
    if shape is None:
        return meta, b""
    data = _encode(shape, "raw")
    return {**meta, "size": len(data)}, data


class Delivery:
    def __init__(self, stream):
        self.stream = stream
        self.budget = Budget("ai")
        self.codecs = {"png"}
        self.adaptive = False
        self.encoder = Encoder()
        self.wake = asyncio.Event()
        self.raw = None
        self.base = None
        self.flight = None
        self.pending = False
        self.hints = []
        self.cursor = None
        self.cursor_changed = False
        self.generation = 0
        self.merged = self.skipped = 0
        self.last_send = self.hot_until = self.last_motion = self.last_key = 0.0
        self.blocked_until = self.wait_until = 0.0
        self.encode_ms = self.ack_delay = 0.0
        self.quality = 100
        self.scale = 1.0
        self.level = 0
        self.codec = "—"
        self.capture_fps = 0.0
        self.fps_start = time.monotonic()
        self.samples = 0
        self.sent_id = None
        self.motion_run = 0
        self.large = False
        self.mapping_id = secrets.token_urlsafe(8)
        self.resyncs = 0
        self.last_size = 0
        self.headroom = 0
        self.stage = "发送调度"
        self.last_key_sync = ""
        self.repair_due = False

    def reset(self):
        self.generation += 1
        self.raw = self.base = self.flight = self.sent_id = None
        self.pending = self.large = False
        self.repair_due = False
        self.hints = []
        self.cursor = None
        self.cursor_changed = False
        self.scale = 1.0
        self.motion_run = 0
        self.level = self.headroom = 0
        self.mapping_id = secrets.token_urlsafe(8)
        self.wake.set()

    def observe(self, patches, pointer, updated, full, now):
        self.samples += 1
        if now - self.fps_start >= 1:
            self.capture_fps = round(self.samples / (now - self.fps_start), 1)
            self.samples = 0
            self.fps_start = now
        if updated:
            if self.pending:
                self.merged += 1
            self.pending = True
            if full:
                self.raw = patches[0][2].convert("RGB")
            else:
                for x, y, image in patches:
                    self.raw.paste(image, (x, y))
            boxes = [(x, y, x + im.width, y + im.height) for x, y, im in patches]
            if self.hints is not None:
                self.hints.extend(boxes)
                if len(self.hints) > 24 or full:
                    self.hints = None
            if sum(map(area, boxes)) > self.raw.width * self.raw.height * 0.16:
                self.motion_run = (
                    self.motion_run + 1 if now - self.last_motion < 0.7 else 1
                )
                self.large = True
                self.last_motion = now
        if pointer:
            previous = self.cursor or {}
            fresh = {**previous, **pointer}
            if fresh != previous:
                self.cursor_changed = True
            self.cursor = fresh
        if updated or self.cursor_changed:
            self.wake.set()

    def prioritize(self):
        self.hot_until = time.monotonic() + 1.25
        self.wake.set()

    def ack(self, value):
        s = self.stream
        if ":" in value:
            fields = value.split(":", 2)
            if len(fields) != 3:
                return False
            session, version, value = fields
            if session != s.id or value != f"{session}.{version}":
                return False
        elif self.adaptive:
            return False
        f = self.flight
        if (
            not f
            or not f.submitted
            or f.reference.frame_id != value
            or not s.history.acknowledge(value, s.bridge.now())
        ):
            return False
        now = time.monotonic()
        self.ack_delay = now - f.submitted
        self.base = f.reference
        self.flight = None
        # New samples are absolute writes to raw, never dirty flags relative
        # to the old ACK. In particular A -> B (in flight) -> A still needs
        # an update once B becomes the reference. Never clear pending on ACK.
        latest = getattr(s.history, "latest", None)
        if latest and latest.frame.id != value and not self.pending:
            self.pending = True
            self.hints = None
        self.wake.set()
        return True

    def metrics(self, now):
        s = self.stream
        n = self.flight.size if self.flight else 0
        if s.channel_buffered() > 0:
            n = max(n, s.channel_buffered())
        waiting = (
            self.flight and now - (self.flight.submitted or self.flight.sending) > 0.6
        )
        return {
            "capture_fps": self.capture_fps if now - s.sampled < 1.6 else 0,
            "queue_bytes": n,
            "unacked": int(bool(self.flight)),
            "merged": self.merged,
            "skipped": self.skipped,
            "codec": self.codec,
            "quality": self.quality,
            "encode_ms": self.encode_ms,
            "budget_bps": self.budget.rate * 8,
            "profile": self.budget.profile,
            "scale": self.scale,
            "ack_age_ms": round((now - self.base.captured) * 1000)
            if self.base
            else None,
            "capture_healthy": now - s.sampled < 1.6 and not s.reset,
            "congested": bool(waiting or now < self.blocked_until),
            "pending": bool(self.pending or self.flight),
            "repairing": bool(
                self.repair_due
                and self.base
                and self.base.lossy
                and now - self.last_motion >= REPAIR_AFTER
            ),
            "resyncs": self.resyncs,
        }

    def _defer(self, now):
        self.skipped += 1
        self.wait_until = now + 0.08
        self.level = min(6, self.level + 1)
        self.hints = None

    def _plan(self, now):
        b = self.budget
        busy = now < self.hot_until
        idle_motion = self.large and self.motion_run >= 2 and not busy
        interval = max(1 / b.fps, 0.5 if idle_motion else 0, self.last_size / b.rate)
        if busy and not self.flight:
            interval = 1 / b.fps
        if self.ack_delay > 0.45:
            interval = max(interval, 0.25)
        return interval, busy

    def _adapt(self, tier, cost, limit, now):
        # Avoid probing for a higher resolution in the middle of a series
        # of inputs. A necessary downscale still invalidates the mapping.
        self.level = tier
        if now < self.hot_until or cost >= limit * 0.37:
            self.headroom = 0
            return
        self.headroom += 1
        if self.level and self.headroom >= 10:
            self.level -= 1
            self.headroom = 0

    async def run(self):
        s = self.stream
        pool = ThreadPoolExecutor(1, "screen-encode")
        try:
            while s.owns():
                self.wake.clear()
                delay = await self._step(pool)
                if not s.owns():
                    return
                if delay > 0:
                    try:
                        await asyncio.wait_for(self.wake.wait(), min(0.25, delay))
                    except TimeoutError:
                        pass
        except Exception as exc:  # noqa: BLE001 - never transmit a partial chain
            s.trace.add(self.stage + "失败", type(exc).__name__, error=True)
            s.stop()
        finally:
            pool.shutdown(wait=False, cancel_futures=True)

    async def _step(self, pool):
        from app.core.stream import packet

        s = self.stream
        self.stage = "发送调度"
        now = time.monotonic()
        if s.reset or not self.raw:
            return 0.1
        if self.flight:
            f = self.flight
            if f.submitted and now - f.submitted > ACK_TIMEOUT:
                s.trace.add("等待 ACK 超时", "画面已发送，未收到绘制确认", error=True)
                s.request_reset("绘制确认超时")
            return 0.1
        if now - s.sampled > MAX_AGE:
            return 0.05
        if self.base and self.base.frame_id not in s.history.entries:
            s.request_reset("确认基准已过期")
            return 0.1
        repair = bool(
            self.repair_due
            and not self.pending
            and self.base
            and self.base.lossy
            and now - self.last_motion >= REPAIR_AFTER
        )
        if not self.pending and not self.cursor_changed and not repair:
            return 0.15
        # A new manual sync already passed request_reset's rate limit.
        # Don't wait a second time for the previous keyframe's interval.
        if (
            not self.base
            and now < self.last_key + RESYNC_INTERVAL
            and s.sync_id == self.last_key_sync
        ):
            return self.last_key + RESYNC_INTERVAL - now
        if s.channel_buffered() > 65536:
            self.blocked_until = now + 0.5
            return 0.025
        b = self.budget
        interval, busy = self._plan(now)
        if self.pending or repair:
            deadline = max(self.wait_until, self.last_send + interval)
            if now < deadline:
                return deadline - now
        credit = b.available(now)
        minimum = 55000 if repair else 20000 if self.large else 4000
        if credit < minimum:
            return (minimum - credit) / b.rate
        self.stage = "画面编码"
        pointer = self.cursor
        gen = self.generation
        is_picture = self.pending or repair
        if repair:
            s.publish_repair()
        item = s.history.latest
        if not item:
            return 0.1
        frame = item.frame
        base = self.base
        parts = []
        regions = []
        codec = "png"
        header = {
            "session_id": s.id,
            "frame_id": frame.id if is_picture else base.frame_id,
            "version": item.version
            if is_picture
            else int(base.frame_id.rsplit(".", 1)[1]),
            "base_frame_id": base.frame_id if base else None,
            "window_id": item.window_id,
            "focus_id": item.focus_id,
            "epoch": s.history.epoch,
            "mapping_id": self.mapping_id,
            "controllable": bool(frame.focus or item.hits),
            "screen": frame.screen,
            "kind": "frame" if is_picture else "pointer",
        }
        start = time.monotonic()
        captured = s.sampled
        if is_picture:
            # No references to the live mutable surface enter a worker.
            source = self.raw.copy()
            old_hints = self.hints
            continuous = self.motion_run >= 2 and self.large
            self.pending = False
            self.hints = []
            self.large = False
            level = self.level if continuous or base is None else 0
            if continuous and (busy or self.ack_delay > 0.45):
                level = max(level, 1)
            limit = min(b.cap, credit) - RESERVE
            if continuous:
                limit = min(limit, int(b.rate * (0.21 if busy else 0.45)))
            elif repair:
                limit = min(limit, int(b.rate * 0.35))
            encoded = await s.loop.run_in_executor(
                pool,
                self.encoder.encode,
                source,
                base,
                old_hints,
                self.codecs,
                limit,
                level,
                continuous,
                repair,
            )
            now = time.monotonic()
            if gen != self.generation or not s.owns() or s.reset:
                return 0.02
            if encoded is None or now - captured > MAX_AGE:
                if base is None:
                    s.trace.add(
                        "首帧编码重试",
                        "超出传输预算" if encoded is None else "编码耗时过长",
                        error=True,
                        once=True,
                    )
                self.pending = True
                self._defer(now)
                return 0.04
            # The original raw observations, not any decoded lossy output,
            # remain authoritative for coordinate and focus checks.
            regions, parts = encoded.regions, encoded.parts
            codec = encoded.encoding
            if encoded.codec:
                header["codec"] = encoded.codec
            if encoded.scale != self.scale:
                header["mapping_id"] = secrets.token_urlsafe(8)
            header.update(
                lossless=not encoded.lossy, scale=encoded.scale, quality=encoded.quality
            )
            if (
                len(regions) == 1
                and regions[0][:4] == [0, 0, *source.size]
                and not base
            ):
                header["base_frame_id"] = None
            self.encode_ms = round((now - start) * 1000, 2)
        if pointer and self.cursor_changed:
            meta, shape = pointer_payload(pointer)
            header["pointer"] = meta
            if shape:
                parts.append(shape)
        header.update(
            encoding=codec,
            regions=regions,
            encode_ms=self.encode_ms,
            captured_ms=round(captured * 1000, 2),
            age_ms=round((time.monotonic() - captured) * 1000),
        )
        if s.sync_protocol:
            crc = 0
            for part in parts:
                crc = zlib.crc32(part, crc)
            header.update(sync_id=s.sync_id, crc32=crc)
        data = packet(header, parts)
        cost = s.transmission_cost(len(data))
        now = time.monotonic()
        if gen != self.generation or s.reset or not s.owns():
            return 0.01
        if (
            self.flight
            or s.channel_buffered() > 65536
            or cost > b.cap
            or now - captured > MAX_AGE
            or not b.debit(cost, now)
        ):
            if is_picture:
                self.pending = True
                self._defer(now)
            return 0.04
        if pointer is self.cursor and pointer:
            self.cursor_changed = False
            self.cursor.pop("shape", None)
        if is_picture:
            self.last_send = now
            self.last_size = cost
            self.scale = encoded.scale
            self.quality = encoded.quality
            self.codec = codec
            if not base:
                self.last_key = now
                self.last_key_sync = s.sync_id
            # A cold still image must not start a second, tile-by-tile
            # transmission of the same desktop. Preserve lossless repair for
            # motion, but only arm it after a real pixel delta has been sent.
            if base and regions:
                self.repair_due = bool(encoded.lossy)
            self.mapping_id = item.mapping_id = header["mapping_id"]
            self.flight = Flight(
                Reference(frame.id, source, encoded.lossy, encoded.scale, captured),
                cost,
                sending=now,
            )
            if continuous and regions and (codec != "png" or encoded.tier):
                # Keep a working NVENC configuration across frames. Trying
                # higher qualities on every poll would recreate the GPU
                # session repeatedly. Probe upward only with stable headroom.
                # A cancelled-out delta or a native text overlay carries
                # no evidence that a higher resolution can be sustained.
                self._adapt(encoded.tier, cost, limit, now)
            if not base:
                s.trace.add(
                    "首帧已编码", f"{len(data)} B · {codec} · {self.encode_ms} ms"
                )
        self.stage = "画面发送"
        async with asyncio.timeout(3):
            await s._send(data)
        if (
            gen == self.generation
            and not s.reset
            and s.owns()
            and is_picture
            and self.flight
        ):
            self.sent_id = frame.id
            s.history.mark_sent(frame.id)
            self.flight.submitted = time.monotonic()
            if not base:
                s.trace.add(
                    "首帧已提交到通道",
                    f"发送 {(self.flight.submitted - now) * 1000:.0f} ms · 队列 {s.channel_buffered()} B",
                )
        return 0.001
