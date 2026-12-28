"""One explicit request at a time. Never infer a business outcome from input delivery."""

import asyncio
from contextlib import nullcontext

from fastapi import HTTPException, Request
from mss.exception import ScreenShotError
from starlette.concurrency import run_in_threadpool

from app.api.models import Drag, Element, Execution, Expect, Key, Point, Window
from app.core import guard
from app.core.content import extract_content
from app.core.control import Bridge, Session
from app.core.screen import Frame, capture_frame
from app.core.targets import TargetRejected


def match_goal(tree, expect: Expect):
    if tree["status"] not in ("ok", "partial"):
        return "unverified"
    if expect.window and expect.window not in tree["window"]:
        return "mismatch"
    if (
        expect.text
        and not any(
            expect.text in n.get(field, "")
            for n in tree["nodes"]
            if not n["state"]["password"]
            for field in ("name", "text")
        )
        and not any(
            expect.text in p for p in tree.get("content", {}).get("paragraphs", [])
        )
    ):
        return "unverified" if tree["status"] == "partial" else "mismatch"
    return "matched"


async def perform(
    bridge: Bridge,
    gate: asyncio.Lock,
    session: Session,
    command: Execution,
    source: Frame,
    request: Request,
):
    adapter = bridge.adapter
    batch = len(command.actions) > 1
    completed = 0
    goal = "unverified"
    last_point = None
    baseline = source
    observed = None
    deadline = 0
    receipt = session.receipts[command.action_id]
    stream = bridge.live if source.mode == "live" else None
    epoch = stream.history.epoch if stream else None

    def active():
        bridge.expire()
        return bridge.active == command.action_id and bridge.owner is session

    def reply(status, reason=None, fresh=None, regions=None):
        return {
            "action_id": command.action_id,
            "status": status,
            "reason": reason,
            "sent": None if status == "unknown" else completed > 0,
            "captured": fresh is not None,
            "goal": goal,
            "completed": completed,
            "total": len(command.actions),
            "physical": last_point,
            "frame": fresh,
            "control": bridge.lease(session),
            "image_bytes": fresh["image_bytes"] if fresh else 0,
            **(regions or {}),
        }

    def preflight(step):
        if source.mode == "live":
            return "stale_frame"
        if not baseline.matches(adapter.device()):
            return "screen_changed"
        if batch:
            return guard.check(
                adapter, baseline.region, baseline.focus, baseline.signature
            )
        if isinstance(step, Element) and not baseline.focus:
            return "focus_changed"
        if (
            baseline.focus
            and not isinstance(step, Window)
            and adapter.focus() != baseline.focus
        ):
            return "focus_changed"
        return None

    def dispatch_checked(step, target, cancelled=None):
        def final_check():
            if not stream or bridge.active != command.action_id or not stream.owns():
                raise TargetRejected("stale_frame")
            try:
                stream.verify_target(source, step, target)
            except (OSError, RuntimeError, ScreenShotError):
                raise TargetRejected("screen_changed") from None

        if source.mode == "live":
            final_check()
            final_check.verifies_hit = hasattr(adapter, "verify_hit")
            guard_pointer = getattr(adapter, "guard_pointer", None)
            with guard_pointer(final_check) if guard_pointer else nullcontext():
                bridge.dispatch(
                    step, baseline, target, cancelled, final_check=final_check
                )
        else:
            bridge.dispatch(step, baseline, target, cancelled)

    def capture():
        return capture_frame(adapter, adapter.device(), source.mode, source.region)

    reason = None
    for index, step in enumerate(command.actions):
        last = index + 1 == len(command.actions)
        if await request.is_disconnected():
            return reply("paused", "disconnected")
        async with gate:
            if not active():
                return reply("paused", "stopped")
        if stream and isinstance(step, Point) and not await stream.wait_for_capture():
            return reply("paused", "stale_frame")
        try:
            reason = None if stream else await run_in_threadpool(preflight, step)
        except (OSError, RuntimeError, ScreenShotError):
            reason = "screen_changed"
        if reason:
            return reply("paused", reason)
        if await request.is_disconnected():
            return reply("paused", "disconnected")
        copying = isinstance(step, Key) and step.keys == ["ctrl", "c"] and last
        before = 0
        try:
            async with gate:
                if not active():
                    return reply("paused", "stopped")
                if not stream and bridge.now() >= bridge.frame_until:
                    return reply("paused", "stale_frame")
                target = bridge.resolve(baseline, step)
                if copying and hasattr(adapter, "clipboard_sequence"):
                    before = adapter.clipboard_sequence()
                if not isinstance(step, Drag):
                    await run_in_threadpool(dispatch_checked, step, target)
            if isinstance(step, Drag):
                # Let emergency stop through while the adapter holds the mouse.
                # Cancellation always releases the button in the adapter's finally.
                def cancelled():
                    return (
                        not bridge.desktop_available()
                        or bridge.active != command.action_id
                        or bridge.owner is not session
                        or bridge.now() >= bridge.until
                        or (
                            stream
                            and (not stream.healthy() or stream.history.epoch != epoch)
                        )
                    )

                await run_in_threadpool(dispatch_checked, step, target, cancelled)
        except HTTPException as error:
            uncertain = error.status_code == 503 or (
                isinstance(step, Drag) and error.detail == "stopped"
            )
            return reply(
                "unknown" if uncertain else "paused",
                error.detail,
                regions=getattr(error, "regions", None),
            )
        if stream:
            stream.prioritize()
        async with gate:
            completed += 1
            if isinstance(step, Point):
                last_point = (
                    baseline.point(step.to_x, step.to_y)
                    if isinstance(step, Drag)
                    else target
                )
            elif isinstance(step, Element) and step.action == "click":
                b = target["bounds"]
                last_point = (b["x"] + b["width"] // 2, b["y"] + b["height"] // 2)
            receipt.update(completed=completed, physical=last_point, sent=True)
            if not active():
                return reply("paused", "stopped")
            bridge.renew(session)
        if not last or step.expect or command.refresh or copying:
            # A live batch can explicitly request zero delay. Each input still
            # goes through independent target checks; copy needs a new sequence.
            floor = 0.06 if copying or (not stream and not last) else 0
            await asyncio.sleep(max(command.wait_ms / 1000, floor))

        async with gate:
            if not active():
                return reply("paused", "stopped")
            if before:
                after = adapter.clipboard_sequence()
                if (
                    after
                    and after != before
                    and baseline.focus
                    and adapter.focus() == baseline.focus
                ):
                    bridge.copy_grant = (
                        command.action_id,
                        after,
                        min(bridge.until, bridge.now() + 15),
                    )
        if not step.expect and not (last and command.refresh):
            continue

        if stream:
            # Explicit expectations only read UIA. Never capture or replace pixels.
            if not stream.healthy() or adapter.focus() != source.focus:
                return reply("paused", "focus_changed")
            tree = await run_in_threadpool(
                adapter.accessibility, source.focus, source.region
            )
            if not active() or adapter.focus() != source.focus:
                return reply("paused", "focus_changed")
            tree["content"] = extract_content(tree)
            outcome = match_goal(tree, step.expect)
            if outcome != "matched":
                goal = outcome
                return reply("paused", "expectation_failed")
            if last:
                goal = "matched"
            continue

        # Check explicit postconditions against a fresh view. Only the final image
        # (or the stopping point) may be returned. Internal reads never extend a lease.
        if batch and adapter.focus() != baseline.focus:
            return reply("paused", "focus_changed")
        deadline = bridge.now() + bridge.config.frame_ttl
        try:
            observed = await run_in_threadpool(capture)
            if not observed.matches(await run_in_threadpool(adapter.device)):
                return reply("paused", "screen_changed")
        except (OSError, RuntimeError, ValueError, ScreenShotError):
            return reply(
                "paused" if step.expect or not last else "sent", "capture_failed"
            )
        async with gate:
            if not active():
                return reply("paused", "stopped")
            if batch and observed.focus != baseline.focus:
                return reply("paused", "focus_changed")
            if step.expect:
                outcome = match_goal(observed.tree, step.expect)
                if outcome != "matched":
                    goal = outcome
                    reason = "expectation_failed"
                    break
                if last:
                    goal = "matched"
                baseline = observed
            elif batch and guard.changed(baseline.signature, observed.signature):
                reason = "screen_changed"
                break

    fresh = None
    if command.refresh and observed is not None:
        async with gate:
            if not active():
                return reply("paused", "stopped")
            if bridge.now() >= deadline:
                return reply("paused", "stale_frame")
            bridge.frame = observed
            bridge.frame_until = min(deadline, bridge.until)
            fresh = {**observed.payload(), "seconds": bridge.frame_until - bridge.now()}
    return reply("paused" if reason else "sent", reason, fresh)
