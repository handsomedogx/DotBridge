"""Bounded input and one post-action screenshot. No automatic retries or queue."""

import asyncio

from fastapi import HTTPException, Request
from mss.exception import ScreenShotError
from starlette.concurrency import run_in_threadpool

from app.api.models import Execution, Launch
from app.core import guard
from app.core.control import Bridge, Session
from app.core.screen import Frame, capture_frame

LAUNCH_TIMEOUT = 8.0
PROBE_INTERVAL = 0.08


async def perform(
    bridge: Bridge,
    gate: asyncio.Lock,
    session: Session,
    command: Execution,
    source: Frame,
    point: tuple | None,
    request: Request,
):
    adapter = bridge.adapter
    batch = len(command.actions) > 1
    delay = command.wait_ms / 1000
    completed = 0
    reason = None
    fresh = None
    launching = isinstance(command.actions[0], Launch)
    ticket = None

    def active():
        bridge.expire()
        return bridge.active == command.action_id and bridge.owner is session

    def reply(status, problem=None):
        return {
            "action_id": command.action_id,
            "status": status,
            "reason": problem,
            "completed": completed,
            "total": len(command.actions),
            "physical": point if completed else None,
            "frame": fresh,
            "control": bridge.lease(session),
        }

    def preflight():
        if not source.matches(adapter.device()):
            return "screen_changed"
        if batch:
            return guard.check(adapter, source.region, source.focus, source.signature)
        return None

    async def wait_for_window():
        # A successful process spawn does not imply a visible or focused window.
        # Only launches need this wait. Let stop/release interrupt every probe.
        if ticket is None:
            return "launch_unconfirmed"
        loop = asyncio.get_running_loop()
        deadline = loop.time() + LAUNCH_TIMEOUT
        consecutive = 0
        while loop.time() < deadline:
            if await request.is_disconnected():
                return "disconnected"
            async with gate:
                if not active():
                    return "stopped"
                try:
                    ready = await run_in_threadpool(
                        adapter.launch_ready, ticket, activate=True
                    )
                except (OSError, RuntimeError):
                    return "launch_unconfirmed"
            consecutive = consecutive + 1 if ready else 0
            if consecutive >= 3:
                return None
            await asyncio.sleep(PROBE_INTERVAL)
        return "launch_timeout"

    for step in command.actions:
        if await request.is_disconnected():
            return reply("paused", "disconnected")
        async with gate:
            if not active():
                return reply("paused", "stopped")
        # A guard capture can be slow. Never hold the lease lock while waiting
        # for pixels, between actions, or during post-action image encoding.
        try:
            reason = await run_in_threadpool(preflight)
        except (OSError, RuntimeError, ScreenShotError):
            reason = "screen_changed"
        async with gate:
            if not active():
                return reply("paused", "stopped")
            if bridge.now() >= bridge.frame_until:
                reason = "stale_frame"
            if reason:
                break
            try:
                ticket = await run_in_threadpool(bridge.dispatch, step, point)
            except HTTPException:
                return reply("unknown", "action_failed")
            completed += 1
            session.receipts[command.action_id].update(
                completed=completed, physical=point
            )
            bridge.renew(session)
        if completed < len(command.actions):
            # Allow the target to process the preceding keystroke before checking again.
            await asyncio.sleep(max(delay, 0.06))
        elif launching:
            problem = await wait_for_window()
            if problem:
                bridge.log("launch", "paused")
                return reply("paused", problem)
        elif command.refresh:
            await asyncio.sleep(delay)

    if reason:
        bridge.log("batch" if batch else "action", "paused")
    if command.refresh:
        async with gate:
            if not active():
                return reply("paused", "stopped")
            deadline = bridge.now() + bridge.config.frame_ttl
        try:
            device = await run_in_threadpool(adapter.device)
            if launching and not await run_in_threadpool(adapter.launch_ready, ticket):
                return reply("paused", "launch_focus_lost")
            image = await run_in_threadpool(
                capture_frame, adapter, device, source.mode, source.region
            )
            if launching and (
                not image.focus
                or not await run_in_threadpool(adapter.launch_ready, ticket)
            ):
                return reply("paused", "launch_focus_lost")
            if not image.matches(await run_in_threadpool(adapter.device)):
                return reply("paused", "screen_changed")
        except (OSError, RuntimeError, ValueError, ScreenShotError):
            return reply("paused" if reason else "sent", reason or "capture_failed")
        async with gate:
            if not active():
                return reply("paused", "stopped")
            if bridge.now() >= deadline:
                return reply("paused", "stale_frame")
            if batch and not reason:
                if not image.focus or image.focus != source.focus:
                    reason = "focus_changed"
                elif guard.changed(source.signature, image.signature):
                    reason = "screen_changed"
            bridge.frame = image
            bridge.frame_until = min(deadline, bridge.until)
            fresh = {**image.payload(), "seconds": bridge.frame_until - bridge.now()}
    return reply("paused" if reason else "sent", reason)
