import asyncio
import secrets
import time
from typing import Annotated, Literal
from uuid import UUID

from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    Request,
    Response,
    WebSocket,
    WebSocketDisconnect,
)
from starlette.concurrency import run_in_threadpool

from app.api.models import (
    Action,
    ActionReference,
    Body,
    Execution,
    Login,
    Offer,
    RelayCancel,
    RelayRequest,
    ScreenPoll,
    Snapshot,
    StreamConnect,
    TreeRequest,
)
from app.api.origin import bind_origin
from app.core.adaptive import PROFILES
from app.core.cloudflare_turn import TurnIssueError, resolve_turn
from app.core.compat import PollStream, SocketStream
from app.core.config import turn_transport
from app.core.control import Bridge, Session
from app.core.execution import perform
from app.core.stream import LiveStream


def routes(bridge: Bridge, public_origin=None):
    router = APIRouter(prefix="/api")
    gate = asyncio.Lock()
    issue_gate = asyncio.Lock()

    def verify(request: Request | WebSocket):
        bridge.expire()
        session = bridge.sessions.get(request.cookies.get(request.state.cookie))
        if not session or session.origin != request.state.origin:
            raise HTTPException(401, "login_required")
        if request.scope.get("method") == "POST":
            token = request.headers.get("x-csrf-token", "")
            if not secrets.compare_digest(token.encode(), session.csrf.encode()):
                raise HTTPException(403, "csrf")
        return session

    async def authorize(request: Request):
        # Hold across validation and the worker call, never across response delivery.
        async with gate:
            yield verify(request)

    Current = Annotated[Session, Depends(authorize, scope="function")]

    @router.post("/login")
    async def login(data: Login, request: Request, response: Response):
        cookie = request.state.cookie
        async with gate:
            sid, session = bridge.login(
                data.password, request.state.origin, request.cookies.get(cookie)
            )
        response.set_cookie(
            cookie,
            sid,
            max_age=bridge.config.session_ttl,
            httponly=True,
            secure=request.state.remote,
            samesite="strict",
        )
        return {"csrf": session.csrf}

    @router.post("/logout")
    def logout(request: Request, response: Response, session: Current, body: Body):
        bridge.logout(request.cookies[request.state.cookie])
        response.delete_cookie(
            request.state.cookie,
            secure=request.state.remote,
            httponly=True,
            samesite="strict",
        )
        return {"status": "ok"}

    @router.get("/status")
    def status(session: Current):
        live = bridge.live
        current = None
        if bridge.owner is session:
            if live and live.healthy() and live.ack:
                current = live.ack
            elif bridge.frame and bridge.now() < bridge.frame_until:
                current = bridge.frame.id
        return {
            "device": bridge.adapter.device(),
            "adaptive": True,
            "sync_protocol": 1,
            "profiles": PROFILES,
            "portable": bridge.config.portable,
            "rtc_enabled": bridge.config.rtc_enabled,
            "default_mode": bridge.config.default_mode,
            "recover": bridge.config.recover,
            "csrf": session.csrf,
            "control": bridge.lease(session),
            "frame_id": current,
        }

    @router.get("/logs")
    def logs(session: Current):
        return {"logs": list(bridge.logs)}

    @router.get("/windows")
    def windows(session: Current):
        return bridge.windows(session)

    @router.post("/clipboard")
    def clipboard(ref: ActionReference, session: Current):
        return bridge.clipboard(session, ref.action_id)

    @router.post("/control/renew")
    async def renew_lease(body: TreeRequest, session: Current):
        return bridge.renew_live(session, body.frame_id)

    @router.post("/control/{command}")
    def control(
        command: Literal["acquire", "release", "stop"], session: Current, body: Body
    ):
        return bridge.control(session, command)

    @router.post("/screen")
    def screen(options: Snapshot, session: Current):
        return bridge.screen(session, options)

    @router.post("/observe")
    def observe(options: Snapshot, session: Current):
        return bridge.screen(session, options, observe=True)

    @router.get("/frames/{frame_id}")
    def image(frame_id: str, session: Current):
        frame = bridge.image(session, frame_id)
        return Response(frame.data, media_type=frame.mime_type)

    @router.get("/actions/{action_id}")
    def receipt(action_id: UUID, session: Current):
        saved = session.receipts.get(str(action_id))
        if saved is None:
            raise HTTPException(404, "action_not_found")
        return saved.copy()

    async def check_access(request: Request):
        # Reject unauthenticated callers before returning model validation errors.
        async with gate:
            verify(request)

    async def check_rtc_access(request: Request):
        # Enforce the local transport policy before allocating a peer or
        # contacting a TURN provider, even for stale or custom clients.
        await check_access(request)
        if not bridge.config.rtc_enabled:
            raise HTTPException(403, "rtc_disabled")

    @router.post("/live/config", dependencies=[Depends(check_rtc_access)])
    async def config(request: Request, body: Body):
        failure = None
        async with issue_gate:
            async with gate:
                session = verify(request)
                bridge.require_owner(session)
                settings = session.turn_settings or bridge.config
            if bridge.config.cf_turn_key_id and (
                settings.cf_turn_key_id or settings.turn_expires_at <= time.time() + 60
            ):
                try:
                    # Remote HTTPS must not hold the control or emergency-stop gate.
                    settings = await run_in_threadpool(resolve_turn, bridge.config)
                except TurnIssueError as exc:
                    settings, failure = bridge.config, str(exc)
            async with gate:
                if verify(request) is not session:
                    raise HTTPException(401, "login_required")
                bridge.require_owner(session)
                if bridge.config.cf_turn_key_id:
                    session.turn_settings = None if failure else settings
        servers = settings.ice_servers()
        return {
            "iceServers": servers,
            "turnError": failure,
            "iceTransportPolicy": bridge.config.ice_policy,
            "turnExpiresAt": settings.turn_expires_at or None,
            "prepareRelay": True,
            "turnTransports": [
                turn_transport(s["urls"])
                for s in servers
                if s["urls"].startswith("turn")
            ],
        }

    @router.get("/live/diagnostics")
    async def diagnostics(session: Current):
        bridge.require_owner(session)
        return (
            session.ice_trace.payload()
            if session.ice_trace
            else {"ref": None, "events": []}
        )

    def install_stream(session, stream):
        if bridge.live:
            bridge.live.stop()
        bridge.frame = None
        session.streaming = True
        bridge.live = stream
        return stream

    def replace_stream(session, servers, policy):
        return install_stream(session, LiveStream(bridge, session, servers, policy))

    @router.post("/live/connect")
    async def connect(session: Current, body: StreamConnect):
        bridge.require_owner(session)
        if bridge.active:
            raise HTTPException(409, "in_progress")
        cls = SocketStream if body.transport == "ws" else PollStream
        stream = install_stream(session, cls(bridge, session))
        stream.configure(body)
        result = {"session_id": stream.id, "diagnostics": stream.trace.payload()}
        if isinstance(stream, SocketStream):
            result["ticket"] = stream.ticket
        return result

    @router.websocket("/live/ws")
    async def socket_channel(socket: WebSocket):
        # Upgrade requests bypass HTTP middleware. Cookies, origin, exclusive
        # lease and a single-use ticket from the CSRF-protected POST are required.
        attached = False
        try:
            bind_origin(socket, bridge.config.port, public_origin)
            async with gate:
                session = verify(socket)
                bridge.require_owner(session)
                stream = bridge.live
                if (
                    not isinstance(stream, SocketStream)
                    or not stream.owns()
                    or not stream.ticket
                ):
                    raise HTTPException(409, "stale_frame")
            await socket.accept()
            message = await asyncio.wait_for(socket.receive(), 4)
            async with gate:
                bridge.require_owner(session)
                if verify(socket) is not session or not stream.attach(
                    socket, message.get("text")
                ):
                    raise HTTPException(403, "ticket")
                attached = True
            await stream.receive()
        except (HTTPException, TimeoutError, ValueError, WebSocketDisconnect, OSError):
            if not attached and socket.client_state.name != "DISCONNECTED":
                await socket.close(code=1008)
        finally:
            if attached:
                stream.stop()

    @router.post("/live/poll", dependencies=[Depends(check_access)])
    async def poll(request: Request, body: ScreenPoll):
        async with gate:
            session = verify(request)
            bridge.require_owner(session)
            stream = bridge.live
            if (
                not isinstance(stream, PollStream)
                or stream.id != body.session_id
                or not stream.owns()
            ):
                raise HTTPException(409, "stale_frame")
        # A waiting poll never holds the input/emergency-stop gate.
        data = await stream.poll(body)
        async with gate:
            bridge.require_owner(session)
            if not stream.owns():
                raise HTTPException(409, "stale_frame")
        return Response(
            data,
            media_type="application/octet-stream",
            headers={"X-Accel-Buffering": "no"},
        )

    @router.post("/live/prepare", dependencies=[Depends(check_rtc_access)])
    async def prepare(request: Request, model: RelayRequest):
        async with gate:
            session = verify(request)
            bridge.require_owner(session)
            if bridge.active:
                raise HTTPException(409, "in_progress")
            try:
                servers, policy = (session.turn_settings or bridge.config).ice_plan(
                    "relay", model.transport
                )
            except ValueError:
                raise HTTPException(409, "turn_unavailable") from None
            stream = replace_stream(session, servers, policy)
        try:
            return await stream.prepare()
        except BaseException:
            stream.stop()
            raise

    @router.post("/live/cancel", dependencies=[Depends(check_rtc_access)])
    async def cancel(model: RelayCancel, session: Current):
        bridge.require_owner(session)
        stream = bridge.live
        if (
            stream
            and stream.owner is session
            and stream.reservation == model.reservation
        ):
            stream.stop()
        return {"status": "ok"}

    @router.post("/live/offer", dependencies=[Depends(check_rtc_access)])
    async def offer(request: Request, model: Offer):
        async with gate:
            session = verify(request)
            bridge.require_owner(session)
            if bridge.active:
                raise HTTPException(409, "in_progress")
            try:
                ice_servers, policy = (session.turn_settings or bridge.config).ice_plan(
                    model.route, model.transport
                )
            except ValueError:
                raise HTTPException(409, "turn_unavailable") from None
            if model.reservation:
                stream = bridge.live
                if (
                    not stream
                    or not stream.owns()
                    or stream.owner is not session
                    or stream.reservation != model.reservation
                    or stream.transport != model.transport
                ):
                    raise HTTPException(409, "stale_reservation")
                stream.reservation = None
            else:
                stream = replace_stream(session, ice_servers, policy)
            stream.configure(model)
        # Slow ICE gathering never blocks emergency stop.
        try:
            return await stream.negotiate(model.sdp)
        except BaseException:
            stream.stop()
            raise

    @router.post("/tree", dependencies=[Depends(check_access)])
    async def tree(request: Request, model: TreeRequest):
        async with gate:
            session = verify(request)
            bridge.require_owner(session)
            stream = bridge.live
            if not stream:
                raise HTTPException(409, "stale_frame")
        result = await run_in_threadpool(stream.read_tree, model.frame_id)
        async with gate:
            bridge.require_owner(session)
            if not stream.healthy() or result["window_id"] != stream.window_id:
                raise HTTPException(409, "stale_frame")
            bridge.renew(session)
            return {**result, "control": bridge.lease(session)}

    @router.post("/execute", dependencies=[Depends(check_access)])
    async def execute(command: Execution, request: Request):
        started = time.perf_counter()
        # HTTPS input can beat the ACK sent on a separate ordered channel.
        # Wait only for the original observation, before reserving any input.
        # The emergency stop and the confirming HTTPS poll need this gate too.
        async with gate:
            session = verify(request)
            stream = (
                bridge.live if session.streaming and bridge.owner is session else None
            )
            if bridge.active or command.action_id in bridge.used:
                stream = None
        if stream:
            await stream.wait_for_observation(command.frame_id)
        async with gate:
            session = verify(request)
            if session.streaming:
                command.refresh = False
            try:
                source = await run_in_threadpool(
                    bridge.reserve, session, command, command.actions[0]
                )
            except HTTPException as exc:
                bridge.log(
                    command.actions[0].type if len(command.actions) == 1 else "batch",
                    "error",
                    elapsed_ms=round((time.perf_counter() - started) * 1000),
                    reason=exc.detail,
                )
                raise
            # V4 one-shot images are consumed. A live observation is rechecked
            # against the current target on the input thread before each step.
            bridge.active = command.action_id
            bridge.frame = None
            saved = session.receipts[command.action_id]
        result = None
        try:
            result = await perform(bridge, gate, session, command, source, request)
            result["elapsed_ms"] = round((time.perf_counter() - started) * 1000)
            return result
        finally:
            # Finalize before the response reaches the proxy. Even if the client
            # disconnects, retain the outcome without retaining the input or pixels.
            if result is None:
                saved.update(
                    status="unknown",
                    reason="interrupted",
                    elapsed_ms=round((time.perf_counter() - started) * 1000),
                )
            else:
                saved.update(
                    {
                        key: result[key]
                        for key in (
                            "status",
                            "reason",
                            "completed",
                            "physical",
                            "elapsed_ms",
                            "sent",
                            "captured",
                            "goal",
                            "image_bytes",
                        )
                    }
                )
                if result["frame"]:
                    saved["frame_id"] = result["frame"]["frame_id"]
                for field in ("target", "change"):
                    if field in result:
                        saved[field] = result[field]
            bridge.log(
                command.actions[0].type if len(command.actions) == 1 else "batch",
                {"sent": "ok", "paused": "paused"}.get(saved["status"], "error"),
                elapsed_ms=saved["elapsed_ms"],
                image_bytes=saved["image_bytes"],
                reason=saved["reason"],
            )
            if bridge.active == command.action_id:
                bridge.active = None

    @router.post("/action")
    def action(action: Action, session: Current):
        return bridge.execute(session, action)

    return router
