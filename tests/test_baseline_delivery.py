"""Stage diagnostics and single-shot baselines. No actual desktop, ICE or input."""

import asyncio
import time
from types import SimpleNamespace

import pytest
from PIL import Image
from test_sync63 import ack, connect, poll, trial  # noqa: F401

from app.core.adaptive import Reference
from app.core.delivery import Delivery
from app.core.ice_trace import IceTrace


def test_initial_and_requested_baselines_have_independent_diagnostics(trial):  # noqa: F811
    tab, _ = trial
    sid = connect(tab)
    for options in ({}, {"reset": True, "sync_id": "manual-sync-1"}):
        status, first = poll(tab, sid, **options)
        assert status["syncing"] and first["base_frame_id"] is None
        status, next_frame = poll(tab, sid, ack=ack(first))
        assert not status["syncing"] and next_frame is None
    events = tab.get("/api/live/diagnostics").raise_for_status().json()["events"]
    stages = ("桌面捕获成功", "首帧已编码", "首帧已提交到通道", "收到画面确认")
    assert [e["event"] for e in events if e["event"] in stages] == list(stages) * 2
    assert all(e["detail"] for e in events if e["event"] in stages)


def test_latest_error_survives_long_running_trace():
    trace = IceTrace()
    for _ in range(80):
        trace.add("重新同步")
    trace.add("等待 ACK 超时", error=True)
    events = trace.payload()["events"]
    assert [r["seq"] for r in events] == list(range(18, 82))
    assert events[-1]["error"]


def test_no_idle_tile_retransmission_even_when_first_frame_is_lossy():
    # Simulate a low-credit full-screen WebP and a minute of healthy DXGI
    # polling without desktop updates. No new versions or tiles may be sent.
    now = time.monotonic()
    surface = Image.new("RGB", (100, 100))
    stream = SimpleNamespace(
        reset=False, sampled=now, history=SimpleNamespace(entries={"id": True})
    )
    delivery = Delivery(stream)
    delivery.raw = surface
    delivery.base = Reference("id", surface, frozenset({(0, 0)}), 1.0, now - 60)
    assert asyncio.run(delivery._step(None)) > 0
    assert not delivery.flight and not delivery.pending
    delivery.repair_due = True
    delivery.reset()
    assert not delivery.repair_due


@pytest.mark.parametrize("stage", ["画面编码", "画面发送"])
def test_stage_error_contains_no_payload(stage):
    async def run():
        events = []
        stream = SimpleNamespace(
            owns=lambda: True, stop=lambda: events.append(True), trace=IceTrace()
        )
        delivery = Delivery(stream)

        async def fail(pool):
            delivery.stage = stage
            raise RuntimeError("not-for-client")

        delivery._step = fail
        await delivery.run()
        assert events
        failure = stream.trace.events[-1]
        assert failure["event"] == stage + "失败"
        assert failure["detail"] == "RuntimeError" and failure["error"]

    asyncio.run(run())
