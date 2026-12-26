import os
import secrets
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parents[2]


def initialize():
    template = (ROOT / ".env.example").read_text(encoding="utf-8")
    with (ROOT / ".env").open("x", encoding="utf-8") as file:
        file.write(
            template.replace(
                "DOTBRIDGE_PASSWORD=", "DOTBRIDGE_PASSWORD=" + secrets.token_urlsafe(32)
            )
        )


@dataclass(frozen=True)
class Settings:
    password: str = field(repr=False)
    port: int = 8765
    session_ttl: int = 3600
    lease_ttl: int = 90
    frame_ttl: int = 30
    allowed_mail: str | None = None
    cf_tunnel_token: str = field(default="", repr=False)
    cf_hostname: str = ""

    def __post_init__(self):
        if not 24 <= len(self.password.strip()) <= 256:
            raise ValueError(
                "Set a random DOTBRIDGE_PASSWORD (24–256 characters) or run --init"
            )
        if not 1024 <= self.port <= 65535:
            raise ValueError("Invalid port")
        if not (
            1 <= self.frame_ttl <= self.lease_ttl <= 300
            and self.lease_ttl <= self.session_ttl <= 86400
        ):
            raise ValueError("Invalid frame, lease or session lifetime")

    @classmethod
    def load(cls):
        values = {**dotenv_values(ROOT / ".env", interpolate=False), **os.environ}
        return cls(
            password=values.get("DOTBRIDGE_PASSWORD") or "",
            port=int(values.get("DOTBRIDGE_PORT", cls.port)),
            session_ttl=int(values.get("DOTBRIDGE_SESSION_TTL", cls.session_ttl)),
            lease_ttl=int(values.get("DOTBRIDGE_LEASE_TTL", cls.lease_ttl)),
            frame_ttl=int(values.get("DOTBRIDGE_FRAME_TTL", cls.frame_ttl)),
            allowed_mail=values.get("DOTBRIDGE_ALLOWED_MAIL") or None,
            cf_tunnel_token=values.get("DOTBRIDGE_CF_TUNNEL_TOKEN") or "",
            cf_hostname=values.get("DOTBRIDGE_CF_HOSTNAME") or "",
        )
