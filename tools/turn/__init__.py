"""Authenticated, ephemeral loopback TURN server for two relay-only test peers."""

import asyncio
import secrets
import ssl
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def local_turn(mode="udp", *, client_context=None):
    """Yield (url, username, credential). Build separately from the measured run."""
    if mode not in ("udp", "tcp", "tls"):
        raise ValueError("Unsupported TURN transport")
    if client_context is not None and (
        mode != "tls"
        or not client_context.check_hostname
        or client_context.verify_mode != ssl.CERT_REQUIRED
    ):
        raise ValueError("A verified, test-only TLS client context is required")
    with tempfile.TemporaryDirectory(prefix="dotbridge-turn-") as tmp:
        exe = Path(tmp) / "turn.exe"
        subprocess.run(
            ["go", "build", "-mod=readonly", "-o", str(exe), "."],
            cwd=Path(__file__).parent / "server",
            check=True,
            timeout=180,
        )
        username, credential = secrets.token_hex(12), secrets.token_urlsafe(32)
        with subprocess.Popen(
            [str(exe), mode],
            text=True,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ) as process:
            try:
                process.stdin.write(f"{username}\n{credential}\n")
                process.stdin.flush()
                port = process.stdout.readline().strip()
                if not port.isdecimal() or not 1 <= int(port) <= 65535:
                    raise RuntimeError("TURN fixture failed to start")
                if mode == "tls":
                    ca_der = bytes.fromhex(process.stdout.readline().strip())
                    if client_context is not None:
                        client_context.load_verify_locations(cadata=ca_der)
                    url = f"turns:127.0.0.1:{port}?transport=tcp"
                else:
                    url = f"turn:127.0.0.1:{port}?transport={mode}"
                yield url, username, credential
            finally:
                process.stdin.close()
                try:
                    process.wait(timeout=4)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()


async def verify_tls():
    """Verify an isolated TLS connection and TURN allocation without WebRTC."""
    from aioice.turn import create_turn_endpoint
    from aiortc.rtcicetransport import parse_stun_turn_uri

    from tools.turn.probe import _Receiver

    context = ssl.create_default_context()
    with local_turn("tls", client_context=context) as (url, username, credential):
        server = parse_stun_turn_uri(url)
        address = (server["host"], server["port"])
        async with asyncio.timeout(8):
            transport, receiver = await create_turn_endpoint(
                _Receiver,
                address,
                username,
                credential,
                lifetime=60,
                ssl=context,
                transport="tcp",
            )
            try:
                if transport.get_extra_info("sockname")[0] != "127.0.0.1":
                    raise RuntimeError("Unexpected relay address")
            finally:
                transport.close()
                await receiver.closed.wait()
                if receiver.error:
                    raise receiver.error
    print("TURN over TLS: verified handshake, allocation and local close OK")
