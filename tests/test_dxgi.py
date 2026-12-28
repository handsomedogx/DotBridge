"""Synthetic DXGI surfaces and metadata. No real input or desktop access."""

from contextlib import contextmanager
from types import SimpleNamespace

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
            assert not first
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
