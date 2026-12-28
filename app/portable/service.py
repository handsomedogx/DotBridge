"""Owned HTTP worker. No filesystem credentials or .env access in this process."""

import asyncio
import hmac
import multiprocessing as mp
import os
import secrets
import socket
import threading
import time

from app.portable.windows import desktop_available

# Single-writer shared words: parent writes the first three, worker the rest.
RUN, REMOTE, RELEASE, READY, DESKTOP, LEASE, ERROR, TICK = range(8)
PROBE = "/api/portable/health/"


def proof(key, nonce):
    return hmac.digest(key, nonce.encode("ascii"), "sha256").hex()


def _watch_parent(parent):
    parent.join()
    # The owner was killed. Never leave the desktop listener behind.
    os._exit(1)


def _worker(words, key, settings, origin):
    parent = mp.parent_process()
    if parent:
        threading.Thread(target=_watch_parent, args=(parent,), daemon=True).start()
    try:
        with socket.socket() as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            try:
                sock.bind(("127.0.0.1", settings.port))
            except OSError:
                words[ERROR] = 1
                return
            asyncio.run(_serve(sock, words, key, settings, origin))
    except Exception:  # noqa: BLE001 - child boundary, send only a fixed error code to the GUI
        words[ERROR] = 2
    finally:
        words[READY] = 0


async def _serve(sock, words, key, settings, origin):
    import uvicorn
    from fastapi.responses import PlainTextResponse

    from app.main import create_app

    app = create_app(settings, public_origin=origin)
    bridge = app.state.bridge
    released = words[RELEASE]
    bridge.desktop_available = lambda: bool(
        words[RUN]
        and words[DESKTOP]
        and released == words[RELEASE]
        and desktop_available()
    )

    @app.get(PROBE + "{nonce}")
    def health(nonce: str):
        if len(nonce) != 32 or not all(ch in "0123456789abcdef" for ch in nonce):
            return PlainTextResponse("", 404)
        return PlainTextResponse(proof(key, nonce))

    async def guarded(scope, receive, send):
        # Until a fresh HTTPS proof reaches this worker, allow only the probe
        # through the tunnel. Reject new WS upgrades as well as HTTP requests.
        if scope["type"] in ("http", "websocket"):
            host = dict(scope["headers"]).get(b"host", b"")
            public = host != f"127.0.0.1:{settings.port}".encode()
            if not words[RUN] or (
                public and not words[REMOTE] and not scope["path"].startswith(PROBE)
            ):
                if scope["type"] == "websocket":
                    await send({"type": "websocket.close", "code": 1008})
                else:
                    await PlainTextResponse("Unavailable", 503)(scope, receive, send)
                return
        await app(scope, receive, send)

    server = uvicorn.Server(
        uvicorn.Config(
            guarded,
            proxy_headers=False,
            access_log=False,
            server_header=False,
            log_config=None,
            log_level="critical",
            ws="websockets-sansio",
            ws_max_size=512,
            ws_per_message_deflate=False,
            timeout_graceful_shutdown=1,
        )
    )
    task = asyncio.create_task(server.serve(sockets=[sock]))
    try:
        while words[RUN] and not task.done():
            available = desktop_available()
            if (not available and words[DESKTOP]) or released != words[RELEASE]:
                bridge.clear("local_release")
                bridge.sessions.clear()
                released = words[RELEASE]
            words[DESKTOP] = int(available)
            bridge.expire()
            words[LEASE] = int(bool(bridge.owner))
            words[READY] = int(server.started)
            words[TICK] += 1
            await asyncio.sleep(0.15)
    finally:
        words[READY] = 0
        bridge.clear("shutdown")
        bridge.sessions.clear()
        server.should_exit = True
        await task


class Service:
    def __init__(self, profile):
        from app.core.config import Settings

        ctx = mp.get_context("spawn")
        self.words = ctx.RawArray("i", [1, 0, 0, 0, 0, 0, 0, 0])
        self.key = secrets.token_bytes(32)
        self.port = profile.port
        self.origin = "https://" + profile.hostname if profile.hostname else None
        settings = Settings(
            password=profile.password_hash,
            port=profile.port,
            lease_ttl=profile.lease_ttl,
            portable=True,
            rtc_enabled=False,
            default_mode=profile.default_mode,
            recover=profile.recover,
        )
        self.process = ctx.Process(
            target=_worker,
            args=(self.words, self.key, settings, self.origin),
            name="DotBridge HTTP",
            daemon=True,
        )
        self.process.start()
        self.started = self.last_tick = time.monotonic()
        self.tick = 0

    def alive(self):
        if self.tick != self.words[TICK]:
            self.tick = self.words[TICK]
            self.last_tick = time.monotonic()
        return self.process.is_alive() and time.monotonic() - self.last_tick < 30

    def release(self):
        self.words[RELEASE] += 1

    def disable(self):
        self.words[REMOTE] = 0
        self.words[RUN] = 0

    def close(self):
        self.disable()
        self.process.join(3)
        if self.process.is_alive():
            self.process.terminate()
            self.process.join(3)
        self.process.close()
