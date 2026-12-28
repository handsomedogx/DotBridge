from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.adapters.windows import KEYS


class Body(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Login(Body):
    password: str = Field(max_length=256, repr=False)


class RelayRequest(Body):
    transport: Literal["udp", "tcp", "tls"]


class ScreenOptions(Body):
    sync_protocol: int = Field(default=0, ge=0, le=1)
    profile: Literal["ai", "balanced", "smooth"] = "ai"
    codecs: list[Literal["png", "webp", "h264"]] = Field(
        default_factory=lambda: ["png"], min_length=1, max_length=3
    )


class StreamConnect(ScreenOptions):
    transport: Literal["ws", "http"]


class ScreenPoll(Body):
    session_id: str = Field(min_length=1, max_length=64, repr=False)
    ping: int = Field(ge=0, le=9007199254740991)
    ack: str | None = Field(default=None, min_length=1, max_length=128, repr=False)
    reset: bool = False
    sync_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{8,48}$")

    @model_validator(mode="after")
    def validate_reset(self):
        if self.sync_id is not None and (not self.reset or self.ack):
            raise ValueError("A reset needs its own poll")
        return self


class RelayCancel(Body):
    reservation: str = Field(min_length=1, max_length=64, repr=False)


class Offer(ScreenOptions):
    sdp: str = Field(min_length=1, max_length=30000, repr=False)
    route: Literal["auto", "host", "direct", "relay"] = "auto"
    transport: Literal["udp", "tcp", "tls"] | None = None
    reservation: str | None = Field(
        default=None, min_length=1, max_length=64, repr=False
    )

    @model_validator(mode="after")
    def relay_only(self):
        if self.transport and self.route != "relay":
            raise ValueError("transport requires relay")
        if self.reservation and not self.transport:
            raise ValueError("reservation requires transport")
        return self


class TreeRequest(Body):
    frame_id: str = Field(min_length=1, max_length=64)


class Region(Body):
    x: int
    y: int
    width: int = Field(gt=0)
    height: int = Field(gt=0)


class Snapshot(Body):
    mode: Literal["auto", "raw"] = "auto"
    region: Region | None = None


class ActionReference(Body):
    action_id: str

    @field_validator("action_id")
    @classmethod
    def canonical_uuid(cls, value):
        return str(UUID(value))


class BaseAction(ActionReference):
    frame_id: str = Field(min_length=1, max_length=64)


class Expect(Body):
    text: str | None = Field(default=None, min_length=1, max_length=256, repr=False)
    window: str | None = Field(default=None, min_length=1, max_length=128, repr=False)

    @model_validator(mode="after")
    def not_empty(self):
        if not (self.text or self.window) or any(
            s is not None and not s.strip() for s in (self.text, self.window)
        ):
            raise ValueError("empty expectation")
        return self


class Command(Body):
    expect: Expect | None = None


class Point(Command):
    x: int
    y: int


class Click(Point):
    type: Literal["click"]
    button: Literal["left", "right", "middle"] = "left"
    count: int = Field(default=1, ge=1, le=2)


class Scroll(Point):
    type: Literal["scroll"]
    steps: int = Field(ge=-20, le=20)
    axis: Literal["vertical", "horizontal"] = "vertical"

    @field_validator("steps")
    @classmethod
    def nonzero(cls, value):
        if not value:
            raise ValueError("empty scroll")
        return value


class Move(Point):
    type: Literal["move"]


class Drag(Point):
    type: Literal["drag"]
    to_x: int
    to_y: int
    duration_ms: int = Field(default=300, ge=50, le=1000)
    button: Literal["left", "right"] = "left"


class Key(Command):
    type: Literal["key"]
    keys: list[str] = Field(min_length=1, max_length=4, repr=False)

    @field_validator("keys")
    @classmethod
    def chord(cls, keys):
        modifiers = {"ctrl", "alt", "shift"}
        if (
            len(set(keys)) != len(keys)
            or not set(keys[:-1]) <= modifiers
            or keys[-1] not in KEYS
            or keys[-1] in modifiers
        ):
            raise ValueError("unsupported key combination")
        return keys


class Text(Command):
    type: Literal["text"]
    text: str = Field(min_length=1, max_length=2000, repr=False)

    @field_validator("text")
    @classmethod
    def printable(cls, value):
        if any(ord(c) < 32 and c not in "\r\n\t" for c in value):
            raise ValueError("control character")
        return value


class Element(Command):
    type: Literal["element"]
    element_id: str = Field(min_length=1, max_length=64)
    action: Literal[
        "focus",
        "invoke",
        "toggle",
        "select",
        "expand",
        "collapse",
        "click",
        "set_value",
    ]
    value: str | None = Field(default=None, max_length=2000, repr=False)

    @model_validator(mode="after")
    def value_matches_action(self):
        if (self.action == "set_value") != (self.value is not None):
            raise ValueError("value must match action")
        if self.value is not None:
            Text.printable(self.value)
        return self


class Window(Command):
    type: Literal["window"]
    window_id: str = Field(min_length=1, max_length=64)


Step = Annotated[
    Click | Scroll | Key | Text | Move | Drag | Window | Element,
    Field(discriminator="type"),
]


class Execution(BaseAction):
    actions: list[Step] = Field(min_length=1, max_length=8)
    wait_ms: int = Field(default=150, ge=0, le=1000)
    refresh: bool = True

    @field_validator("actions")
    @classmethod
    def safe_batch(cls, steps):
        if len(steps) > 1 and any(isinstance(step, Window) for step in steps):
            raise ValueError("window switch must stand alone")
        return steps


# Keep the flat v1 wire format, using exactly the same allowlist and validators.
class ClickAction(BaseAction, Click):
    pass


class ScrollAction(BaseAction, Scroll):
    pass


class KeyAction(BaseAction, Key):
    pass


class TextAction(BaseAction, Text):
    pass


Action = Annotated[
    ClickAction | ScrollAction | KeyAction | TextAction,
    Field(discriminator="type"),
]
