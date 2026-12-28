"""One independent TURN allocation test. No WebRTC peer or desktop is created."""

import asyncio
import ipaddress
import json
import logging
import socket
import ssl
import sys
import time
from contextlib import contextmanager, suppress

from aioice import stun, turn
from aiortc import RTCIceServer
from aiortc.rtcicetransport import connection_kwargs

from app.core.cloudflare_turn import resolve_turn
from app.core.config import Settings

MODES = {"udp": ("udp", False), "tcp": ("tcp", False), "tls": ("tcp", True)}
TIMEOUT = 8


def _failure(exc):
    # Only fixed tags and numerical codes may cross this boundary. Even a
    # server's TURN reason phrase or an SSL exception can contain hostnames.
    code = None
    if isinstance(exc, stun.TransactionFailed):
        name, code = "turn_rejected", exc.response.error_code
    elif isinstance(exc, (TimeoutError, stun.TransactionTimeout)):
        name = "timeout"
    elif isinstance(exc, ssl.SSLCertVerificationError):
        name, code = "certificate", getattr(exc, "verify_code", None)
    elif isinstance(exc, OSError):
        code = getattr(exc, "winerror", None) or exc.errno
        if isinstance(exc, ssl.SSLError):
            name = "tls"
        elif isinstance(exc, socket.gaierror):
            name = "dns"
        elif isinstance(exc, ConnectionRefusedError):
            name = "refused"
        elif isinstance(exc, ConnectionResetError):
            name = "reset"
        else:
            name = "network"
    elif isinstance(exc, (ValueError, KeyError)):
        name = "invalid_configuration_or_response"
    else:
        name = "unexpected"
    return {"error": name, "code": code if type(code) is int else None}


@contextmanager
def _step(report, name):
    entry = {"stage": name, "ok": False}
    report["steps"].append(entry)
    started = time.perf_counter()
    try:
        yield entry
        entry["ok"] = True
    except Exception as exc:
        entry.update(_failure(exc))
        raise
    finally:
        entry["elapsed_ms"] = round((time.perf_counter() - started) * 1000)


def _public(address):
    ip = ipaddress.ip_address(address[0])
    return ip.is_global and not ip.is_multicast


async def _dial(report, host, port, tls):
    # Preserve the original DNS name through TLS for SNI and verification.
    writer = None
    try:
        with _step(report, "tcp") as entry:
            async with asyncio.timeout(TIMEOUT):
                _, writer = await asyncio.open_connection(host, port)
                entry["public"] = _public(writer.get_extra_info("peername"))
        if tls:
            with _step(report, "tls"):
                async with asyncio.timeout(TIMEOUT):
                    await writer.start_tls(
                        ssl.create_default_context(), server_hostname=host
                    )
    finally:
        if writer:
            with suppress(OSError, TimeoutError):
                writer.close()
                await asyncio.wait_for(writer.wait_closed(), 2)


class _Receiver(asyncio.DatagramProtocol):
    def __init__(self):
        self.closed = asyncio.Event()
        self.error = None

    def connection_lost(self, exc):
        self.error = exc
        self.closed.set()


async def _check(report, mode):
    with _step(report, "config"):
        servers, policy = resolve_turn(Settings.load()).ice_plan("relay", mode)
        if policy != "relay" or len(servers) != 1:
            raise ValueError
        params = connection_kwargs([RTCIceServer(**servers[0])])
        transport, tls = MODES[mode]
        if (params["turn_transport"], params["turn_ssl"]) != (transport, tls):
            raise ValueError
        address = params["turn_server"]

    if transport == "tcp":
        await _dial(report, *address, tls)
    endpoint = None
    try:
        with _step(report, "turn_allocate") as entry:
            async with asyncio.timeout(TIMEOUT):
                endpoint, receiver = await turn.create_turn_endpoint(
                    _Receiver,
                    server_addr=address,
                    username=params["turn_username"],
                    password=params["turn_password"],
                    lifetime=60,
                    ssl=tls,
                    transport=transport,
                )
                entry["public"] = _public(endpoint.get_extra_info("sockname"))
    finally:
        if endpoint is not None:
            # close() schedules REFRESH(0). A local close is observable, the
            # library does not expose an acknowledgement of server deletion.
            with _step(report, "transport_close"):
                endpoint.close()
                await asyncio.wait_for(receiver.closed.wait(), 4)
                if receiver.error:
                    raise receiver.error


async def probe(mode):
    report = {
        "stage": "independent_turn_probe_without_webrtc",
        "ok": False,
        "steps": [],
    }
    if mode not in MODES:
        return {**report, "error": "protocol_required"}
    report["protocol"] = mode
    try:
        await _check(report, mode)
    except Exception as exc:  # noqa: BLE001 - never echo library exception text
        report.update(_failure(exc))
    else:
        report["ok"] = True
    return report


def main():
    # Suppress third-party diagnostics, including aioice relay addresses.
    logging.disable(logging.CRITICAL)
    result = asyncio.run(probe(sys.argv[1] if len(sys.argv) == 2 else None))
    print(json.dumps(result))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
