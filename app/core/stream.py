"""One capture and control state machine for all ordered binary transports."""

import asyncio
import json
import re
import secrets
import struct
import time
from concurrent.futures import ThreadPoolExecutor
from copy import copy
from datetime import UTC, datetime

from aiortc import (
    RTCConfiguration,
    RTCIceServer,
    RTCIceTransportPolicy,
    RTCPeerConnection,
    RTCSessionDescription,
)
from fastapi import HTTPException

from app.api.models import Element, Key, Point, Text, Window
from app.core.adaptive import RESYNC_INTERVAL, Budget
from app.core.config import turn_transport
from app.core.content import extract_content
from app.core.delivery import Delivery
from app.core.ice_trace import IceTrace, relay_families, summary
from app.core.screen import Frame, _encode, _layout
from app.core.targets import (
    FrameHistory,
    TargetRejected,
    keyboard_identity,
    target_region,
    verify_identity,
)

FRESH = 1.6
OBSERVATION_WAIT = 0.38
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

    def _hits(self):
        if hasattr(self.adapter, "hit_snapshot"):
            try:
                return self.adapter.hit_snapshot()
            except (OSError, ValueError, RuntimeError):
                pass
        return None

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
        before_hits = self._hits()
        patches, pointer = self.source.poll(40)
        after_hits = self._hits()
        # A popup can switch the recipient while DXGI is waiting. Require
        # agreement at the chosen point only, not across unrelated windows.
        hits = None
        if before_hits is not None and after_hits is not None:
            hits = (
                (before_hits,)
                if before_hits == after_hits
                else (before_hits, after_hits)
            )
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
        key = keyboard_identity(self.adapter, focus)
        if focus and self.adapter.focus() != focus:
            focus = key = None
        return (
            self.device,
            focus,
            patches,
            pointer,
            full,
            key,
            getattr(self.source, "damage", None),
            initial,
            hits,
        )


class ScreenStream:
    connect_timeout = 8

    def __init__(self, bridge, owner):
        self.bridge, self.owner = bridge, owner
        self.trace = owner.ice_trace = IceTrace()
        self.loop = asyncio.get_running_loop()
        self.id = secrets.token_urlsafe(16)
        self.reservation = None
        self.buffered_bytes = 0
        self.frame = None
        self.window_id = None
        self.history = FrameHistory(bridge.config.frame_ttl)
        self.sample_ready = asyncio.Event()
        self.observation_ready = asyncio.Event()
        self.sync_protocol = 0
        self.sync_id = ""
        self.tree_until = 0
        self.ack = None
        self.sampled = self.pinged = self.poll_started = float("-inf")
        self.reset = True
        self.closed = False
        self.sequence = self.polls = 0
        self.started = time.monotonic()
        self.task = self.loop.create_task(self._watch())
        self.capture_task = None
        self.delivery = Delivery(self)
        self.sender_task = None
        self.reset_after = 0.0
        self.last_reset = 0.0

    def configure(self, options):
        self.sync_protocol = options.sync_protocol
        self.delivery.budget = Budget(options.profile)
        self.delivery.codecs = set(options.codecs) | {"png"}
        self.delivery.adaptive = bool(
            self.sync_protocol or {"profile", "codecs"} & options.model_fields_set
        )

    def channel_buffered(self):
        return self.buffered_bytes

    def transmission_cost(self, length):
        return length + 1

    def prioritize(self):
        self.delivery.prioritize()

    def request_reset(self, reason):
        if self.reset:
            return
        self.trace.add("重新同步", reason)
        self.reset = True
        self.sampled = float("-inf")
        self.ack = None
        self.tree_until = 0
        self.history.clear()
        self.delivery.reset()
        self.delivery.resyncs += 1
        self.observation_ready.set()
        self.sample_ready.set()
        self.reset_after = max(time.monotonic(), self.last_reset + RESYNC_INTERVAL)
        self.last_reset = self.reset_after

    def client_reset(self, token):
        if token is not None:
            if not self.sync_protocol or not re.fullmatch(
                r"[A-Za-z0-9_-]{8,48}", token
            ):
                raise ValueError("invalid_stream_control")
            if token == self.sync_id:
                return False
            # Correlate even a request that arrives during recovery. When
            # reset is already set, the next capture has not started yet.
            self.sync_id = token
        self.request_reset("客户端请求")
        return True

    def publish_repair(self):
        # A repair changes presentation only, so it gets a new version with
        # unchanged raw pixel stamps and the same input identities.
        prior = self.history.latest
        frame = copy(self.frame)
        self.sequence += 1
        frame.id = f"{self.id}.{self.sequence}"
        self.history.publish(
            frame,
            self.sequence,
            self.bridge.now(),
            keyboard=prior.keyboard,
            patches=[],
            damage=None,
            reset=False,
            hits=prior.hits,
        )
        self.frame = frame

    def _observation(self, frame_id):
        item = self.history.lookup(frame_id, self.bridge.now())
        if item.mapping_id and item.mapping_id != self.delivery.mapping_id:
            raise TargetRejected("screen_changed")
        return item

    def start_capture(self):
        self.pinged = time.monotonic()
        self.sender_task = self.loop.create_task(self.delivery.run())
        self.capture_task = self.loop.create_task(self._pump())

    def _trace_checks(self):
        pass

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
            and self._is_open()
            and now - min(self.sampled, self.pinged) < FRESH
        )

    def checked(self, frame_id, *, tree=False):
        """A painted observation can remain valid across unrelated updates."""
        if not self.healthy() or not frame_id.startswith(self.id + "."):
            raise TargetRejected("stale_frame")
        item = self._observation(frame_id)
        frame = copy(item.frame)
        if not frame.matches(self.bridge.adapter.device()):
            raise TargetRejected("screen_changed")
        if tree and (
            not frame.focus
            or frame.focus != self.bridge.adapter.focus()
            or item.window_id != self.window_id
        ):
            raise TargetRejected("focus_changed")
        with self.history.lock:
            if not self.healthy():
                raise TargetRejected("stale_frame")
            self._observation(frame_id)
            if item.window_id == self.window_id and self.bridge.now() < self.tree_until:
                frame.tree = self.frame.tree
        return frame

    async def wait_for_capture(self):
        # A frame can be awaiting encode or network delivery. Require a new
        # DXGI poll started after this coordinate request, without taking a
        # screenshot or holding the emergency-stop gate.
        boundary = time.monotonic()
        try:
            async with asyncio.timeout(FRESH):
                while self.healthy():
                    if self.poll_started >= boundary:
                        return True
                    self.sample_ready.clear()
                    await self.sample_ready.wait()
        except TimeoutError:
            return False
        return False

    async def wait_for_observation(self, frame_id):
        """Briefly join an ACK or probe in flight without ever rebasing a command."""
        if not self.sync_protocol or not frame_id.startswith(self.id + "."):
            return
        epoch = self.history.epoch
        try:
            async with asyncio.timeout(OBSERVATION_WAIT):
                while (
                    self.owns()
                    and self._is_open()
                    and not self.reset
                    and epoch
                    and epoch == self.history.epoch
                    and time.monotonic() - self.sampled < FRESH
                ):
                    entry = self.history.entries.get(frame_id)
                    if not entry or entry.until <= self.bridge.now():
                        return
                    if entry.acked:
                        if self.healthy():
                            return
                    else:
                        flight = self.delivery.flight
                        if not flight or flight.reference.frame_id != frame_id:
                            return
                    self.observation_ready.clear()
                    await self.observation_ready.wait()
        except TimeoutError:
            pass

    def verify_target(self, source, step, target):
        region = target_region(source, step, target)
        if not self.healthy():
            raise TargetRejected("stale_frame", region)
        item = self._observation(source.id)
        if not source.matches(self.bridge.adapter.device()):
            raise TargetRejected("screen_changed", region)
        verify_identity(self.bridge.adapter, item, step, target)
        # Window/UIA reads can block. Sample the version map again after them.
        with self.history.lock:
            if not self.healthy():
                raise TargetRejected("stale_frame", region)
            item = self._observation(source.id)
            current = self.history.latest
            if isinstance(step, Window):
                return
            if isinstance(step, (Key, Text)):
                if item.focus_id != current.focus_id:
                    raise TargetRejected("focus_changed")
                return
            if isinstance(step, Point) and hasattr(self.bridge.adapter, "verify_hit"):
                self.history.check_pixels(item, step)
                return
            if item.window_id != current.window_id:
                raise TargetRejected("window_changed", region)
            if isinstance(step, Point):
                self.history.check_pixels(item, step)
            if isinstance(step, Element) and (
                self.bridge.now() >= self.tree_until
                or source.tree is not self.frame.tree
            ):
                raise TargetRejected("element_changed", region)

    def read_tree(self, frame_id):
        source = self.checked(frame_id, tree=True)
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
        with self.history.lock:
            if not self.healthy() or window != self.window_id:
                raise TargetRejected("focus_changed")
            self._observation(frame_id)
            self.frame.tree = tree
            self.tree_until = deadline
        return {
            "tree": tree,
            "captured_at": captured_at,
            "frame_id": source.id,
            "window_id": window,
            "seconds": deadline - self.bridge.now(),
        }

    def _control(self, data, *, wait_ms=0):
        # No input commands are accepted over the picture channel.
        if not self.owns() or not isinstance(data, str) or len(data) > 128:
            raise ValueError("invalid_stream_control")
        if data == "reset" or data.startswith("reset:"):
            self.client_reset(data[6:] if data != "reset" else None)
        elif data.startswith("ack:"):
            baseline = self.delivery.base is None
            if self.delivery.ack(data[4:]):
                self.ack = self.history.ack
                self.observation_ready.set()
                if baseline:
                    self.trace.add(
                        "收到画面确认",
                        f"完整帧 ACK · {self.delivery.ack_delay * 1000:.0f} ms",
                    )
        elif data.startswith("ping:") and data[5:].isascii() and data[5:].isdecimal():
            now = self.pinged = time.monotonic()
            self.observation_ready.set()
            self.trace.add("收到通道探测", once=True)
            status = {
                "pong": data[5:],
                "sample": self.polls,
                "healthy": self.healthy(),
                "session_id": self.id,
                "frame_id": self.delivery.sent_id,
                "wait_ms": wait_ms,
                "ack": self.ack,
                "server_ms": round(now * 1000, 2),
                "metrics": self.delivery.metrics(now),
            }
            if self.sync_protocol:
                status.update(
                    sync_id=self.sync_id,
                    epoch=self.history.epoch,
                    syncing=self.reset or self.delivery.base is None or not self.ack,
                )
            data = b"\0" + json.dumps(status, separators=(",", ":")).encode()
            self.delivery.budget.debit(len(data) + 4, now, control=True)
            return data
        else:
            raise ValueError("invalid_stream_control")
        return None

    async def _watch(self):
        check_at = 0
        while self.owns():
            await asyncio.sleep(0.2)
            if self.capture_task is None and time.monotonic() >= check_at:
                self._trace_checks()
                check_at = time.monotonic() + 1
            limit = (
                self.pinged + 8
                if self.capture_task
                else self.started + self.connect_timeout
            )
            if time.monotonic() > limit:
                self.trace.add(
                    "通道探测超时" if self.capture_task else "画面通道未建立",
                    "8 s" if self.capture_task else f"{self.connect_timeout} s",
                    error=True,
                )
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
        self.sample_ready.set()
        self.observation_ready.set()
        if self.bridge.live is self:
            self.bridge.live = None
        if self.capture_task and self.capture_task is not asyncio.current_task():
            self.capture_task.cancel()
            await asyncio.gather(self.capture_task, return_exceptions=True)
        if self.sender_task and self.sender_task is not asyncio.current_task():
            self.sender_task.cancel()
            await asyncio.gather(self.sender_task, return_exceptions=True)
        self.delivery.reset()
        self.history.clear()
        await self._close_transport()

    async def _pump(self):
        pool = ThreadPoolExecutor(1, "DXGI")
        worker = CaptureWorker(self.bridge.adapter, self.bridge.capture_factory)
        try:
            while self.owns():
                if self.reset and self.reset_after > time.monotonic():
                    await asyncio.sleep(min(0.15, self.reset_after - time.monotonic()))
                    continue
                started = time.monotonic()
                reset, self.reset = self.reset, False
                try:
                    sample = await self.loop.run_in_executor(pool, worker.poll, reset)
                    if time.monotonic() - started >= FRESH:
                        raise RuntimeError("Capture stalled")
                except (OSError, RuntimeError, ValueError) as exc:
                    # Only allow fixed labels into the browser diagnostic log.
                    reason = {
                        "desktop_unavailable": "当前桌面不可用",
                        "dxgi_desktop_changed": "桌面或会话发生变化",
                        "mss_baseline_failed": "备用截图失败",
                        "mss_baseline_invalid": "备用截图尺寸或格式无效",
                        "Expected a full first sample": "缺少完整基帧",
                        "Capture stalled": "采集超时",
                    }.get(str(exc), "无法读取桌面")
                    self.trace.add(
                        "桌面捕获异常", reason + " · 正在重建采集器", error=True
                    )
                    self.request_reset("采集异常")
                    self.sample_ready.set()
                    await asyncio.sleep(0.4)
                    continue
                if self.reset or not self.owns():
                    continue
                (
                    device,
                    focus,
                    patches,
                    pointer,
                    full,
                    keyboard,
                    damage,
                    initial,
                    hits,
                ) = sample
                if initial:
                    source = getattr(worker.source, "baseline_source", None)
                    detail = {"mss": "DXGI 未呈帧 · MSS 备用截图", "dxgi": "DXGI"}.get(
                        source, "完整桌面"
                    )
                    self.trace.add(
                        "桌面捕获成功",
                        f"{detail} · {(time.monotonic() - started) * 1000:.0f} ms",
                    )
                self.polls += 1
                previous = self.frame
                latest = self.history.latest
                changed_focus = (
                    not previous
                    or not latest
                    or focus != previous.focus
                    or keyboard != latest.keyboard
                    or hits != latest.hits
                )
                screen = device["screen"]
                fresh_base = (
                    initial or reset or not previous or not previous.matches(device)
                )
                if fresh_base and not full:
                    self.request_reset("布局变化")
                    continue
                if fresh_base:
                    self.delivery.reset()
                    self.observation_ready.set()
                if changed_focus or patches:
                    new = Frame(
                        screen,
                        screen,
                        screen["width"],
                        screen["height"],
                        _layout(device),
                        b"",
                        "live",
                        focus,
                        b"",
                        {"nodes": []},
                    )
                    self.sequence += 1
                    new.id = f"{self.id}.{self.sequence}"
                    with self.history.lock:
                        version = self.history.publish(
                            new,
                            self.sequence,
                            self.bridge.now(),
                            keyboard=keyboard,
                            patches=patches,
                            damage=damage,
                            reset=fresh_base,
                            hits=hits,
                        )
                        if self.window_id != version.window_id:
                            self.tree_until = 0
                        elif previous and self.bridge.now() < self.tree_until:
                            new.tree = previous.tree
                        self.window_id = version.window_id
                        self.frame = new
                        self.ack = self.history.ack
                self.poll_started = started
                self.sampled = time.monotonic()
                self.sample_ready.set()
                self.delivery.observe(
                    patches, pointer, bool(patches or changed_focus), full, self.sampled
                )
                # DXGI and the safety index continue to advance while a client
                # decodes, a reliable transport drains or the budget refills.
                interval = 1 / max(15, self.delivery.budget.fps)
                await asyncio.sleep(max(0, interval - (time.monotonic() - started)))
        except Exception as exc:  # noqa: BLE001 - fail closed at the capture task boundary
            # Never log SDP, window text, pixels or user input.
            self.trace.add("桌面采集处理失败", type(exc).__name__, error=True)
            self.bridge.log("stream", "error", reason=type(exc).__name__)
            self.stop()
        finally:
            pool.submit(worker.close)
            pool.shutdown(wait=False)


class LiveStream(ScreenStream):
    connect_timeout = 24

    def __init__(self, bridge, owner, ice_servers, policy):
        super().__init__(bridge, owner)
        self._check_snapshot = None
        self.policy = policy
        self.reservation = None
        self.transport = (
            turn_transport(ice_servers[0]["urls"]) if policy == "relay" else None
        )
        paths = [
            turn_transport(s["urls"]).upper()
            if s["urls"].startswith("turn")
            else "STUN"
            for s in ice_servers
        ]
        self.trace.add("收到信令", f"策略 {policy} · {' / '.join(paths) or 'host'}")
        self.pc = RTCPeerConnection(
            RTCConfiguration(
                iceServers=[RTCIceServer(**s) for s in ice_servers],
                iceTransportPolicy=RTCIceTransportPolicy(policy),
                alwaysNegotiateDataChannels=policy == "relay",
            )
        )
        self.channel = None
        self.pc.on("datachannel", self._open)
        self.pc.on("connectionstatechange", self._connection)
        self.pc.on("icegatheringstatechange", self._gathering)
        self.pc.on("iceconnectionstatechange", self._ice)

    def _is_open(self):
        return bool(
            self.pc.connectionState == "connected"
            and self.channel
            and self.channel.readyState == "open"
        )

    async def _close_transport(self):
        await self.pc.close()

    async def prepare(self):
        # Reserve one allocation before a multi-interface browser can use the
        # entire trial quota. No local description is applied here: the browser
        # still creates the actual offer, and the same ICE gatherer is reused.
        self.trace.add("桌面预分配", self.transport.upper())
        try:
            async with asyncio.timeout(8):
                await self.pc.createOffer()
                gatherer = self.pc.sctp.transport.transport.iceGatherer
                await gatherer.gather()
                ok = any(c.type == "relay" for c in gatherer.getLocalCandidates())
        except (TimeoutError, OSError, RuntimeError, ValueError):
            ok = False
        if not self.owns():
            raise HTTPException(409, "stale_reservation")
        if ok:
            self.reservation = secrets.token_urlsafe(16)
            self.trace.add("桌面中继分配成功", self.transport.upper())
        else:
            self.trace.add("桌面未取得中继候选", self.transport.upper(), error=True)
            self.stop()
        return {"reservation": self.reservation, "diagnostics": self.trace.payload()}

    async def negotiate(self, sdp):
        self.trace.add("浏览器候选", summary(sdp))
        if [line.split()[0] for line in sdp.splitlines() if line.startswith("m=")] != [
            "m=application"
        ]:
            self.trace.add("信令被拒绝", "仅允许 DataChannel", error=True)
            raise HTTPException(422, "invalid_offer")
        try:
            async with asyncio.timeout(12):
                await self.pc.setRemoteDescription(
                    RTCSessionDescription(sdp=sdp, type="offer")
                )
                self.trace.add("已接收 Offer")
                dtls = self.pc.sctp.transport
                dtls.on(
                    "statechange",
                    lambda: self.trace.add(
                        "DTLS", dtls.state, error=dtls.state == "failed"
                    ),
                )
                await self.pc.setLocalDescription(await self.pc.createAnswer())
        except TimeoutError:
            self.trace.add("信令超时", "12 s", error=True)
            raise HTTPException(504, "offer_timeout") from None
        except Exception:  # noqa: BLE001 - aiortc parser failures must not echo SDP
            self.trace.add("信令失败", "无法应用描述或创建应答", error=True)
            raise HTTPException(422, "invalid_offer") from None
        if not self.owns():
            raise HTTPException(423, "no_control")
        answer = self.pc.localDescription.sdp
        self.trace.add("桌面候选", summary(answer))
        mismatch = False
        if self.policy == "relay":
            local, remote = relay_families(answer), relay_families(sdp)
            mismatch = bool(local and remote and local.isdisjoint(remote))
            if mismatch:
                self.trace.add(
                    "中继地址族不匹配",
                    "一端仅 IPv4，另一端仅 IPv6，无可用候选对",
                    error=True,
                )
        if self.policy == "relay" and " typ relay " not in answer:
            self.trace.add(
                "桌面未取得中继候选", "分配未完成或失败，需独立检查 TURN", error=True
            )
        self.trace.add("已生成 Answer")
        if mismatch:
            # No checks can run across disjoint relay address families. Release
            # the allocation now rather than holding it until the watchdog fires.
            self.stop()
        return {
            "sdp": answer,
            "session_id": self.id,
            "familyMismatch": mismatch,
            "diagnostics": self.trace.payload(),
        }

    def _gathering(self):
        self.trace.add("ICE 收集", self.pc.iceGatheringState)

    def _ice(self):
        state = self.pc.iceConnectionState
        self.trace.add("ICE 连接", state, error=state == "failed")

    def _trace_checks(self):
        # aiortc 1.18 doesn't include data-only pairs in pc.getStats(). Treat
        # aioice counters as optional and never serialize the candidate objects.
        if not self.pc.sctp or self.pc.iceConnectionState not in (
            "checking",
            "completed",
            "failed",
        ):
            return
        ice = self.pc.sctp.transport.transport
        stats = getattr(getattr(ice, "_connection", None), "get_statistics", None)
        if not stats:
            return
        pairs = stats()
        counters = (
            len(pairs),
            sum(p.requests_sent for p in pairs),
            sum(p.responses_received for p in pairs),
            sum(p.requests_received for p in pairs),
            sum(p.selected for p in pairs),
        )
        if counters != self._check_snapshot:
            self._check_snapshot = counters
            self.trace.add(
                "候选对连通检查",
                "配对 {} · 请求 {} · 应答 {} · 对端请求 {} · 选中 {}".format(*counters),
            )

    def _connection(self):
        self.trace.add(
            "PeerConnection",
            self.pc.connectionState,
            error=self.pc.connectionState == "failed",
        )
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
            self.trace.add("通道被拒绝", "标签、可靠性或控制权不符", error=True)
            channel.close()
            return
        self.channel = channel
        self.trace.add("DataChannel 已打开")
        self.pinged = time.monotonic()
        channel.on("close", self.stop)
        channel.on("message", self._receive)
        self.start_capture()

    def _receive(self, data):
        try:
            reply = self._control(data)
        except ValueError:
            self.stop()
            return
        if reply and self.channel.bufferedAmount < 262144:
            self.channel.send(reply)

    def transmission_cost(self, length):
        return length + (length + CHUNK - 1) // CHUNK

    def channel_buffered(self):
        return self.channel.bufferedAmount if self.channel else 0

    async def _send(self, data):
        generation = self.delivery.generation
        for pos in range(0, len(data), CHUNK):
            while self.channel.bufferedAmount > 65536:
                if not self.owns() or generation != self.delivery.generation:
                    return
                await asyncio.sleep(0.004)
            if not self.owns() or self.reset or generation != self.delivery.generation:
                return
            end = pos + CHUNK
            flags = (1 if not pos else 0) | (2 if end >= len(data) else 0)
            self.channel.send(bytes([flags | 4]) + data[pos:end])
        self.buffered_bytes = self.channel.bufferedAmount
