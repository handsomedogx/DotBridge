"""An immutable, title-free hit map in physical virtual-desktop coordinates."""

import ctypes as ct
from ctypes import wintypes as wt
from dataclasses import dataclass
from itertools import pairwise

_GA_PARENT, _GA_ROOT = 1, 2
_GW_HWNDNEXT, _GW_OWNER = 2, 4
_GCW_ATOM = -32
_DWMWA_CLOAKED = 14
_MAX_WINDOWS = 4096
_MAX_DEPTH = 48
_MAX_REGIONS = 4096

Rect = tuple[int, int, int, int]


@dataclass(frozen=True, slots=True)
class _Window:
    hwnd: int
    pid: int
    thread: int
    atom: int
    rect: Rect
    parent: int
    owner: int


def _contains(rect, x, y):
    l, t, r, b = rect
    return l <= x < r and t <= y < b


@dataclass(frozen=True, slots=True)
class HitSnapshot:
    # Each bit denotes a visible HWND covering a representative physical point.
    # Hits are sampled by Windows, including tool windows and non-activating popups.
    windows: tuple[_Window, ...]
    hits: tuple[tuple[int, int], ...]

    def at(self, x, y):
        mask = 0
        for index, window in enumerate(self.windows):
            if _contains(window.rect, x, y):
                mask |= 1 << index
        for key, hit in self.hits:
            if mask == key:
                return hit
        return None


def _identity(user, hwnd, parent):
    rc, pid = wt.RECT(), wt.DWORD()
    thread = user.GetWindowThreadProcessId(hwnd, ct.byref(pid))
    atom = user.GetClassLongW(hwnd, _GCW_ATOM)
    if (
        not thread
        or not pid.value
        or not atom
        or not user.GetWindowRect(hwnd, ct.byref(rc))
    ):
        return None
    if rc.left >= rc.right or rc.top >= rc.bottom:
        return None
    return _Window(
        hwnd,
        pid.value,
        thread,
        atom,
        (rc.left, rc.top, rc.right, rc.bottom),
        parent,
        0 if parent else user.GetWindow(hwnd, _GW_OWNER) or 0,
    )


def _walk(user, dwm):
    # Enumerate the actual z stack. The switch-window list deliberately excludes
    # many of the very surfaces that receive input (shell popups, child hosts).
    visited = set()

    def descend(parent, depth):
        hwnd = user.GetTopWindow(parent)
        while hwnd:
            if hwnd in visited or len(visited) >= _MAX_WINDOWS or depth > _MAX_DEPTH:
                raise OSError("unstable_window_stack")
            visited.add(hwnd)
            following = user.GetWindow(hwnd, _GW_HWNDNEXT)
            if user.IsWindowVisible(hwnd):
                if not parent:
                    cloaked = wt.DWORD()
                    if user.IsIconic(hwnd) or (
                        not dwm(
                            hwnd, _DWMWA_CLOAKED, ct.byref(cloaked), ct.sizeof(cloaked)
                        )
                        and cloaked.value
                    ):
                        hwnd = following
                        continue
                if window := _identity(user, hwnd, parent):
                    yield window
                    yield from descend(hwnd, depth + 1)
            hwnd = following

    return tuple(descend(0, 0))


def _regions(windows):
    # A sweep avoids probing every pixel. All elementary cells with the same
    # covering windows share a representative from their largest interior.
    ys = {}
    for index, window in enumerate(windows):
        _, top, _, bottom = window.rect
        ys.setdefault(top, []).append(index)
        ys.setdefault(bottom, []).append(index)
    points = {}
    edges = {}
    for top, bottom in pairwise(sorted(ys)):
        for index in ys[top]:
            left, _, right, _ = windows[index].rect
            for x in (left, right):
                next_mask = edges.get(x, 0) ^ (1 << index)
                if next_mask:
                    edges[x] = next_mask
                else:
                    del edges[x]
        mask = 0
        for left, right in pairwise(sorted(edges)):
            mask ^= edges[left]
            if not mask:
                continue
            area = (right - left) * (bottom - top)
            if mask not in points or area > points[mask][0]:
                points[mask] = (area, (left + right) // 2, (top + bottom) // 2)
            if len(points) > _MAX_REGIONS:
                raise OSError("window_stack_too_complex")
    return points


def observe(user, dwm, previous=None):
    windows = _walk(user, dwm)
    if not windows:
        raise OSError("no_visible_window")
    by_handle = {window.hwnd: index for index, window in enumerate(windows)}
    hits = []
    for mask, (_, x, y) in _regions(windows).items():
        hit = user.WindowFromPhysicalPoint(wt.POINT(x, y))
        if hit in by_handle and mask & (1 << by_handle[hit]):
            hits.append((mask, hit))
    if not hits:
        raise OSError("no_valid_hit")
    current = HitSnapshot(windows, tuple(hits))
    return previous if current == previous else current


def verify(user, snapshot, x, y):
    """Check the observed leaf and each ancestor before dispatching a point."""
    if snapshot is None:
        raise ValueError("window_changed")
    point = wt.POINT(x, y)
    expected = snapshot.at(x, y)
    if not expected or user.WindowFromPhysicalPoint(point) != expected:
        raise ValueError("target_occluded")
    indexed = {w.hwnd: w for w in snapshot.windows}
    root = user.GetAncestor(expected, _GA_ROOT)
    if not root or user.IsIconic(root):
        raise ValueError("window_changed")
    hwnd = expected
    for _ in range(_MAX_DEPTH + 1):
        saved = indexed.get(hwnd)
        if not saved or not _contains(saved.rect, x, y):
            raise ValueError("window_changed")
        if not user.IsWindowEnabled(hwnd) or not user.IsWindowVisible(hwnd):
            raise ValueError("target_occluded")
        parent = 0 if hwnd == root else user.GetAncestor(hwnd, _GA_PARENT)
        if _identity(user, hwnd, parent) != saved:
            raise ValueError("window_changed")
        if hwnd == root:
            break
        hwnd = parent
    else:
        raise ValueError("window_changed")
    if user.WindowFromPhysicalPoint(point) != expected:
        raise ValueError("target_occluded")
    return True
