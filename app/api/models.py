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


class Point(BaseAction):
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


class Key(BaseAction):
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


class Text(BaseAction):
    type: Literal["text"]
    text: str = Field(min_length=1, max_length=2000, repr=False)

    @field_validator("text")
    @classmethod
    def printable(cls, value):
        if any(ord(c) < 32 and c not in "\r\n\t" for c in value):
            raise ValueError("control character")
        return value


class Launch(BaseAction):
    type: Literal["launch"]
    app: Literal["calculator", "notepad"]


Action = Annotated[Click | Scroll | Key | Text | Launch, Field(discriminator="type")]
