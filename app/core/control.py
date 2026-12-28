"""One desktop, one exclusive lease, one current frame. Calls are serialized by the API."""

import math
import secrets
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime

from fastapi import HTTPException

from app.api.models import (
    Action,
    BaseAction,
    Click,
    Drag,
    Element,
    Key,
    Move,
    Point,
    Scroll,
    Snapshot,
    Step,
    Text,
    Window,
)
from app.core.config import Settings
from app.core.ice_trace import IceTrace
from app.core.screen import Frame, capture_frame
from app.core.targets import TargetRejected, target_region


@dataclass(eq=False)
class Session:
    origin: str
    csrf: str
    expires: float
    receipts: dict[str, dict] = field(default_factory=dict, repr=False)
    streaming: bool = True
    ice_trace: IceTrace | None = field(default=None, repr=False)
    turn_settings: Settings | None = field(default=None, repr=False)


class Bridge:
    def __init__(self, settings: Settings, adapter, clock, *, legacy_snapshots=False):
        self.config = settings
        self.adapter = adapter
        self.now = clock
        self.sessions: dict[str, Session] = {}
        self.failures = deque()
        self.logs = deque(maxlen=80)
        self.owner: Session | None = None
        self.until = 0
        self.frame: Frame | None = None
        self.observation: Frame | None = None
        self.observation_until = 0
        self.frame_until = 0
        self.used: dict[str, float] = {}
        self.active: str | None = None
        self.window_choices: dict[str, dict] = {}
        self.window_until = 0
        self.copy_grant: tuple[str, int, float] | None = None
        self.live = None
        self.capture_factory = None
        self.legacy_snapshots = legacy_snapshots
        self.desktop_available = lambda: True

    def log(
        self, event: str, outcome="ok", *, elapsed_ms=None, image_bytes=0, reason=None
    ):
        # Never store caller-provided parameters, keys, text, tokens or images.
        self.logs.appendleft(
            {
                "time": datetime.now().strftime("%H:%M:%S"),
                "event": event,
                "outcome": outcome,
                "elapsed_ms": elapsed_ms,
                "image_bytes": image_bytes,
                "reason": reason,
            }
        )

    def clear(self, reason: str):
        if self.live:
            self.live.stop()
            self.live = None
        if self.owner:
            self.owner.ice_trace = None
            self.owner.turn_settings = None
        self.active = None
        self.window_choices.clear()
        self.copy_grant = None
        self.owner = self.frame = self.observation = None
        self.until = self.frame_until = self.observation_until = 0
        self.log(reason)

    def expire(self):
        now = self.now()
        if self.owner and now >= self.until:
            self.clear("expired")
        if now >= self.frame_until:
            self.frame = None
        if now >= self.observation_until:
            self.observation = None
        if now >= self.window_until:
            self.window_choices.clear()
        if self.copy_grant and now >= self.copy_grant[2]:
            self.copy_grant = None
        for sid, session in list(self.sessions.items()):
            if now >= session.expires:
                del self.sessions[sid]
        while self.used and next(iter(self.used.values())) <= now:
            self.used.pop(next(iter(self.used)))

    def login(self, password, origin, previous):
        self.expire()
        now = self.now()
        while self.failures and self.failures[0] <= now - 60:
            self.failures.popleft()
        if len(self.failures) >= 8:
            raise HTTPException(429, "rate_limit")
        if not self.config.password_matches(password):
            self.failures.append(now)
            raise HTTPException(401, "invalid_password")
        old = self.sessions.get(previous)
        if old and old.origin == origin:
            self.logout(previous)
        if len(self.sessions) >= 24:
            raise HTTPException(429, "session_limit")
        sid = secrets.token_urlsafe(32)
        session = Session(
            origin,
            secrets.token_urlsafe(32),
            now + self.config.session_ttl,
            streaming=not self.legacy_snapshots,
        )
        self.sessions[sid] = session
        self.log("login")
        return sid, session

    def logout(self, sid):
        if self.sessions.pop(sid) is self.owner:
            self.clear("release")
        self.log("logout")

    def lease(self, session):
        return {
            "state": "mine"
            if self.owner is session
            else ("busy" if self.owner else "free"),
            "seconds": max(0, math.ceil(self.until - self.now())),
        }

    def control(self, session, command):
        if command == "stop":
            self.clear("stop")
        elif command == "release":
            self.require_owner(session)
            self.clear("release")
        elif command == "acquire":
            if not self.desktop_available():
                raise HTTPException(503, "desktop_unavailable")
            if self.owner and self.owner is not session:
                raise HTTPException(423, "locked")
            self.owner = session
            self.until = min(self.now() + self.config.lease_ttl, session.expires)
            self.log("acquire")
        return self.lease(session)

    def require_owner(self, session):
        self.expire()
        if not self.desktop_available():
            raise HTTPException(503, "desktop_unavailable")
        if self.owner is not session:
            raise HTTPException(423, "no_control")

    def renew(self, session):
        self.require_owner(session)
        self.until = min(self.now() + self.config.lease_ttl, session.expires)

    def renew_live(self, session, frame_id):
        # This path can only extend the existing owner's lease. An old post
        # cannot reacquire after expiry, survive a replacement stream or move
        # across a reset (which discards all prior frame acknowledgements).
        self.require_owner(session)
        live = self.live
        if (
            not live
            or live.owner is not session
            or not live.healthy()
            or not live.ack
            or not frame_id.startswith(live.id + ".")
        ):
            raise HTTPException(409, "stale_frame")
        live.history.lookup(frame_id, self.now())
        self.renew(session)
        return self.lease(session)

    def screen(self, session, options: Snapshot, *, observe=False):
        self.require_owner(session)
        if session.streaming and not observe:
            raise HTTPException(409, "stale_frame")
        if self.active:
            raise HTTPException(409, "in_progress")
        region = options.region.model_dump() if options.region else None
        started = time.perf_counter()
        deadline = self.now() + self.config.frame_ttl
        try:
            frame = capture_frame(
                self.adapter,
                self.adapter.device(),
                "raw" if observe else options.mode,
                region,
                with_tree=not observe,
            )
        except ValueError:
            raise HTTPException(422, "invalid_region") from None
        self.require_owner(session)
        if self.now() >= deadline or not frame.matches(self.adapter.device()):
            raise HTTPException(409, "stale_frame")
        self.renew(session)
        if observe:
            self.observation = frame
            self.observation_until = min(deadline, self.until)
        else:
            self.frame = frame
            self.frame_until = min(deadline, self.until)
        elapsed = round((time.perf_counter() - started) * 1000)
        self.log(
            "observe" if observe else "screen",
            elapsed_ms=elapsed,
            image_bytes=len(frame.data),
        )
        return {
            **frame.payload(),
            "seconds": 0 if observe else self.frame_until - self.now(),
            "control": self.lease(session),
            "elapsed_ms": elapsed,
        }

    def windows(self, session):
        self.require_owner(session)
        if self.active:
            raise HTTPException(409, "in_progress")
        self.window_choices = {
            secrets.token_urlsafe(12): w for w in self.adapter.windows()
        }
        self.window_until = min(self.now() + self.config.frame_ttl, self.until)
        return {
            "windows": [
                {
                    "window_id": token,
                    **{k: w[k] for k in ("title", "active", "minimized", "rect")},
                }
                for token, w in self.window_choices.items()
            ]
        }

    def clipboard(self, session, action_id):
        self.require_owner(session)
        if not self.copy_grant or self.copy_grant[0] != action_id or self.active:
            raise HTTPException(409, "clipboard_unavailable")
        _, version, _ = self.copy_grant
        self.copy_grant = None
        try:
            if self.adapter.clipboard_sequence() != version:
                raise ValueError
            return {"text": self.adapter.read_clipboard(version)}
        except (OSError, ValueError):
            raise HTTPException(409, "clipboard_unavailable") from None

    def image(self, session, frame_id):
        self.require_owner(session)
        for frame in (self.frame, self.observation):
            if frame and frame.id == frame_id:
                return frame
        raise HTTPException(404, "frame_unavailable")

    def resolve(self, frame, action):
        if isinstance(action, Point):
            try:
                if isinstance(action, Drag):
                    frame.point(action.to_x, action.to_y)
                return frame.point(action.x, action.y)
            except ValueError:
                raise HTTPException(422, "invalid_point") from None
        if isinstance(action, Element):
            node = next(
                (n for n in frame.tree["nodes"] if n["id"] == action.element_id), None
            )
            if (
                not node
                or not node["state"]["enabled"]
                or node["state"]["password"]
                or action.action not in node["actions"]
            ):
                raise HTTPException(409, "element_changed")
            return node
        if isinstance(action, Window):
            target = self.window_choices.get(action.window_id)
            if target is None:
                raise HTTPException(409, "window_changed")
            return target
        return None

    def reserve(self, session, request: BaseAction, action: Step):
        self.require_owner(session)
        if request.action_id in self.used:
            raise HTTPException(409, "duplicate_action")
        if self.active:
            raise HTTPException(409, "in_progress")
        frame = self.frame
        if session.streaming:
            if not self.live or not hasattr(request, "actions"):
                raise HTTPException(409, "stale_frame")
            frame = self.live.checked(request.frame_id)
        elif (
            frame is None
            or frame.id != request.frame_id
            or self.now() >= self.frame_until
        ):
            raise HTTPException(409, "stale_frame")
        elif not frame.matches(self.adapter.device()) or self.now() >= self.frame_until:
            self.frame = None
            raise HTTPException(409, "stale_frame")
        # Validate the entire plan before the first irreversible input.
        for step in getattr(request, "actions", [action]):
            target = self.resolve(frame, step)
            if session.streaming:
                self.live.verify_target(frame, step, target)
        self.copy_grant = None
        # Reserve before dispatch. A partially sent Windows input must never be retried.
        self.used[request.action_id] = self.now() + self.config.session_ttl
        session.receipts[request.action_id] = {
            "action_id": request.action_id,
            "status": "pending",
            "reason": None,
            "completed": 0,
            "total": len(request.actions) if hasattr(request, "actions") else 1,
            "physical": None,
            "elapsed_ms": 0,
            "frame_id": frame.id if session.streaming else None,
            "sent": None,
            "captured": False,
            "goal": "unverified",
            "image_bytes": 0,
        }
        return frame

    def dispatch(
        self, action: Step, frame: Frame, target, cancelled=None, final_check=None
    ):
        if not self.desktop_available():
            raise HTTPException(503, "desktop_unavailable")
        try:
            if isinstance(action, Click):
                self.adapter.click(*target, action.button, action.count)
            elif isinstance(action, Scroll):
                self.adapter.scroll(*target, action.steps, action.axis)
            elif isinstance(action, Move):
                self.adapter.move(*target)
            elif isinstance(action, Drag):
                self.adapter.drag(
                    *target,
                    *frame.point(action.to_x, action.to_y),
                    action.duration_ms,
                    action.button,
                    cancelled=cancelled,
                )
            elif isinstance(action, Key):
                self.adapter.key(action.keys)
            elif isinstance(action, Text):
                self.adapter.type_text(action.text)
            elif isinstance(action, Element):
                if (
                    final_check
                    and getattr(self.adapter, "supports_element_final_check", False)
                    is True
                ):
                    self.adapter.element(
                        frame.focus, target, action.action, action.value, final_check
                    )
                else:
                    self.adapter.element(
                        frame.focus, target, action.action, action.value
                    )
            elif isinstance(action, Window):
                self.adapter.switch_window(target)
        except InterruptedError:
            raise HTTPException(409, "stopped") from None
        except ValueError as exc:
            reason = (
                "element_changed"
                if isinstance(action, Element)
                else "window_changed"
                if isinstance(action, Window)
                else "invalid_point"
            )
            if frame.mode == "live":
                if isinstance(action, Element) and str(exc) in (
                    "element_occluded",
                    "focus_changed",
                ):
                    reason = str(exc)
                raise TargetRejected(
                    reason, target_region(frame, action, target)
                ) from None
            raise HTTPException(409, reason) from None
        except (OSError, RuntimeError):
            self.frame = None
            raise HTTPException(503, "action_failed") from None

    def execute(self, session, action: Action):
        """Original single-action API. The caller controls the capture cycle."""
        started = time.perf_counter()
        if action.expect:
            raise HTTPException(422, "invalid_input")
        frame = self.reserve(session, action, action)
        point = self.resolve(frame, action)
        receipt = session.receipts[action.action_id]
        receipt.update(status="unknown", reason="action_failed")
        try:
            self.dispatch(action, frame, point)
            receipt.update(
                status="sent", reason=None, completed=1, physical=point, sent=True
            )
            self.renew(session)
        finally:
            receipt["elapsed_ms"] = round((time.perf_counter() - started) * 1000)
            self.log(
                action.type,
                "ok" if receipt["sent"] else "error",
                elapsed_ms=receipt["elapsed_ms"],
                reason=receipt["reason"],
            )
        return {"status": "sent", "action_id": action.action_id, "physical": point}
