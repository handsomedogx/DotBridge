import argparse
import socket
import time
from contextlib import asynccontextmanager, nullcontext

import uvicorn
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from mss.exception import ScreenShotError

from app.adapters.windows import WindowsAdapter
from app.api.routes import routes
from app.core.config import ROOT, Settings, initialize
from app.core.control import Bridge

STATIC = ROOT / "app" / "static"
HOST = "127.0.0.1"


def error(status, detail):
    return JSONResponse({"detail": detail}, status_code=status)


def create_app(
    settings=None,
    *,
    adapter=None,
    clock=time.monotonic,
    public_origin=None,
    capture_factory=None,
    legacy_snapshots=False,
):
    settings = settings or Settings.load()
    bridge = Bridge(
        settings, adapter or WindowsAdapter(), clock, legacy_snapshots=legacy_snapshots
    )
    bridge.capture_factory = capture_factory

    @asynccontextmanager
    async def lifespan(app):
        try:
            yield
        finally:
            if bridge.live:
                await bridge.live.close()

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    local = f"http://{HOST}:{settings.port}"

    @app.middleware("http")
    async def security(request: Request, call_next):
        headers = request.headers
        host = headers.get("host")
        if len(headers.getlist("host")) != 1:
            return error(400, "host")
        if f"http://{host}" == local:
            if any(
                name in headers
                for name in (
                    "cf-connecting-ip",
                    "cf-ray",
                    "x-forwarded-for",
                    "forwarded",
                )
            ):
                return error(403, "proxy")
            origin = local
        elif public_origin and f"https://{host}" == public_origin:
            if headers.get("x-forwarded-proto") != "https":
                return error(403, "https_required")
            origin = public_origin
        else:
            return error(403, "host")
        request.state.origin = origin
        request.state.remote = origin != local
        request.state.cookie = (
            "__Host-dotbridge"
            if request.state.remote
            else (
                "dotbridge" if settings.port == 8765 else f"dotbridge-{settings.port}"
            )
        )
        if (request.method == "POST" or "origin" in headers) and headers.getlist(
            "origin"
        ) != [origin]:
            return error(403, "origin")
        if request.method == "POST":
            if (
                headers.get("content-type", "").split(";")[0].strip().lower()
                != "application/json"
            ):
                return error(415, "json_required")
            size = headers.get("content-length", "")
            if (
                not size.isdecimal()
                or len(size) > 5
                or int(size) > 32768
                or "transfer-encoding" in headers
            ):
                return error(413, "invalid_size")

        response = await call_next(request)
        response.headers.update(
            {
                "Cache-Control": "no-store",
                "Content-Security-Policy": (
                    "default-src 'self'; img-src 'self' blob:; frame-ancestors 'none'; "
                    "base-uri 'none'; form-action 'self'; object-src 'none'"
                ),
                "X-Content-Type-Options": "nosniff",
                "X-Frame-Options": "DENY",
                "Referrer-Policy": "no-referrer",
                "Cross-Origin-Resource-Policy": "same-origin",
            }
        )
        return response

    @app.exception_handler(RequestValidationError)
    async def invalid(request, exc):
        # Restrict the error path to known fields, never echo text or arbitrary keys.
        allowed = {
            "actions",
            "keys",
            "button",
            "count",
            "x",
            "y",
            "text",
            "axis",
            "duration_ms",
            "to_x",
            "to_y",
            "element_id",
            "action",
            "value",
            "expect",
            "window",
            "window_id",
            "steps",
            "type",
            "frame_id",
            "action_id",
            "region",
            "width",
            "height",
            "refresh",
            "mode",
            "wait_ms",
        }
        problems = []
        for issue in exc.errors()[:8]:
            path = ""
            for part in issue["loc"]:
                if isinstance(part, int):
                    path += f"[{part}]"
                elif part in allowed:
                    path = f"{path}.{part}" if path else part
            if issue["type"] in {"union_tag_not_found", "union_tag_invalid"}:
                path = f"{path}.type" if path else "type"
            problems.append({"field": path or "body", "code": issue["type"]})
        return JSONResponse(
            {"detail": "invalid_input", "errors": problems}, status_code=422
        )

    @app.exception_handler(OSError)
    @app.exception_handler(RuntimeError)
    @app.exception_handler(ScreenShotError)
    async def unavailable(request, exc):
        return error(503, "desktop_unavailable")

    app.include_router(routes(bridge))

    @app.get("/")
    def console():
        return FileResponse(STATIC / "index.html")

    app.mount("/static", StaticFiles(directory=STATIC), name="static")
    return app


def main():
    parser = argparse.ArgumentParser(description="DotBridge")
    options = parser.add_mutually_exclusive_group()
    options.add_argument(
        "--init", action="store_true", help="Create a random local login password"
    )
    options.add_argument(
        "--tunnel",
        action="store_true",
        help="Start a temporary Cloudflare Quick Tunnel",
    )
    options.add_argument(
        "--named-tunnel",
        action="store_true",
        help="Start the configured Cloudflare Tunnel",
    )
    args = parser.parse_args()
    if args.init:
        try:
            initialize()
        except FileExistsError:
            parser.error(".env already exists")
        print("Created .env. Keep it private.")
        return

    settings = Settings.load()
    adapter = WindowsAdapter()
    tunnel = nullcontext()
    if args.tunnel:
        from app.tunnel import quick_tunnel

        tunnel = quick_tunnel(settings.port, settings.allowed_mail)
    if args.named_tunnel:
        from app.tunnel import named_tunnel

        if not settings.cf_tunnel_token or not settings.cf_hostname:
            parser.error(
                "Set DOTBRIDGE_CF_TUNNEL_TOKEN and DOTBRIDGE_CF_HOSTNAME in .env"
            )
        tunnel = named_tunnel(
            settings.port, settings.cf_tunnel_token, settings.cf_hostname
        )

    # Claim the loopback port before starting any tunnel, even when another app is running.
    with socket.socket() as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        sock.bind((HOST, settings.port))
        with tunnel as public_origin:
            app = create_app(settings, adapter=adapter, public_origin=public_origin)
            print(f"DotBridge: http://{HOST}:{settings.port}", flush=True)
            if public_origin:
                label = "Named Tunnel" if args.named_tunnel else "Quick Tunnel"
                print(f"{label}: {public_origin}", flush=True)
            config = uvicorn.Config(
                app,
                proxy_headers=False,
                access_log=False,
                server_header=False,
                ws="none",
            )
            uvicorn.Server(config).run(sockets=[sock])


if __name__ == "__main__":
    main()
