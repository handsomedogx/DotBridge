"""One desktop, one exclusive lease, one current frame. Calls are serialized by the API."""

import math
import secrets
from collections import deque
from dataclasses import dataclass
from datetime import datetime

from fastapi import HTTPException

from app.api.models import Action, Click, Key, Launch, Point, Scroll, Snapshot, Text
from app.core.config import Settings
from app.core.screen import Frame, capture_frame


@dataclass(eq=False)
class Session:
    origin: str
    csrf: str
    expires: float


class Bridge:
    def __init__(self, settings: Settings, adapter, clock):
        self.config = settings
        self.adapter = adapter
        self.now = clock
        self.sessions: dict[str, Session] = {}
        self.failures = deque()
        self.logs = deque(maxlen=80)
        self.owner: Session | None = None
        self.until = 0
        self.frame: Frame | None = None
        self.frame_until = 0
        self.used: dict[str, float] = {}

    def log(self, event: str, outcome="ok"):
        # Never store caller-provided parameters, keys, text, tokens or images.
        self.logs.appendleft(
            {
                "time": datetime.now().strftime("%H:%M:%S"),
                "event": event,
                "outcome": outcome,
            }
        )

    def clear(self, reason: str):
        self.owner = self.frame = None
        self.until = self.frame_until = 0
        self.log(reason)

    def expire(self):
        now = self.now()
        if self.owner and now >= self.until:
            self.clear("expired")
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
        if not secrets.compare_digest(password.encode(), self.config.password.encode()):
            self.failures.append(now)
            raise HTTPException(401, "invalid_password")
        old = self.sessions.get(previous)
        if old and old.origin == origin:
            self.logout(previous)
        if len(self.sessions) >= 24:
            raise HTTPException(429, "session_limit")
        sid = secrets.token_urlsafe(32)
        session = Session(
            origin, secrets.token_urlsafe(32), now + self.config.session_ttl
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
            if self.owner and self.owner is not session:
                raise HTTPException(423, "locked")
            self.owner = session
            self.until = min(self.now() + self.config.lease_ttl, session.expires)
            self.log("acquire")
        return self.lease(session)

    def require_owner(self, session):
        self.expire()
        if self.owner is not session:
            raise HTTPException(423, "no_control")

    def screen(self, session, options: Snapshot):
        self.require_owner(session)
        region = options.region.model_dump() if options.region else None
        self.frame = None
        self.frame_until = min(self.now() + self.config.frame_ttl, self.until)
        try:
            frame = capture_frame(
                self.adapter, self.adapter.device(), options.mode, region
            )
        except ValueError:
            raise HTTPException(422, "invalid_region") from None
        self.require_owner(session)
        if self.now() >= self.frame_until or not frame.matches(self.adapter.device()):
            raise HTTPException(409, "stale_frame")
        self.frame = frame
        self.log("screen")
        return {**frame.payload(), "seconds": self.frame_until - self.now()}

    def execute(self, session, action: Action):
        self.require_owner(session)
        if action.action_id in self.used:
            raise HTTPException(409, "duplicate_action")
        frame = self.frame
        if (
            frame is None
            or frame.id != action.frame_id
            or self.now() >= self.frame_until
        ):
            raise HTTPException(409, "stale_frame")
        if not frame.matches(self.adapter.device()) or self.now() >= self.frame_until:
            self.frame = None
            raise HTTPException(409, "stale_frame")
        point = None
        if isinstance(action, Point):
            try:
                point = frame.point(action.x, action.y)
            except ValueError:
                raise HTTPException(422, "invalid_point") from None

        # Reserve before dispatch. A partially sent Windows input must never be retried.
        self.used[action.action_id] = self.now() + self.config.session_ttl
        try:
            if isinstance(action, Click):
                self.adapter.click(*point, action.button, action.count)
            elif isinstance(action, Scroll):
                self.adapter.scroll(*point, action.steps)
            elif isinstance(action, Key):
                self.adapter.key(action.keys)
            elif isinstance(action, Text):
                self.adapter.type_text(action.text)
            elif isinstance(action, Launch):
                self.adapter.launch(action.app)
        except (OSError, RuntimeError, ValueError):
            self.log(action.type, "error")
            self.frame = None
            raise HTTPException(503, "action_failed") from None
        self.log(action.type)
        return {"status": "sent", "action_id": action.action_id, "physical": point}
