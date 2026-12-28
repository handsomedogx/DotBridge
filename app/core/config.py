import os
import re
import secrets
import time
from dataclasses import dataclass, field
from pathlib import Path

from aiortc.rtcicetransport import parse_stun_turn_uri
from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parents[2]


def turn_transport(url):
    """Classify the client-to-relay transport independently of ICE's UDP candidate."""
    try:
        parsed = parse_stun_turn_uri(url)
    except ValueError:
        raise ValueError("Invalid TURN endpoint") from None
    if parsed["scheme"] == "turns" and parsed["transport"] == "tcp":
        return "tls"
    if parsed["scheme"] == "turn" and parsed["transport"] in ("udp", "tcp"):
        return parsed["transport"]
    raise ValueError("Unsupported TURN transport")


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
    port: int = 18765
    session_ttl: int = 3600
    lease_ttl: int = 300
    frame_ttl: int = 30
    allowed_mail: str | None = None
    cf_tunnel_token: str = field(default="", repr=False)
    cf_hostname: str = ""
    cf_turn_key_id: str = field(default="", repr=False)
    cf_turn_key_api_token: str = field(default="", repr=False)
    stun_url: str = ""
    turn_url: str = ""
    turn_tcp_url: str = ""
    turn_tls_url: str = ""
    turn_user: str = field(default="", repr=False)
    turn_credential: str = field(default="", repr=False)
    turn_expires_at: int = 0
    ice_policy: str = "all"
    portable: bool = False
    rtc_enabled: bool | None = None
    default_mode: str = "ai"
    recover: bool = True

    def password_matches(self, password):
        if self.portable:
            from app.portable.store import verify_password

            return verify_password(password, self.password)
        return secrets.compare_digest(password.encode(), self.password.encode())

    def ice_servers(self):
        if self.cf_turn_key_id:
            # The account key is never an ICE username/password. Ignore legacy
            # settings until authenticated issuance supplies short-lived data.
            return [{"urls": "stun:stun.cloudflare.com:3478"}]
        servers = []
        if self.stun_url:
            servers.append({"urls": self.stun_url})
        if not self.turn_expires_at or time.time() < self.turn_expires_at:
            for url in self.turn_endpoints().values():
                servers.append(
                    {
                        "urls": url,
                        "username": self.turn_user,
                        "credential": self.turn_credential,
                    }
                )
        return servers

    def turn_endpoints(self):
        urls = {}
        for url, expected in (
            (self.turn_url, None),
            (self.turn_tcp_url, "tcp"),
            (self.turn_tls_url, "tls"),
        ):
            if not url:
                continue
            transport = turn_transport(url)
            if expected and expected != transport:
                raise ValueError("Mismatched TURN transport")
            urls[transport] = url
        return urls

    def ice_plan(self, route="auto", transport=None):
        # A relay-only installation must never disclose a host candidate.
        if self.ice_policy == "relay":
            route = "relay"
        servers = self.ice_servers()
        if route == "host":
            return [], "all"
        if route == "direct":
            return [s for s in servers if s["urls"].startswith("stun:")], "all"
        if route == "relay":
            turns = [
                s
                for s in servers
                if s["urls"].startswith(("turn:", "turns:"))
                and (transport is None or turn_transport(s["urls"]) == transport)
            ]
            if not turns:
                raise ValueError("turn_unavailable")
            # aiortc uses the first TURN URI. Never let the advertised transport
            # diverge from the actual allocation selected for this attempt.
            return turns[:1], "relay"
        return servers, "all"

    def __post_init__(self):
        if self.rtc_enabled is None:
            object.__setattr__(self, "rtc_enabled", not self.portable)
        if (self.cf_turn_key_id or self.cf_turn_key_api_token) and (
            not re.fullmatch(r"[a-fA-F0-9]{32}", self.cf_turn_key_id)
            or not re.fullmatch(r"[!-~]{1,1024}", self.cf_turn_key_api_token)
        ):
            raise ValueError("Set both Cloudflare TURN key ID and TURN key secret")
        if self.turn_expires_at < 0:
            raise ValueError("Invalid TURN expiry")
        if self.ice_policy not in ("all", "relay") or (
            self.ice_policy == "relay"
            and not self.cf_turn_key_id
            and not self.turn_endpoints()
        ):
            raise ValueError("Invalid ICE policy or TURN missing")
        if self.stun_url and not self.stun_url.startswith("stun:"):
            raise ValueError("Invalid STUN URL")
        if self.turn_endpoints() and not (self.turn_user and self.turn_credential):
            raise ValueError("Missing TURN URL or credentials")
        if not 24 <= len(self.password.strip()) <= 256:
            raise ValueError(
                "Set a random DOTBRIDGE_PASSWORD (24–256 characters) or run --init"
            )
        if not 1024 <= self.port <= 65535:
            raise ValueError("Invalid port")
        if not (
            1 <= self.frame_ttl <= min(self.lease_ttl, 300)
            and self.lease_ttl <= 1800
            and self.lease_ttl <= self.session_ttl <= 86400
        ):
            raise ValueError("Invalid frame, lease or session lifetime")

    @classmethod
    def load(cls):
        values = {**dotenv_values(ROOT / ".env", interpolate=False), **os.environ}
        key_id = (values.get("DOTBRIDGE_CF_TURN_KEY_ID") or "").strip()
        secret = (values.get("DOTBRIDGE_CF_TURN_KEY_API_TOKEN") or "").strip()
        if key_id or secret:
            # Avoid retaining a trial server or its expiry in the active plan.
            values = {
                k: v for k, v in values.items() if not k.startswith("DOTBRIDGE_TURN_")
            }
        return cls(
            cf_turn_key_id=key_id,
            cf_turn_key_api_token=secret,
            password=values.get("DOTBRIDGE_PASSWORD") or "",
            port=int(values.get("DOTBRIDGE_PORT", cls.port)),
            session_ttl=int(values.get("DOTBRIDGE_SESSION_TTL", cls.session_ttl)),
            lease_ttl=int(values.get("DOTBRIDGE_LEASE_TTL", cls.lease_ttl)),
            frame_ttl=int(values.get("DOTBRIDGE_FRAME_TTL", cls.frame_ttl)),
            allowed_mail=values.get("DOTBRIDGE_ALLOWED_MAIL") or None,
            cf_tunnel_token=values.get("DOTBRIDGE_CF_TUNNEL_TOKEN") or "",
            cf_hostname=values.get("DOTBRIDGE_CF_HOSTNAME") or "",
            stun_url=values.get("DOTBRIDGE_STUN_URL") or "",
            turn_url=values.get("DOTBRIDGE_TURN_URL") or "",
            turn_tcp_url=values.get("DOTBRIDGE_TURN_TCP_URL") or "",
            turn_tls_url=values.get("DOTBRIDGE_TURN_TLS_URL") or "",
            turn_user=values.get("DOTBRIDGE_TURN_USER") or "",
            turn_credential=values.get("DOTBRIDGE_TURN_CREDENTIAL") or "",
            turn_expires_at=int(values.get("DOTBRIDGE_TURN_EXPIRES_AT") or 0),
            ice_policy=values.get("DOTBRIDGE_ICE_POLICY") or "all",
        )
