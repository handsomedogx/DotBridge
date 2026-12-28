"""Server-only Cloudflare Realtime TURN credential exchange."""

import json
import time
from dataclasses import replace
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener

from app.core.config import Settings

# Use only endpoints Cloudflare actually issued. Order by verified full-frame
# delivery on the test network, rather than allocation success alone.
_STUN = "stun:stun.cloudflare.com:3478"
_UDP = (
    "turn:turn.cloudflare.com:3478?transport=udp",
    "turn:turn.cloudflare.com:443?transport=udp",
)
_TCP = (
    "turn:turn.cloudflare.com:80?transport=tcp",
    "turn:turn.cloudflare.com:3478?transport=tcp",
)
_TLS = (
    "turns:turn.cloudflare.com:5349?transport=tcp",
    "turns:turn.cloudflare.com:443?transport=tcp",
)


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class TurnIssueError(RuntimeError):
    """Only local, fixed codes may reach HTTP responses or logs."""


def resolve_turn(settings: Settings) -> Settings:
    if not settings.cf_turn_key_id:
        return settings
    started = int(time.time())
    ttl = settings.session_ttl + 300
    url = (
        "https://rtc.live.cloudflare.com/v1/turn/keys/"
        f"{settings.cf_turn_key_id}/credentials/generate-ice-servers"
    )
    req = Request(
        url,
        data=json.dumps({"ttl": ttl}).encode("ascii"),
        headers={"Content-Type": "application/json", "User-Agent": "DotBridge/6.0"},
    )
    req.add_unredirected_header(
        "Authorization", "Bearer " + settings.cf_turn_key_api_token
    )
    try:
        with build_opener(_NoRedirect()).open(req, timeout=6) as response:
            if response.status not in (200, 201):
                raise TurnIssueError("cf_turn_unavailable")
            raw = response.read(65537)
    except HTTPError as exc:
        exc.close()
        raise TurnIssueError(
            "cf_turn_auth" if exc.code in (401, 403) else "cf_turn_unavailable"
        ) from None
    except (OSError, HTTPException):
        raise TurnIssueError("cf_turn_unavailable") from None
    try:
        if len(raw) > 65536:
            raise ValueError
        entries = json.loads(raw)["iceServers"]
        if not isinstance(entries, list):
            raise TypeError
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            urls = entry.get("urls")
            if isinstance(urls, str):
                urls = [urls]
            user, password = entry.get("username"), entry.get("credential")
            if not isinstance(urls, list) or not all(
                isinstance(v, str)
                and v
                and v not in (settings.cf_turn_key_id, settings.cf_turn_key_api_token)
                for v in (user, password)
            ):
                continue
            udp, tcp, tls = (
                next((u for u in choices if u in urls), "")
                for choices in (_UDP, _TCP, _TLS)
            )
            if any((udp, tcp, tls)):
                return replace(
                    settings,
                    cf_turn_key_id="",
                    cf_turn_key_api_token="",
                    stun_url=_STUN,
                    turn_url=udp,
                    turn_tcp_url=tcp,
                    turn_tls_url=tls,
                    turn_user=user,
                    turn_credential=password,
                    turn_expires_at=started + ttl - 30,
                )
    except (ValueError, KeyError, TypeError, RecursionError):
        raise TurnIssueError("cf_turn_invalid_response") from None
    raise TurnIssueError("cf_turn_invalid_response")
