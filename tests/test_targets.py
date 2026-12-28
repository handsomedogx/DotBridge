"""V6.1 target stability, without any operating system input."""

import asyncio
import time
from types import SimpleNamespace
from uuid import uuid4

import numpy as np
import pytest
from PIL import Image
from test_api import PASSWORD, browser
from test_workspace import Workspace

from app.adapters.dxgi import _compare, _patches
from app.adapters.windows import WindowFocus
from app.api.models import (
    Click,
    Drag,
    Element,
    Execution,
    Key,
    Move,
    Scroll,
    Text,
    Window,
)
from app.core.config import Settings
from app.core.screen import Frame, _layout
from app.core.stream import ScreenStream
from app.core.targets import FrameHistory, TargetRejected, point_region
from app.main import create_app

SCREEN = {"x": -80, "y": -10, "width": 160, "height": 120}
FOCUS = WindowFocus(42, 90, 101, (-80, -10, 80, 110))
POINT = Click(type="click", x=80, y=60)


def layout(dpi=96):
    return {
        "screen": SCREEN.copy(),
        "monitors": [{**SCREEN, "dpi_x": dpi, "dpi_y": dpi, "primary": True}],
    }


def publish(
    history,
    n,
    *,
    focus=FOCUS,
    keyboard=(29,),
    point=None,
    now=None,
    damage=None,
    reset=False,
    ack=True,
    prefix="example",
):
    frame = Frame(
        SCREEN,
        SCREEN,
        160,
        120,
        _layout(layout()),
        b"",
        "live",
        focus,
        b"",
        {"nodes": []},
    )
    frame.id = f"{prefix}.{n}"
    patches = [] if not point else [(point[0], point[1], Image.new("RGB", (1, 1)))]
    at = n if now is None else now
    item = history.publish(
        frame, n, at, keyboard=keyboard, patches=patches, damage=damage, reset=reset
    )
    history.mark_sent(frame.id)
    if ack:
        history.acknowledge(frame.id, at)
    return item


def test_full_frame_with_unchanged_window_is_not_global_damage():
    history = FrameHistory(30)
    origin = publish(history, 1)
    old = np.zeros((120, 160), np.uint32)
    new = np.full_like(old, 0x123456)
    new[46:75, 66:95] = 0
    damage = []
    boxes = _compare(old, new, [(0, 0, 160, 120)], 0, 0, False, damage)
    assert _patches(old, boxes, False)[0][2].size == (160, 120)
    publish(history, 2, damage=damage)
    history.check_pixels(origin, POINT)
    with pytest.raises(TargetRejected) as caught:
        history.check_pixels(origin, Click(type="click", x=12, y=35))
    assert caught.value.detail == "target_changed"


@pytest.mark.parametrize("kind", [Click, Move, Scroll])
def test_dirty_inside_target_is_remembered_after_restore(kind):
    h = FrameHistory(30)
    ref = publish(h, 1)
    step = kind(
        type=kind.__name__.lower(),
        x=80,
        y=60,
        **({"steps": 1} if kind is Scroll else {}),
    )
    publish(h, 2, point=(87, 60))
    h.check_pixels(ref, step)
    publish(h, 3, point=(86, 60))
    publish(h, 4, point=(86, 60))
    fresh = publish(h, 5, point=(0, 0))
    with pytest.raises(TargetRejected) as caught:
        h.check_pixels(ref, step)
    assert caught.value.regions["target"] == {
        "kind": step.type,
        "x": -6,
        "y": 44,
        "width": 13,
        "height": 13,
    }
    assert caught.value.regions["change"] == {"x": 6, "y": 50, "width": 1, "height": 1}
    h.check_pixels(fresh, step)


@pytest.mark.parametrize(
    ("point", "kind"),
    [
        ((15, 15), "drag_start"),
        ((130, 95), "drag_end"),
        ((72, 55), "drag_path"),
        ((60, 96), None),
        ((89, 19), None),
    ],
)
def test_drag_corridor_not_bounding_box(point, kind):
    h = FrameHistory(30)
    ref = publish(h, 1)
    publish(h, 2, point=point)
    drag = Drag(type="drag", x=15, y=15, to_x=130, to_y=95)
    if kind:
        with pytest.raises(TargetRejected) as caught:
            h.check_pixels(ref, drag)
        assert caught.value.regions["target"]["kind"] == kind
    else:
        h.check_pixels(ref, drag)


def test_ack_is_per_observation_and_never_moves_backwards():
    h = FrameHistory(30, 3)
    a = publish(h, 1, ack=False)
    b = publish(h, 2)
    with pytest.raises(TargetRejected, match="stale_frame"):
        h.lookup(a.frame.id, 2)
    assert h.acknowledge(a.frame.id, 3)
    assert h.ack == b.frame.id and h.lookup(a.frame.id, 3) is a
    assert not h.acknowledge("foreign.1", 3)
    publish(h, 3)
    publish(h, 4)
    with pytest.raises(TargetRejected, match="history_missing"):
        h.lookup(a.frame.id, 4)
    with pytest.raises(TargetRejected, match="history_missing"):
        h.lookup(b.frame.id, 33)


def test_static_source_retains_its_validity_until_superseded_and_reset_invalidates():
    h = FrameHistory(30)
    a = publish(h, 1)
    assert h.lookup(a.frame.id, 200) is a
    publish(h, 2, now=201)
    assert h.lookup(a.frame.id, 230) is a
    with pytest.raises(TargetRejected, match="history_missing"):
        h.lookup(a.frame.id, 231)
    previous = h.epoch
    publish(h, 3, now=232, reset=True)
    assert previous != h.epoch
    with pytest.raises(TargetRejected, match="history_missing"):
        h.lookup(a.frame.id, 232)
    with pytest.raises(RuntimeError, match="non_contiguous_capture"):
        publish(h, 5)
    assert h.stamps is None and not h.entries


class Active(ScreenStream):
    def _is_open(self):
        return True

    async def _close_transport(self):
        pass


def test_step_specific_guards_do_not_depend_on_global_version():
    async def run():
        adapter = Workspace()
        adapter.device = layout
        adapter.focus = lambda: FOCUS
        adapter.keyboard_focus = lambda _: (29,)
        adapter.target_visible = lambda f, x, y: True
        owner = SimpleNamespace()
        bridge = SimpleNamespace(
            adapter=adapter,
            config=Settings(password=PASSWORD),
            owner=owner,
            until=100,
            now=lambda: 10,
        )
        s = bridge.live = Active(bridge, owner)
        s.reset = False
        s.sampled = s.pinged = time.monotonic()

        def add(n, **kw):
            entry = publish(s.history, n, prefix=s.id, **kw)
            s.frame = entry.frame
            s.window_id = entry.window_id
            s.ack = s.history.ack
            return s.frame

        obs = add(1)
        add(2, point=(152, 117), ack=False)
        try:
            result = s.checked(obs.id)
            assert result.id == obs.id
            s.verify_target(result, POINT, (0, 50))
            with pytest.raises(TargetRejected, match="stale_frame"):
                s.checked("foreign.1")
            adapter.target_visible = lambda f, x, y: False
            with pytest.raises(TargetRejected, match="target_occluded"):
                s.verify_target(obs, POINT, (0, 50))
            adapter.target_visible = lambda f, x, y: True
            adapter.device = lambda: layout(120)
            with pytest.raises(TargetRejected, match="screen_changed"):
                s.verify_target(obs, POINT, (0, 50))
            adapter.device = layout
            key = Key(type="key", keys=["ctrl", "a"])
            text = Text(type="text", text="hello")
            add(3, point=(80, 60))
            s.verify_target(obs, key, None)
            s.verify_target(obs, text, None)
            with pytest.raises(TargetRejected, match="target_changed"):
                s.verify_target(obs, POINT, (0, 50))
            adapter.keyboard_focus = lambda _: (30,)
            with pytest.raises(TargetRejected, match="focus_changed"):
                s.verify_target(obs, text, None)
            add(4, keyboard=(30,))
            adapter.keyboard_focus = lambda _: (29,)
            current = add(5)
            with pytest.raises(TargetRejected, match="focus_changed"):
                s.verify_target(obs, key, None)
            s.verify_target(current, key, None)
            s.tree_until = 20
            tree = {"nodes": []}
            current.tree = tree
            add(6, point=(80, 60)).tree = tree
            s.verify_target(
                current,
                Element(type="element", element_id="button", action="invoke"),
                {"bounds": SCREEN},
            )
            moved = FOCUS._replace(rect=(-79, -10, 81, 110))
            adapter.focus = lambda: moved
            add(7, focus=moved)
            with pytest.raises(TargetRejected, match="window_changed"):
                s.verify_target(current, POINT, (0, 50))
            win = Window(type="window", window_id="selected")
            s.verify_target(current, win, {"rect": SCREEN})
            s.sampled -= 2
            for step, target in ((POINT, (0, 50)), (key, None), (win, {})):
                with pytest.raises(TargetRejected, match="stale_frame"):
                    s.verify_target(current, step, target)
        finally:
            await s.close()

    asyncio.run(run())


def test_region_dpi_and_boundaries():
    frame = publish(FrameHistory(30), 1).frame
    frame._layout = _layout(layout(144))
    assert point_region(frame, -80, -10, "click") == {
        "kind": "click",
        "x": -80,
        "y": -10,
        "width": 10,
        "height": 10,
    }


def test_execution_wait_value():
    command = {"frame_id": "id", "action_id": str(uuid4()), "actions": [POINT]}
    assert Execution(**command).wait_ms == 150
    assert Execution(**command, wait_ms=0).wait_ms == 0


def test_change_after_reservation_preserves_receipt(monkeypatch):
    # Simulate a real target change while waiting for the post-request poll.
    from test_compat_security import acquire, connect, first_http, packets
    from test_execute import execute

    adapter = Workspace()
    adapter.device = layout
    adapter.focus = lambda: FOCUS

    class Fake:
        def __init__(self, _):
            self.first = True

        def poll(self, timeout_ms):
            if self.first:
                self.first = False
                return [(0, 0, Image.new("RGB", (160, 120)))], None
            time.sleep(0.01)
            return [], None

        def close(self):
            pass

    async def race(stream):
        h = stream.history
        publish(h, 2, point=(80, 60), prefix=stream.id, now=stream.bridge.now())
        return True

    monkeypatch.setattr(ScreenStream, "wait_for_capture", race)
    app = create_app(
        Settings(password=PASSWORD, port=8765), adapter=adapter, capture_factory=Fake
    )
    with browser(app) as tab:
        acquire(tab)
        sid = connect(tab, "http")["session_id"]
        frame = first_http(tab, sid)
        assert list(
            packets(
                tab.post(
                    "/api/live/poll",
                    json={"session_id": sid, "ack": frame["frame_id"], "ping": 1},
                )
            )
        )
        cmd = execute(frame, POINT.model_dump(), refresh=False)
        result = tab.post("/api/execute", json=cmd).raise_for_status().json()
        assert result["status"] == "paused" and result["reason"] == "target_changed"
        assert not adapter.events and result["completed"] == 0
        rec = tab.get("/api/actions/" + cmd["action_id"]).json()
        assert rec["change"] == result["change"] and rec["target"] == result["target"]
        assert tab.post("/api/execute", json=cmd).status_code == 409
