"""Optional, process-scoped cloudflared connectors for the bound loopback port."""

import ctypes
import os
import re
import secrets
import shutil
import subprocess
import threading
from concurrent.futures import Future
from contextlib import ExitStack, contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.request import Request, urlopen

_TIMEOUT = 30
_ORIGIN = re.compile(
    rb"(?<!\S)https://[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.trycloudflare\.com(?!\S)"
)
_HOSTNAME = re.compile(
    r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{0,61}[a-z0-9]",
    re.ASCII | re.IGNORECASE,
)


def normalize_hostname(hostname: str) -> str:
    if (
        not isinstance(hostname, str)
        or len(hostname) > 253
        or not _HOSTNAME.fullmatch(hostname)
    ):
        raise ValueError("Expected one exact ASCII DNS hostname without scheme or port")
    return hostname.lower()


@contextmanager
def _registration():
    """Let the single Quick Tunnel registration respect the user's HTTPS proxy.

    Some cloudflared builds dial the registration endpoint directly. Only that
    fixed request uses the loopback relay, never the tunnel or desktop traffic.
    """
    if not os.getenv("HTTPS_PROXY"):
        yield []
        return
    prefix = "/" + secrets.token_urlsafe(24)

    class Register(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            size = self.headers.get("Content-Length", "0")
            if (
                self.path != prefix + "/tunnel"
                or not size.isdecimal()
                or len(size) > 5
                or int(size) > 16384
            ):
                self.send_error(400)
                return
            request = Request(
                "https://api.trycloudflare.com/tunnel",
                data=self.rfile.read(int(size)),
                headers={
                    "User-Agent": self.headers.get("User-Agent", "cloudflared"),
                    "Content-Type": "application/json",
                },
            )
            try:
                with urlopen(request, timeout=15) as response:
                    data = response.read(65536)
                    self.send_response(response.status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
            except OSError:
                self.send_error(502)

    with HTTPServer(("127.0.0.1", 0), Register) as server:
        thread = threading.Thread(
            target=server.serve_forever, args=(0.05,), daemon=True
        )
        thread.start()
        try:
            yield ["--quick-service", f"http://127.0.0.1:{server.server_port}{prefix}"]
        finally:
            server.shutdown()
            thread.join()


@contextmanager
def _job(process):
    """Kill only our connector on Windows, even if the Python host is force-closed."""
    if os.name != "nt":
        yield
        return

    class Limits(ctypes.Structure):
        # JOBOBJECT_EXTENDED_LIMIT_INFORMATION, including native alignment.
        _fields_ = [
            ("cpu_times", ctypes.c_uint64 * 2),
            ("flags", ctypes.c_uint32),
            ("working_set", ctypes.c_size_t * 2),
            ("active_processes", ctypes.c_uint32),
            ("affinity", ctypes.c_size_t),
            ("priority", ctypes.c_uint32 * 2),
            ("io_counters", ctypes.c_uint64 * 6),
            ("memory", ctypes.c_size_t * 4),
        ]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.restype = ctypes.c_void_p
    job = ctypes.c_void_p(kernel.CreateJobObjectW(None, None))
    if not job:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        limits = Limits(flags=0x2000)  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not kernel.SetInformationJobObject(
            job, 9, ctypes.byref(limits), ctypes.sizeof(limits)
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        if not kernel.AssignProcessToJobObject(
            job, ctypes.c_void_p(int(process._handle))
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        yield
    finally:
        kernel.CloseHandle(job)


def _drain(stream, require_pin: bool, ready: Future, configured_origin=None) -> None:
    # Keep the pipe drained after startup. Never echo or persist connector output.
    origin = configured_origin
    verified = not require_pin
    try:
        for line in stream:
            if ready.done():
                continue
            if not configured_origin and (match := _ORIGIN.search(line)):
                origin = match.group().decode("ascii")
            if b"Authentication: One-Time PIN" in line:
                verified = True
            if b"Registered tunnel connection" in line:
                ready.set_result(origin if verified else None)
    finally:
        if not ready.done():
            ready.set_result(None)


def _command(port: int):
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("Invalid tunnel port")
    binary = shutil.which("cloudflared.exe")
    if not binary:
        raise RuntimeError("Install cloudflared and add it to PATH")
    return [binary, "tunnel", "--no-autoupdate", "--protocol", "http2"]


def _child_env():
    return {
        k: v
        for k, v in os.environ.items()
        if not k.upper().startswith(("DOTBRIDGE_", "TUNNEL_", "CF_", "CLOUDFLARE_"))
    }


@contextmanager
def named_tunnel(port: int, token: str, hostname: str):
    """The published hostname and its loopback origin are routed by Cloudflare."""
    origin = "https://" + normalize_hostname(hostname)
    if not isinstance(token, str) or not re.fullmatch(r"[!-~]+", token):
        raise ValueError("A valid named tunnel token is required")
    command = [*_command(port), "run"]
    env = _child_env()
    env["TUNNEL_TOKEN"] = token
    with _connector(command, env, False, configured_origin=origin) as registered:
        yield registered


@contextmanager
def quick_tunnel(port: int, email: str | None):
    if email is not None and not re.fullmatch(
        r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}", email
    ):
        raise ValueError("DOTBRIDGE_ALLOWED_MAIL must be one email address")
    command = [*_command(port), "--url", f"http://127.0.0.1:{port}"]
    for folder in (".cloudflared", ".cloudflare-warp", "cloudflare-warp"):
        if any(
            (Path.home() / folder / name).exists()
            for name in ("config.yml", "config.yaml")
        ):
            raise RuntimeError(
                "Existing cloudflared configuration detected. Quick Tunnel disabled."
            )

    if email:
        command += ["--allowed-mail", email]
    env = _child_env()
    with ExitStack() as stack:
        with _registration() as extra:
            origin = stack.enter_context(_connector(command + extra, env, bool(email)))
        yield origin


@contextmanager
def _connector(command, env, require_pin, configured_origin=None):
    kind = "Named Tunnel" if configured_origin else "Quick Tunnel"
    process = subprocess.Popen(
        command,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        env=env,
    )
    reader = None
    try:
        with _job(process):
            ready = Future()
            reader = threading.Thread(
                target=_drain,
                args=(process.stdout, require_pin, ready, configured_origin),
                daemon=True,
            )
            reader.start()
            try:
                origin = ready.result(timeout=_TIMEOUT)
            except TimeoutError:
                raise RuntimeError(f"{kind} connection timed out") from None
            if not origin or process.poll() is not None:
                raise RuntimeError(
                    f"{kind} failed. Check connectivity and cloudflared version."
                )
            yield origin
    finally:
        if process.poll() is None:
            process.kill()
        process.wait()
        if reader is not None and reader.ident is not None:
            reader.join(timeout=2)
        process.stdout.close()
