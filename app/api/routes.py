import asyncio
import secrets
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response

from app.api.models import Action, Body, Login, Snapshot
from app.core.control import Bridge, Session


def routes(bridge: Bridge):
    router = APIRouter(prefix="/api")
    gate = asyncio.Lock()

    async def authorize(request: Request):
        # Hold across validation and the worker call, never across response delivery.
        async with gate:
            bridge.expire()
            session = bridge.sessions.get(request.cookies.get(request.state.cookie))
            if not session or session.origin != request.state.origin:
                raise HTTPException(401, "login_required")
            if request.method == "POST":
                token = request.headers.get("x-csrf-token", "")
                if not secrets.compare_digest(token.encode(), session.csrf.encode()):
                    raise HTTPException(403, "csrf")
            yield session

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

    @router.post("/control/{command}")
    def control(
        command: Literal["acquire", "release", "stop"], session: Current, body: Body
    ):
        return bridge.control(session, command)

    @router.post("/screen")
    def screen(options: Snapshot, session: Current):
        return bridge.screen(session, options)

    @router.post("/action")
    def action(action: Action, session: Current):
        return bridge.execute(session, action)

    return router
