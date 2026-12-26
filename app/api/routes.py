import asyncio
import secrets
import time
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from starlette.concurrency import run_in_threadpool

from app.api.models import Action, ActionReference, Body, Execution, Login, Snapshot
from app.core.control import Bridge, Session
from app.core.execution import perform


def routes(bridge: Bridge):
    router = APIRouter(prefix="/api")
    gate = asyncio.Lock()

    def verify(request: Request):
        bridge.expire()
        session = bridge.sessions.get(request.cookies.get(request.state.cookie))
        if not session or session.origin != request.state.origin:
            raise HTTPException(401, "login_required")
        if request.method == "POST":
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
        return {
            "device": bridge.adapter.device(),
            "csrf": session.csrf,
            "control": bridge.lease(session),
            "frame_id": bridge.frame.id
            if bridge.owner is session
            and bridge.frame
            and bridge.now() < bridge.frame_until
            else None,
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

    @router.post("/execute", dependencies=[Depends(check_access)])
    async def execute(command: Execution, request: Request):
        started = time.perf_counter()
        async with gate:
            session = verify(request)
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
            # Consume the source frame once, even if the browser loses the reply.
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
