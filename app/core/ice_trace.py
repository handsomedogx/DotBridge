"""Bounded connection milestones. Do not retain SDP, endpoints or desktop data."""

import ipaddress
import logging
import secrets
import time
from datetime import datetime

logger = logging.getLogger("uvicorn.error")
TYPES = ("host", "srflx", "prflx", "relay")


def relay_families(sdp):
    versions = set()
    for line in sdp.splitlines():
        fields = line.split()
        if (
            line.startswith("a=candidate:")
            and len(fields) >= 8
            and fields[6:8] == ["typ", "relay"]
        ):
            try:
                versions.add(ipaddress.ip_address(fields[4]).version)
            except ValueError:
                continue
    return versions


def summary(sdp):
    counts = {kind: 0 for kind in TYPES}
    families = {"IPv4": 0, "IPv6": 0, "mDNS": 0}
    transports = {"udp": 0, "tcp": 0}
    for line in sdp.splitlines():
        if line.startswith("a=candidate:"):
            fields = line.split()
            if len(fields) >= 8 and fields[6] == "typ" and fields[7] in counts:
                counts[fields[7]] += 1
                if fields[2].lower() in transports:
                    transports[fields[2].lower()] += 1
                try:
                    families["IPv" + str(ipaddress.ip_address(fields[4]).version)] += 1
                except ValueError:
                    if fields[4].lower().endswith(".local"):
                        families["mDNS"] += 1
    return " ".join(
        f"{k}={v}"
        for k, v in {**counts, **families, **transports}.items()
        if v or k in TYPES
    )


class IceTrace:
    """One private diagnostic stream for one control holder's latest negotiation."""

    def __init__(self):
        self.started = time.monotonic()
        self.ref = secrets.token_hex(4)  # unrelated to the stream ID and login
        self.events = []
        self.seen = set()
        self.sequence = 0

    def add(self, event, detail="", *, error=False, once=False):
        # All call sites pass fixed labels, counts and protocol state enums only.
        if once and event in self.seen:
            return
        self.seen.add(event)
        self.sequence += 1
        if len(self.events) >= 64:
            self.events.pop(0)
        elapsed = round((time.monotonic() - self.started) * 1000)
        self.events.append(
            {
                "seq": self.sequence,
                "at": datetime.now().strftime("%H:%M:%S"),
                "elapsed": elapsed,
                "event": event,
                "detail": detail,
                "error": error,
            }
        )
        logger.info(
            "ICE %s +%dms %s %s %s",
            self.ref,
            elapsed,
            "error" if error else "event",
            event,
            detail,
        )

    def payload(self):
        return {"ref": self.ref, "events": self.events.copy()}
