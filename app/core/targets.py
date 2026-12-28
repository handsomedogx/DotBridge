"""Observation history and physical target checks, shared by every screen transport."""

import secrets
from collections import OrderedDict
from copy import copy
from dataclasses import dataclass
from math import ceil, hypot
from threading import RLock

import numpy as np
from fastapi import HTTPException

from app.api.models import Drag, Element, Key, Point, Text, Window
from app.core.screen import Frame

MAX_VERSIONS = 1024


class TargetRejected(HTTPException):
    def __init__(self, reason, target=None, change=None):
        super().__init__(409, reason)
        self.regions = {}
        if target:
            self.regions["target"] = target
        if change:
            self.regions["change"] = change


def window_identity(focus):
    # Win32 identifies the foreground root separately from its focused child.
    if hasattr(focus, "hwnd"):
        return focus.hwnd, focus.pid, focus.rect
    return focus


def keyboard_identity(adapter, focus):
    if not focus:
        return None
    if not hasattr(adapter, "keyboard_focus"):
        return focus
    try:
        return adapter.keyboard_focus(focus)
    except (ValueError, RuntimeError, OSError):
        return None


@dataclass(slots=True)
class Observation:
    frame: Frame
    version: int
    window_id: str
    focus_id: str
    keyboard: tuple | None
    sent: bool = False
    acked: bool = False
    until: float = float("inf")
    hits: tuple | None = None
    mapping_id: str | None = None


class FrameHistory:
    """Latest write per pixel is sufficient for any retained observation.

    A pixel changed and later restored is still unsafe. There is no need to
    retain screenshots or per-frame masks. At 1080p the index uses 7.91 MiB.
    """

    def __init__(self, ttl, capacity=MAX_VERSIONS):
        self.lock = RLock()
        self.ttl = ttl
        self.capacity = capacity
        self.entries = OrderedDict()
        self.epoch = None
        self.latest = None
        self.ack = None
        self.stamps = None

    def clear(self):
        with self.lock:
            self.entries.clear()
            self.epoch = self.ack = self.latest = self.stamps = None

    def publish(
        self, frame, version, now, *, keyboard, patches, damage, reset, hits=None
    ):
        with self.lock:
            old = self.latest
            if reset or old is None:
                self.clear()
                self.epoch = secrets.token_urlsafe(12)
                self.stamps = np.zeros((frame.height, frame.width), dtype=np.uint32)
                old = None
            else:
                if version != old.version + 1 or self.stamps.shape != (
                    frame.height,
                    frame.width,
                ):
                    self.clear()
                    raise RuntimeError("non_contiguous_capture")
                old.until = now + self.ttl
                if damage is None:
                    # Non-DXGI sources supply already-differenced rectangles.
                    for x, y, image in patches:
                        self.stamps[y : y + image.height, x : x + image.width] = version
                else:
                    for x, y, mask in damage:
                        h, w = mask.shape
                        np.copyto(
                            self.stamps[y : y + h, x : x + w],
                            np.uint32(version),
                            where=mask,
                        )
            while self.entries and (
                len(self.entries) >= self.capacity
                or next(iter(self.entries.values())).until <= now
            ):
                self.entries.popitem(last=False)
            if self.ack not in self.entries:
                self.ack = None
            same_window = old and window_identity(old.frame.focus) == window_identity(
                frame.focus
            )
            same_focus = (
                same_window
                and old.frame.focus == frame.focus
                and keyboard == old.keyboard
            )
            # Keep only mapping / identity metadata; the separately expiring
            # UIA snapshot remains with the active stream, not historical frames.
            metadata = copy(frame)
            metadata.tree = {"nodes": []}
            item = Observation(
                metadata,
                version,
                old.window_id if same_window else secrets.token_urlsafe(12),
                old.focus_id if same_focus else secrets.token_urlsafe(12),
                keyboard,
                hits=hits,
            )
            self.entries[frame.id] = self.latest = item
            return item

    def mark_sent(self, frame_id):
        with self.lock:
            if item := self.entries.get(frame_id):
                item.sent = True

    def acknowledge(self, frame_id, now):
        with self.lock:
            item = self.entries.get(frame_id)
            if not item or not item.sent or item.until <= now:
                return False
            item.acked = True
            previous = self.entries.get(self.ack)
            if not previous or item.version > previous.version:
                self.ack = frame_id
            return True

    def lookup(self, frame_id, now):
        with self.lock:
            item = self.entries.get(frame_id)
            if not item or item.until <= now or self.stamps is None:
                raise TargetRejected("history_missing")
            if not item.acked:
                raise TargetRejected("stale_frame")
            return item

    def check_pixels(self, observation, step):
        """Call under lock, after validating the request and the live layout."""
        frame = observation.frame
        start = frame.point(step.x, step.y)
        targets = [(start, "drag_start" if isinstance(step, Drag) else step.type)]
        if isinstance(step, Drag):
            targets.append((frame.point(step.to_x, step.to_y), "drag_end"))
        for (x, y), kind in targets:
            bounds = point_region(frame, x, y, kind)
            left, top = bounds["x"] - frame.screen["x"], bounds["y"] - frame.screen["y"]
            area = self.stamps[
                top : top + bounds["height"], left : left + bounds["width"]
            ]
            yy, xx = np.nonzero(area > observation.version)
            if xx.size:
                change = {
                    "x": bounds["x"] + int(xx.min()),
                    "y": bounds["y"] + int(yy.min()),
                    "width": int(xx.max() - xx.min()) + 1,
                    "height": int(yy.max() - yy.min()) + 1,
                }
                raise TargetRejected("target_changed", bounds, change)
        if isinstance(step, Drag):
            self._corridor(observation, step)

    def _corridor(self, observation, step):
        # Sample every physical pixel along the dominant axis, with a narrow
        # perpendicular band. A diagonal drag does not reserve its whole box.
        frame = observation.frame
        dx, dy = step.to_x - step.x, step.to_y - step.y
        n = max(abs(dx), abs(dy))
        if not n:
            return
        radius = max(
            radius_at(frame, *frame.point(x, y))
            for x, y in ((step.x, step.y), (step.to_x, step.to_y))
        )
        band = ceil(radius * hypot(dx, dy) / n)
        t = np.arange(n + 1, dtype=np.float64)[:, None] / n
        x = np.rint(step.x + t * dx).astype(np.int32)
        y = np.rint(step.y + t * dy).astype(np.int32)
        offsets = np.arange(-band, band + 1, dtype=np.int32)
        if abs(dx) >= abs(dy):
            y = y + offsets
        else:
            x = x + offsets
        x, y = np.broadcast_arrays(
            x.clip(0, frame.width - 1), y.clip(0, frame.height - 1)
        )
        changed = self.stamps[y, x] > observation.version
        if changed.any():
            i, j = np.unravel_index(changed.argmax(), changed.shape)
            px, py = int(x[i, j]) + frame.screen["x"], int(y[i, j]) + frame.screen["y"]
            raise TargetRejected(
                "target_changed",
                point_region(frame, px, py, "drag_path"),
                {"x": px, "y": py, "width": 1, "height": 1},
            )


def radius_at(frame, x, y):
    for mx, my, w, h, dx, dy, _ in frame._layout:
        if mx <= x < mx + w and my <= y < my + h:
            return max(1, round(6 * max(dx, dy) / 96))
    return 6


def point_region(frame, x, y, kind):
    screen = frame.screen
    r = radius_at(frame, x, y)
    left, top = max(screen["x"], x - r), max(screen["y"], y - r)
    return {
        "kind": kind,
        "x": left,
        "y": top,
        "width": min(screen["x"] + frame.width, x + r + 1) - left,
        "height": min(screen["y"] + frame.height, y + r + 1) - top,
    }


def target_region(frame, step, target):
    if isinstance(step, Point):
        return point_region(
            frame, *target, "drag_start" if isinstance(step, Drag) else step.type
        )
    if isinstance(step, Element) and target:
        return {"kind": "element", **target["bounds"]}
    if isinstance(step, Window) and target and target.get("rect"):
        return {"kind": "window", **target["rect"]}
    return None


def verify_identity(adapter, item, step, target):
    """Re-read desktop identities without blocking the capture history lock."""
    if isinstance(step, Window):
        # Bridge.resolve and WindowsAdapter.switch_window validate a one-list
        # capability and re-open its HWND/PID. The source focus is irrelevant.
        return
    frame = item.frame
    region = target_region(frame, step, target)
    if isinstance(step, (Point, Element)) and hasattr(adapter, "verify_hit"):

        def verify(x, y, area):
            error = (
                "element_occluded" if isinstance(step, Element) else "target_occluded"
            )
            if not item.hits:
                raise TargetRejected(error, area)
            try:
                for snapshot in item.hits:
                    if adapter.verify_hit(snapshot, x, y) is not True:
                        raise TargetRejected(error, area)
            except (ValueError, OSError) as exc:
                raise TargetRejected(
                    "window_changed" if str(exc) == "window_changed" else error, area
                ) from None

        if isinstance(step, Point):
            verify(*target, region)
            if isinstance(step, Drag):
                x, y = frame.point(step.to_x, step.to_y)
                verify(x, y, point_region(frame, x, y, "drag_end"))
            return
        verify(
            region["x"] + region["width"] // 2,
            region["y"] + region["height"] // 2,
            region,
        )
    current = adapter.focus()
    if not current or not frame.focus:
        raise TargetRejected("focus_changed", region)
    if isinstance(step, (Key, Text)):
        if (
            current != frame.focus
            or item.keyboard is None
            or keyboard_identity(adapter, current) != item.keyboard
            or adapter.focus() != current
        ):
            raise TargetRejected("focus_changed")
        return
    if window_identity(current) != window_identity(frame.focus):
        raise TargetRejected("window_changed", region)
    if (
        isinstance(step, Point)
        and hasattr(adapter, "target_visible")
        and hasattr(current, "rect")
    ):
        left, top, right, bottom = current.rect
        points = [(*target, region["kind"])]
        if isinstance(step, Drag):
            points.append((*frame.point(step.to_x, step.to_y), "drag_end"))
        for x, y, kind in points:
            if (
                left <= x < right
                and top <= y < bottom
                and not adapter.target_visible(current, x, y)
            ):
                raise TargetRejected("target_occluded", point_region(frame, x, y, kind))
