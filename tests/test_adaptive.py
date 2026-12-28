"""Adaptive encoding and ACK-state invariants without Windows capture or TURN."""

import asyncio
import io
import time
from types import SimpleNamespace

import pytest
from PIL import Image

from app.api.models import StreamConnect
from app.core.adaptive import Budget, Encoder, Reference
from app.core.compat import PollStream, SocketStream
from app.core.delivery import Delivery, Flight
from app.core.stream import ScreenStream
from app.core.targets import TargetRejected


@pytest.mark.parametrize(
    ("mode", "rate", "fps"),
    [("ai", 250000, 8), ("balanced", 500000, 15), ("smooth", 1000000, 30)],
)
def test_credit_and_overhead(mode, rate, fps):
    b = Budget(mode, 0)
    assert (b.rate, b.fps) == (rate, fps)
    assert b.debit(b.cap, 0)
    assert not b.debit(1, 0)
    assert b.debit(360, 0, control=True)
    assert b.available(0.1) == int(0.1 * rate) - 360
    for n in range(1, 601):
        b.debit(350, n / 10, control=True)
        b.debit(30000, n / 10)
    assert b.total <= 60 * rate + b.cap


def test_lossy_then_tiled_repair_is_exact_and_preserves_original_reference():
    image = Image.effect_noise((720, 480), 70).convert("RGB")
    enc = Encoder()
    result = enc.encode(image, None, [], {"png", "webp"}, 60000, 0, False)
    assert result.encoding == "webp" and sum(map(len, result.parts)) <= 60000
    assert result.lossy
    canvas = Image.open(io.BytesIO(result.parts[0])).convert("RGB").resize(image.size)
    assert canvas.tobytes() != image.tobytes()
    base = Reference("s.1", image, result.lossy, result.scale, 0)
    for i in range(100):
        update = enc.encode(
            image, base, [], {"png", "webp"}, 60000, 0, False, repair=True
        )
        assert sum(map(len, update.parts)) <= 60000 and update.encoding == "png"
        assert len(update.lossy) < len(base.lossy)
        for r, part in zip(update.regions, update.parts, strict=True):
            canvas.paste(Image.open(io.BytesIO(part)), tuple(r[:2]))
        base = Reference(str(i), image, update.lossy, update.scale, 0)
        if not base.lossy:
            break
    assert not base.lossy and canvas.tobytes() == image.tobytes()


def test_merge_against_acknowledged_pixels_not_last_source():
    first = Image.new("RGB", (1024, 512), "black")
    raw = first.copy()
    raw.paste("red", (1, 3, 20, 44))
    raw.paste("blue", (950, 310, 960, 330))
    base = Reference("s.1", first, frozenset(), 1, 0)
    delta = Encoder().encode(raw, base, None, {"png", "webp"}, 54000, 0, False)
    assert delta.encoding == "png" and len(delta.regions) == 2
    canvas = first.copy()
    for r, part in zip(delta.regions, delta.parts, strict=True):
        canvas.paste(Image.open(io.BytesIO(part)), tuple(r[:2]))
    assert canvas.tobytes() == raw.tobytes()


def test_ack_does_not_advance_on_wrong_session_version_or_incomplete_send():
    history = SimpleNamespace(acknowledge=lambda _id, now: True)
    stream = SimpleNamespace(
        id="s", history=history, bridge=SimpleNamespace(now=time.monotonic)
    )
    delivery = Delivery(stream)
    delivery.adaptive = True
    source = Reference("s.42", Image.new("RGB", (10, 10)), frozenset(), 1, 0)
    delivery.flight = Flight(source, 150)
    assert not delivery.ack("s:42:s.42")
    delivery.flight.submitted = time.monotonic()
    for wrong in ("s.42", "x:42:s.42", "s:41:s.42", "s:43:s.43", "s:42:x.42"):
        assert not delivery.ack(wrong) and not delivery.base
    assert delivery.ack("s:42:s.42") and delivery.base is source
    assert delivery.flight is None and not delivery.ack("s:42:s.42")


def test_all_intermediate_changes_retained_without_growing_a_list():
    d = Delivery(None)
    d.observe([(0, 0, Image.new("RGB", (400, 10)))], None, True, True, 0)
    d.hints = []
    for i in range(300):
        d.observe([(i, 1, Image.new("RGB", (1, 1), "red"))], None, True, False, i + 1)
    assert d.hints is None and d.merged == 300
    assert d.raw.getpixel((0, 1)) == d.raw.getpixel((299, 1)) == (255, 0, 0)
    assert d.pending and not d.flight and not d.base
    d.reset()
    assert not d.raw and not d.pending


def test_small_text_prefers_waiting_to_artifacts():
    image = Image.effect_noise((180, 90), 90).convert("RGB")
    assert Encoder().encode(image, None, [], {"png", "webp"}, 10000, 0, False) is None
    assert (
        Encoder().encode(image, None, [], {"png", "webp"}, 60000, 0, False).encoding
        == "png"
    )


def test_versioned_ack_even_if_browser_only_negotiates_png():
    s = SimpleNamespace(delivery=Delivery(None))
    ScreenStream.configure(s, StreamConnect(transport="ws"))
    assert not s.delivery.adaptive
    ScreenStream.configure(s, StreamConnect(transport="ws", codecs=["png"]))
    assert s.delivery.adaptive


def test_mapping_change_invalidates_old_confirmed_coordinates():
    item = SimpleNamespace(mapping_id="old")
    s = SimpleNamespace(
        history=SimpleNamespace(lookup=lambda *_: item),
        delivery=SimpleNamespace(mapping_id="old"),
        bridge=SimpleNamespace(now=time.monotonic),
    )
    assert ScreenStream._observation(s, "s.1") is item
    s.delivery.mapping_id = "new"
    with pytest.raises(TargetRejected) as error:
        ScreenStream._observation(s, "s.1")
    assert error.value.detail == "screen_changed"


def test_unsent_socket_chunks_are_abandoned_after_capture_reset():
    sent = []
    stream = SimpleNamespace(owns=lambda: True, reset=False)
    stream.delivery = Delivery(stream)

    async def reset_after_first(data):
        sent.append(data[0])
        stream.delivery.reset()

    stream._write = reset_after_first
    asyncio.run(SocketStream._send(stream, bytes(120000)))
    assert sent == [5] and stream.buffered_bytes == 0


def test_poll_never_returns_a_queued_obsolete_picture():
    async def trial():
        reasons = []
        s = SimpleNamespace(
            capture_task=True,
            polling=False,
            ack=None,
            owns=lambda: True,
            updates=asyncio.Queue(maxsize=1),
            delivered=asyncio.Event(),
            _control=lambda *args, **kwargs: b"pong",
            request_reset=reasons.append,
        )
        s.delivery = Delivery(s)
        s.updates.put_nowait((0, time.monotonic() - 1, b"obsolete"))
        data = await PollStream.poll(s, SimpleNamespace(ack=None, reset=False, ping=1))
        assert reasons and s.delivered.is_set() and data.endswith(b"pong")
        assert b"obsolete" not in data

    asyncio.run(trial())


def test_stale_sample_never_enters_encoder_or_transport():
    s = SimpleNamespace(sampled=time.monotonic() - 2, reset=False)
    d = Delivery(s)
    d.observe([(0, 0, Image.new("RGB", (100, 100)))], None, True, True, s.sampled)
    assert asyncio.run(d._step(None)) > 0 and d.pending and not d.flight


def test_resolution_upgrade_waits_for_input_burst_to_end():
    d = Delivery(None)
    d.hot_until = 50
    for i in range(50):
        d._adapt(3, 80, 1000, i)
    assert d.level == 3 and d.headroom == 0
    for i in range(50, 60):
        d._adapt(3, 80, 1000, i)
    assert d.level == 2
