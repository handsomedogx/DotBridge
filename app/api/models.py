from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.adapters.windows import KEYS


class Body(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Login(Body):
    password: str = Field(max_length=256, repr=False)


class Region(Body):
    x: int
    y: int
    width: int = Field(gt=0)
    height: int = Field(gt=0)


class Snapshot(Body):
    mode: Literal["auto", "raw"] = "auto"
    region: Region | None = None


class BaseAction(Body):
    action_id: str
    frame_id: str = Field(min_length=1, max_length=64)

    @field_validator("action_id")
    @classmethod
    def canonical_uuid(cls, value):
        return str(UUID(value))


class Point(Body):
    x: int
    y: int


class Click(Point):
    type: Literal["click"]
    button: Literal["left", "right", "middle"] = "left"
    count: int = Field(default=1, ge=1, le=2)


class Scroll(Point):
    type: Literal["scroll"]
    steps: int = Field(ge=-20, le=20)

    @field_validator("steps")
    @classmethod
    def nonzero(cls, value):
        if not value:
            raise ValueError("empty scroll")
        return value


class Key(Body):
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


class Text(Body):
    type: Literal["text"]
    text: str = Field(min_length=1, max_length=2000, repr=False)

    @field_validator("text")
    @classmethod
    def printable(cls, value):
        if any(ord(c) < 32 and c not in "\r\n\t" for c in value):
            raise ValueError("control character")
        return value


class Launch(Body):
    type: Literal["launch"]
    app: Literal["calculator", "notepad"]


Step = Annotated[Click | Scroll | Key | Text | Launch, Field(discriminator="type")]


class Execution(BaseAction):
    actions: list[Step] = Field(min_length=1, max_length=8)
    wait_ms: int = Field(default=150, ge=0, le=1000)
    refresh: bool = True

    @field_validator("actions")
    @classmethod
    def safe_batch(cls, steps):
        if len(steps) > 1:
            allowed = set("0123456789") | {
                "add",
                "subtract",
                "multiply",
                "divide",
                "decimal",
            }
            if any(
                not isinstance(step, Key)
                or len(step.keys) != 1
                or step.keys[0] not in allowed
                for step in steps
            ):
                raise ValueError("unsupported batch")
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


class LaunchAction(BaseAction, Launch):
    pass


Action = Annotated[
    ClickAction | ScrollAction | KeyAction | TextAction | LaunchAction,
    Field(discriminator="type"),
]
