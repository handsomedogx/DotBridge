"""Non-secret probes and lifetime-scoped named connector."""

import hmac
import http.client
import os
import secrets
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

from app.portable.service import PROBE, proof
from app.tunnel import _job


def local_ok(port, key):
    nonce = secrets.token_hex(16)
    client = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
    try:
        client.request("GET", PROBE + nonce)
        reply = client.getresponse()
        return reply.status == 200 and hmac.compare_digest(
            reply.read(65), proof(key, nonce).encode()
        )
    except (OSError, http.client.HTTPException):
        return False
    finally:
        client.close()


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def check_public(origin, key=None):
    """Before connecting, check for an existing desk. After, prove this worker."""
    nonce = secrets.token_hex(16)
    path = PROBE + nonce if key else "/?check=" + nonce
    request = urllib.request.Request(
        origin + path,
        headers={
            "Cache-Control": "no-cache",
            "User-Agent": "DotBridge/6.4 (Windows; tunnel health)",
        },
    )
    try:
        with urllib.request.build_opener(NoRedirect()).open(
            request, timeout=5
        ) as response:
            if not key:
                return "conflict" if b"DotBridge" in response.read(8192) else "unknown"
            value = response.read(65)
            if response.status == 200 and hmac.compare_digest(
                value, proof(key, nonce).encode()
            ):
                return "online"
            if len(value) == 64:
                return "conflict"
    except urllib.error.HTTPError as exc:
        exc.close()
        if exc.code in (502, 503, 504, 530):
            return "offline"
        if exc.code in (401, 403) or 300 <= exc.code < 400:
            return "denied"
    except (OSError, http.client.HTTPException, ValueError):
        pass
    return "unknown"


def connector_path():
    if getattr(sys, "frozen", False):
        binary = Path(sys._MEIPASS) / "cloudflared.exe"
    else:
        binary = Path(shutil.which("cloudflared.exe") or "")
    if not binary.is_absolute() or not binary.is_file():
        raise FileNotFoundError("cloudflared")
    return str(binary)


class Connector:
    def __init__(self, token):
        # Pass only required Windows/network settings and the environment token.
        allowed = {
            "SYSTEMROOT",
            "WINDIR",
            "USERPROFILE",
            "APPDATA",
            "LOCALAPPDATA",
            "TEMP",
            "TMP",
            "PROGRAMDATA",
            "SYSTEMDRIVE",
            "HTTPS_PROXY",
            "HTTP_PROXY",
            "NO_PROXY",
            "PATH",
        }
        env = {k: v for k, v in os.environ.items() if k.upper() in allowed}
        env["TUNNEL_TOKEN"] = token
        self.child = subprocess.Popen(
            [
                connector_path(),
                "tunnel",
                "--no-autoupdate",
                "--protocol",
                "http2",
                "run",
            ],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        self.job = _job(self.child)
        try:
            self.job.__enter__()
        except BaseException:
            self.child.kill()
            self.child.wait()
            raise

    def alive(self):
        return self.child.poll() is None

    def close(self):
        try:
            if self.alive():
                self.child.terminate()
            self.child.wait(4)
        finally:
            self.job.__exit__(None, None, None)
