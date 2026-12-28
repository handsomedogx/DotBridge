"""DXGI changes in virtual desktop pixels. One owner thread per capture session."""

import time
from contextlib import ExitStack

import numpy as np
from PIL import Image

from app.adapters._duplication import open_outputs


def _area(box):
    x, y, right, bottom = box
    return (right - x) * (bottom - y)


def _merge(boxes):
    # Avoid a separate encoded image for every glyph or line in a moving window.
    result = []
    for box in boxes:
        for i, old in enumerate(result):
            union = (
                min(old[0], box[0]),
                min(old[1], box[1]),
                max(old[2], box[2]),
                max(old[3], box[3]),
            )
            gap = max(
                max(old[0], box[0]) - min(old[2], box[2]),
                max(old[1], box[1]) - min(old[3], box[3]),
            )
            if gap <= 8 and _area(union) <= _area(old) + _area(box) + 512:
                result[i] = union
                break
        else:
            result.append(box)
    return result


def _changed(mask, x, y, depth=0):
    """Tight bounds with splits at empty bands in coalesced DXGI rectangles."""
    ys = np.flatnonzero(mask.any(axis=1))
    if not ys.size:
        return []
    xs = np.flatnonzero(mask.any(axis=0))
    left, right = int(xs[0]), int(xs[-1]) + 1
    top, bottom = int(ys[0]), int(ys[-1]) + 1
    if depth < 4 and (right - left) * (bottom - top) > 1024:
        for axis, indices in enumerate((ys, xs)):
            if len(indices) < 2:
                continue
            gaps = np.diff(indices)
            index = int(gaps.argmax())
            if gaps[index] > 24:
                cut = int(indices[index + 1])
                if axis:
                    return _changed(mask[:, :cut], x, y, depth + 1) + _changed(
                        mask[:, cut:], x + cut, y, depth + 1
                    )
                return _changed(mask[:cut], x, y, depth + 1) + _changed(
                    mask[cut:], x, y + cut, depth + 1
                )
    return [(x + left, y + top, x + right, y + bottom)]


def _compare(desktop, surface, boxes, ox, oy, first, damage=None):
    changed = []
    for left, top, right, bottom in boxes:
        new = surface[top:bottom, left:right]
        x, y = left + ox, top + oy
        old = desktop[y : bottom + oy, x : right + ox]
        if not first:
            # BGRX alpha is not visible and may vary by graphics driver.
            mask = ((new ^ old) & 0xFFFFFF) != 0
            if not mask.any():
                continue
            # Preserve exact changes BEFORE coalescing PNGs. A wallpaper update
            # around a stationary window can encode as one full-screen image.
            if damage is not None:
                damage.append((x, y, mask))
            changed.extend(_changed(mask, x, y))
        old[:] = new
    return changed


def _patches(desktop, changed, first):
    height, width = desktop.shape
    full = (0, 0, width, height)
    if first:
        boxes = [full]
    elif not changed:
        return []
    else:
        boxes = _merge(changed) if len(changed) <= 256 else [full]
        if len(boxes) > 48 or sum(map(_area, boxes)) >= width * height * 0.80:
            boxes = [full]
    patches = []
    for l, t, r, b in boxes:
        # Own the bytes before either the staging texture or the cache is reused.
        image = Image.frombytes(
            "RGB", (r - l, b - t), desktop[t:b, l:r].tobytes(), "raw", "BGRX"
        )
        patches.append((l, t, image))
    return patches


def _decode_cursor(info, data):
    """Return BGRA and a separate XOR mask for legacy Windows pointers."""
    h, w, pitch = info.height, info.width, info.pitch
    if not w or not h or len(data) != h * pitch or w > 2048 or h > 4096:
        raise RuntimeError("dxgi_cursor_size")
    rows = np.frombuffer(data, np.uint8).reshape(h, pitch)
    if info.kind == 1 and h % 2 == 0 and pitch * 8 >= w:
        # Monochrome pointers store an AND plane followed by an XOR plane.
        keep, invert = np.split(np.unpackbits(rows, axis=1, count=w), 2)
        bgra = np.empty((h // 2, w, 4), dtype=np.uint8)
        bgra[:, :, :3] = invert[:, :, None] * 255
        bgra[:, :, 3] = ((keep == 0) | (invert == 1)) * 255
        xor = (keep & invert).astype(bool)
    elif info.kind in (2, 4) and pitch >= w * 4:
        bgra = rows[:, : w * 4].reshape(h, w, 4).copy()
        if info.kind == 2:
            return bgra, None
        xor = bgra[:, :, 3] != 0
        # Masked-color XOR with black is ordinary transparency.
        blank = xor & ~bgra[:, :, :3].any(axis=2)
        bgra[:, :, 3] = (~blank) * 255
        xor &= ~blank
    else:
        raise RuntimeError("dxgi_cursor_format")
    return bgra, xor if xor.any() else None


class _Pointer:
    def __init__(self):
        self.time = self.left = self.top = self.hot_x = self.hot_y = 0
        self.visible = False
        self.pixels = self.xor = self.last_shape = self.last_position = None

    def update(self, output, info, x, y):
        # A stale "hidden" event from the previous monitor must not override
        # a newer visible cursor on another output.
        if info.mouse_time and info.mouse_time >= self.time:
            self.time = info.mouse_time
            self.visible = bool(info.visible)
            self.left, self.top = x + info.position.x, y + info.position.y
        elif info.mouse_time:
            return
        if info.shape_size:
            shape, data = output.shape(info.shape_size)
            self.pixels, self.xor = _decode_cursor(shape, data)
            self.hot_x, self.hot_y = shape.hotspot.x, shape.hotspot.y

    def packet(self, desktop, *, force=False):
        position = (
            self.left + self.hot_x,
            self.top + self.hot_y,
            self.visible,
            self.hot_x,
            self.hot_y,
        )
        result = dict(zip(("x", "y", "visible", "hot_x", "hot_y"), position))
        if self.visible and self.pixels is not None:
            pixels = self.pixels
            if self.xor is not None:
                pixels = pixels.copy()
                yy, xx = np.where(self.xor)
                y, x = yy + self.top, xx + self.left
                h, w = desktop.shape
                valid = (y >= 0) & (x >= 0) & (y < h) & (x < w)
                rgb = desktop[y[valid], x[valid]].view(np.uint8).reshape(-1, 4)
                pixels[yy[valid], xx[valid], :3] ^= rgb[:, :3]
            if pixels is not self.last_shape and not np.array_equal(
                pixels, self.last_shape
            ):
                h, w, _ = pixels.shape
                result["shape"] = Image.frombytes(
                    "RGBA", (w, h), pixels.tobytes(), "raw", "BGRA"
                )
                self.last_shape = pixels
        if not force and position == self.last_position and "shape" not in result:
            return None
        self.last_position = position
        return result


class DxgiCapture:
    """Single-owner desktop duplicator. Discard and reconstruct on any error."""

    def __init__(self, device):
        self._stack = ExitStack()
        self._first = True
        self.damage = []
        self._pointer = _Pointer()
        screen = device["screen"]
        self._x, self._y = screen["x"], screen["y"]
        w, h = screen["width"], screen["height"]
        for monitor in device["monitors"]:
            x, y = monitor["x"] - self._x, monitor["y"] - self._y
            if (
                not 0 <= x < x + monitor["width"] <= w
                or not 0 <= y < y + monitor["height"] <= h
            ):
                raise RuntimeError("dxgi_layout_bounds")
        self._pixels = np.zeros((h, w), dtype=np.uint32)
        try:
            self._outputs = open_outputs(self._stack, device["monitors"])
        except BaseException:
            self.close()
            raise

    def _poll_output(self, output, timeout_ms):
        x, y = output.x - self._x, output.y - self._y
        full = (0, 0, output.width, output.height)
        started = time.monotonic()
        while True:
            with output.acquire(timeout_ms, first=self._first) as frame:
                if frame is None:  # A successful DXGI timeout is a static desktop.
                    return []
                info, resource = frame
                self._pointer.update(output, info, x, y)
                if self._first and not info.present:
                    # The first acquire often only announces the pointer and
                    # returns an uninitialized (black) texture.
                    if time.monotonic() - started > 1:
                        raise RuntimeError("dxgi_first_frame_timeout")
                    continue
                boxes = [full] if self._first else output.candidates(info)
                if not boxes:
                    return []
                boxes = _merge(boxes) if len(boxes) <= 64 else [full]
                with output.read(resource, boxes) as surface:
                    return _compare(
                        self._pixels, surface, boxes, x, y, self._first, self.damage
                    )

    def poll(self, timeout_ms: int):
        self.damage = []
        if self._pixels is None:
            raise RuntimeError("dxgi_closed")
        if type(timeout_ms) is not int or not 0 <= timeout_ms <= 1000:
            raise ValueError("dxgi_timeout")
        changed = []
        for output in self._outputs:
            changed.extend(self._poll_output(output, timeout_ms // len(self._outputs)))
        patches = _patches(self._pixels, changed, self._first)
        self._first = False
        # Full frames resize (and clear) both Canvas layers. Reapply pointer
        # position even when a large animation did not move the mouse.
        full = len(patches) == 1 and patches[0][2].size == self._pixels.shape[::-1]
        return patches, self._pointer.packet(self._pixels, force=full)

    def close(self):
        self.damage = []
        self._stack.close()
        self._pixels = None
        self._pointer = None
