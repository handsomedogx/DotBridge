"""Authenticated, ephemeral loopback TURN server for two relay-only test peers."""

import secrets
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def local_turn():
    """Yield (url, username, credential). Build separately from the measured run."""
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
            [str(exe)],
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
                yield f"turn:127.0.0.1:{port}?transport=udp", username, credential
            finally:
                process.stdin.close()
                try:
                    process.wait(timeout=4)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
