"""Synthetic DXGI surfaces and metadata. No real input or desktop access."""

import sys
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest
from PIL import Image

from app.adapters import _duplication as sdk
from app.adapters import dxgi


class Surface:
    def __init__(self, x=-60, y=0, width=160, height=100):
        self.x, self.y, self.width, self.height = x, y, width, height
        # Real staging resources usually have a padded row pitch.
        self.image = np.zeros((height, width + 3), np.uint32)[:, :width]
        self.frames = []
        self.reads = []
        self.released = 0

    def present(self, *boxes, **kwargs):
        info = {"mouse_time": 0, "shape_size": 0, "present": True}
        self.frames.append(SimpleNamespace(boxes=boxes, **(info | kwargs)))

    @contextmanager
    def acquire(self, timeout, first):
        if not self.frames:
            yield None
            return
        try:
            frame = self.frames.pop(0)
            yield frame, self.image
        finally:
            self.released += 1

    def candidates(self, info):
        return info.boxes

    @contextmanager
    def read(self, resource, boxes):
        self.reads.append(boxes)
        yield self.image

    def shape(self, size):
        return sdk.ShapeInfo(2, 2, 1, 8, sdk.wt.POINT(1, 0)), bytes.fromhex(
            "ff0000ff 0000ffff"
        )


def capture(monkeypatch, *outputs):
    monkeypatch.setattr(
        dxgi, "_capture_baseline", lambda _: pytest.fail("unexpected fallback")
    )
    screen = {"x": -60, "y": 0, "width": 160, "height": 100}
    monitors = [
        {"x": o.x, "y": o.y, "width": o.width, "height": o.height} for o in outputs
    ]
    monkeypatch.setattr(dxgi, "open_outputs", lambda stack, monitors: outputs)
    return dxgi.DxgiCapture({"screen": screen, "monitors": monitors})


def test_mouse_only_first_acquire_not_used_as_baseline(monkeypatch):
    out = Surface()
    cap = capture(monkeypatch, out)
    out.present(
        mouse_time=1,
        position=sdk.wt.POINT(10, 15),
        visible=True,
        shape_size=8,
        present=False,
    )
    out.image[:] = 0x112233
    out.present()
    ((x, y, first),), pointer = cap.poll(40)
    assert (x, y, first.size) == (0, 0, (160, 100))
    assert first.getpixel((0, 0)) == (17, 34, 51)
    assert out.released == 2 and len(out.reads) == 1
    assert (pointer["x"], pointer["y"]) == (11, 15)
    assert pointer["shape"].getpixel((1, 0)) == (255, 0, 0, 255)
    out.present(
        mouse_time=2, position=sdk.wt.POINT(30, 20), visible=True, present=False
    )
    patches, move = cap.poll(40)
    assert patches == [] and len(out.reads) == 1
    assert move == {"visible": True, "x": 31, "y": 20, "hot_x": 1, "hot_y": 0}
    assert cap.poll(40) == ([], None)
    out.image[:] = 0
    out.present((0, 0, 160, 100))
    patches, same_position = cap.poll(40)
    assert patches[0][2].size == (160, 100)
    assert same_position == move
    cap.close()
    cap.close()
    with pytest.raises(RuntimeError, match="closed"):
        cap.poll(40)


def test_static_dirty_and_alpha_only_changes_are_silent(monkeypatch):
    out = Surface()
    cap = capture(monkeypatch, out)
    out.present()
    cap.poll(0)
    for alpha in (0, 0xFF000000, 0, 0x80000000):
        out.image[:] = alpha
        out.present((0, 0, 160, 100))
        assert cap.poll(0) == ([], None)


def test_negative_origin_disjoint_monitors_updates_and_gap(monkeypatch):
    left = Surface(width=60)
    right = Surface(x=10, width=90)
    cap = capture(monkeypatch, left, right)
    for panel in (left, right):
        panel.image[:] = 0xFFFFFF
        panel.present()
    ((_, _, screen),), _ = cap.poll(0)
    assert screen.getpixel((65, 1)) == (0, 0, 0)
    right.image[12:16, 30:40] = 0xFF0000
    right.present((0, 0, 80, 100))
    ((x, y, patch),), _ = cap.poll(0)
    assert (x, y, patch.size) == (100, 12, (10, 4))
    assert patch.getpixel((0, 0)) == (255, 0, 0)
    assert screen.getpixel((100, 12)) == (255, 255, 255)


def test_move_metadata_covers_both_ends_and_dirty_even_if_overlapping(monkeypatch):
    out = sdk.Output.__new__(sdk.Output)
    out.dupe = object()
    records = {
        sdk._moves: [sdk._Move(sdk.wt.POINT(0, 1), sdk.wt.RECT(2, 3, 12, 13))],
        sdk._dirty: [sdk.wt.RECT(0, 0, 20, 2)],
    }
    monkeypatch.setattr(sdk, "_metadata", lambda _, method, *args: records[method])
    assert out.candidates(sdk._Frame(metadata_size=40)) == [
        (0, 0, 20, 2),
        (2, 3, 12, 13),
        (0, 1, 10, 11),
    ]
    out.width, out.height = 20, 20
    assert out.candidates(sdk._Frame(present=1)) == [(0, 0, 20, 20)]
    assert out.candidates(sdk._Frame(mouse_time=1)) == []


def test_reconstruct_coalesced_regions_scroll_and_full_fallback(monkeypatch):
    out = Surface()
    cap = capture(monkeypatch, out)
    full = (0, 0, 160, 100)
    out.present()
    ((_, _, screen),), _ = cap.poll(0)
    out.image[1:5, 1:10] = 0xFFFFFF
    out.image[90:95, 130:151] = 0xFFFF00
    out.present(full)
    patches, _ = cap.poll(0)
    assert len(patches) == 2
    for x, y, image in patches:
        screen.paste(image, (x, y))
    rng = np.random.default_rng(42)
    for i in range(30):
        if i % 3 == 0:
            out.image[:] = rng.integers(2**24, size=out.image.shape)
            out.present(full)
        else:
            out.image[5:80] = out.image[:75]
            out.image[:5] = 0
            out.present((0, 0, 160, 5), (0, 0, 160, 75), (0, 5, 160, 80))
        patches, _ = cap.poll(0)
        if i % 3 == 0:
            assert len(patches) == 1 and patches[0][2].size == screen.size
        for x, y, image in patches:
            screen.paste(image, (x, y))
        expected = Image.frombytes(
            "RGB", screen.size, out.image.tobytes(), "raw", "BGRX"
        )
        assert screen.tobytes() == expected.tobytes()


def test_monochrome_and_masked_cursor_transparency_and_xor():
    pointer = dxgi._Pointer()
    pointer.visible = True
    desktop = np.full((1, 4), 0x204060, np.uint32)
    # AND=0011, XOR=0101 -> black, white, transparent, inverted.
    pointer.pixels, pointer.xor = dxgi._decode_cursor(
        sdk.ShapeInfo(1, 4, 2, 1), bytes((0x30, 0x50))
    )
    shape = pointer.packet(desktop)["shape"]
    assert list(shape.get_flattened_data()) == [
        (0, 0, 0, 255),
        (255, 255, 255, 255),
        (0, 0, 0, 0),
        (223, 191, 159, 255),
    ]
    assert pointer.packet(desktop) is None
    desktop[0, 3] = 0
    assert pointer.packet(desktop)["shape"].getpixel((3, 0)) == (255, 255, 255, 255)
    pointer.pixels, pointer.xor = dxgi._decode_cursor(
        sdk.ShapeInfo(4, 3, 1, 12), bytes.fromhex("0000ffff 000000ff 0000ff00")
    )
    assert list(pointer.packet(desktop)["shape"].get_flattened_data()) == [
        (223, 64, 96, 255),
        (0, 0, 0, 0),
        (255, 0, 0, 255),
    ]


def test_layout_change_and_acquisition_errors_fail_closed(monkeypatch):
    with pytest.raises(RuntimeError, match="layout_bounds"):
        capture(monkeypatch, Surface(width=170))
    out = Surface()
    cap = capture(monkeypatch, out)
    with pytest.raises(ValueError):
        cap.poll(-1)
    out.present()
    cap.poll(0)
    out.present((1, 2, 3, 4))

    def fail(*args):
        raise OSError("access lost")

    monkeypatch.setattr(out, "read", fail)
    with pytest.raises(OSError, match="access lost"):
        cap.poll(0)
    assert out.released == 2


def test_native_timeout_is_a_single_bounded_wait_and_other_errors_propagate(
    monkeypatch,
):
    out = sdk.Output.__new__(sdk.Output)
    out.dupe = object()
    waits = []

    def acquire(dupe, wait, info, resource):
        waits.append(wait)
        return sdk.ct.c_int32(sdk._WAIT_TIMEOUT).value

    monkeypatch.setattr(sdk, "_acquire", acquire)
    with out.acquire(1000, first=True) as frame:
        assert frame is None
    with out.acquire(17, first=False) as frame:
        assert frame is None
    assert waits == [40, 17]
    monkeypatch.setattr(sdk, "_acquire", lambda *_: sdk.ct.c_int32(0x887A0026).value)
    with pytest.raises(OSError, match="887a0026"), out.acquire(40, first=True):
        pytest.fail("Access loss cannot fall back to a different desktop")


@pytest.mark.parametrize("pointer_frames", [0, 1, 2])
def test_no_present_seeds_once_then_real_dxgi_reconciles_and_resumes_deltas(
    monkeypatch, pointer_frames
):
    out = Surface()
    cap = capture(monkeypatch, out)
    for _ in range(pointer_frames):
        out.present(present=False)
    calls = []

    def seed(device):
        calls.append(device["screen"])
        return Image.new("RGB", (160, 100), (0x11, 0x22, 0x33))

    monkeypatch.setattr(dxgi, "_capture_baseline", seed)
    ((x, y, initial),), _ = cap.poll(40)
    assert (x, y, initial.size) == (0, 0, (160, 100))
    assert calls == [{"x": -60, "y": 0, "width": 160, "height": 100}]
    assert cap.baseline_source == "mss"
    assert not out.reads and out.released == pointer_frames
    assert initial.getpixel((50, 30)) == (0x11, 0x22, 0x33)
    assert cap.damage == []
    out.present(present=False)
    for _ in range(100):
        assert cap.poll(40) == ([], None)
        assert cap.damage == []
    assert len(calls) == 1 and not out.reads

    # The initial DXGI dirty region omits an update relative to MSS.
    out.image[:] = 0xFF112233
    out.image[20, 30] = 0xFFFF0000
    out.present((1, 2, 3, 4))
    ((x, y, patch),), _ = cap.poll(40)
    assert out.reads == [[(0, 0, 160, 100)]]
    assert (x, y, patch.size, patch.getpixel((0, 0))) == (30, 20, (1, 1), (255, 0, 0))
    assert initial.getpixel((30, 20)) == (0x11, 0x22, 0x33)
    assert len(cap.damage) == 1 and cap.damage[0][2].sum() == 1
    out.present((1, 2, 3, 4))
    assert cap.poll(40) == ([], None)
    assert out.reads[-1] == [(1, 2, 3, 4)]
    assert len(calls) == 1


def test_one_idle_monitor_requires_a_complete_virtual_desktop_baseline(monkeypatch):
    left, right = Surface(width=60), Surface(x=10, width=90)
    cap = capture(monkeypatch, left, right)
    left.image[:] = 0xFFFFFF
    left.present()
    snapshot = Image.new("RGB", (160, 100))
    snapshot.paste("#332211", (0, 0, 60, 100))
    snapshot.paste("#778899", (70, 0, 160, 100))
    monkeypatch.setattr(dxgi, "_capture_baseline", lambda _: snapshot.copy())
    ((_, _, screen),), _ = cap.poll(40)
    assert screen.tobytes() == snapshot.tobytes()
    assert cap.baseline_source == "mss"
    left.image[:] = 0x332211
    right.image[:] = 0x778899
    left.present((1, 1, 2, 2))
    right.present((1, 1, 2, 2))
    assert cap.poll(40) == ([], None)
    assert left.reads[-1] == [(0, 0, 60, 100)]
    assert right.reads[-1] == [(0, 0, 90, 100)]
    assert cap.damage == []


def test_bad_fallback_never_publishes_a_blank_base(monkeypatch):
    out = Surface()
    cap = capture(monkeypatch, out)
    monkeypatch.setattr(dxgi, "_capture_baseline", lambda _: Image.new("RGB", (80, 50)))
    with pytest.raises(RuntimeError, match="mss_baseline_invalid"):
        cap.poll(40)
    assert cap.baseline_source is None
    out.present()
    ((_, _, first),), _ = cap.poll(40)
    assert first.size == (160, 100) and cap.baseline_source == "dxgi"


@pytest.mark.parametrize(
    "availability, same_layout, expected",
    [
        ([False], True, "desktop_unavailable"),
        ([True, False], True, "dxgi_desktop_changed"),
        ([True, True], False, "dxgi_desktop_changed"),
        ([True, True], True, None),
    ],
)
def test_mss_requires_same_interactive_desktop_and_layout(
    monkeypatch, availability, same_layout, expected
):
    device = {"screen": {"x": -60, "y": 0, "width": 160, "height": 100}}
    adapter = Mock()
    adapter.device.return_value = device if same_layout else {}
    adapter.capture.return_value = Image.new("RGB", (160, 100))
    monkeypatch.setitem(
        sys.modules,
        "app.adapters.windows",
        SimpleNamespace(WindowsAdapter=lambda: adapter),
    )
    monkeypatch.setitem(
        sys.modules,
        "app.portable.windows",
        SimpleNamespace(desktop_available=Mock(side_effect=availability)),
    )
    if expected:
        with pytest.raises(RuntimeError, match=expected):
            dxgi._capture_baseline(device)
    else:
        assert dxgi._capture_baseline(device) is adapter.capture.return_value
    if availability[0]:
        adapter.capture.assert_called_once_with(device["screen"])
    else:
        adapter.capture.assert_not_called()
