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
    ambiguous: tuple[tuple[int, int, int, int], ...] = ()

    def mask(self, x, y):
        mask = 0
        for index, window in enumerate(self.windows):
            if _contains(window.rect, x, y):
                mask |= 1 << index
        return mask

    def at(self, x, y):
        mask = self.mask(x, y)
        for key, hit in self.hits:
            if mask == key:
                return hit
        nearby = [
            hwnd
            for key, px, py, hwnd in self.ambiguous
            if key == mask and max(abs(x - px), abs(y - py)) <= 96
        ]
        if len(nearby) >= 2 and nearby[0] and len(set(nearby)) == 1:
            return nearby[0]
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


def _supplement(user, dwm, windows, samples):
    # Desktop enumeration can omit shell-hosted windows (including visible
    # XAML flyouts). Discover those HWNDs by physical hit, then reconstruct
    # the complete parent chain. A missed or ambiguous hit remains denied.
    if not hasattr(user, "GetSystemMetrics"):
        return windows
    result = list(windows)
    known = {w.hwnd for w in windows}
    left, top, width, height = (user.GetSystemMetrics(i) for i in (76, 77, 78, 79))
    step = max(96, (width + 63) // 64, (height + 47) // 48)
    xs = [*range(left + 8, left + width, step), left + width - 9]
    ys = [*range(top + 8, top + height, step), top + height - 9]

    def add(hwnd):
        if not hwnd or hwnd in known:
            return
        root = user.GetAncestor(hwnd, _GA_ROOT)
        if not root or user.IsIconic(root):
            return
        cloaked = wt.DWORD()
        if (
            not dwm(root, _DWMWA_CLOAKED, ct.byref(cloaked), ct.sizeof(cloaked))
            and cloaked.value
        ):
            return
        chain = []
        while hwnd and hwnd not in known:
            if len(chain) > _MAX_DEPTH or len(result) + len(chain) >= _MAX_WINDOWS:
                raise OSError("unstable_window_stack")
            if not user.IsWindowVisible(hwnd):
                return
            parent = 0 if hwnd == root else user.GetAncestor(hwnd, _GA_PARENT)
            window = _identity(user, hwnd, parent)
            if not window:
                return
            chain.append(window)
            hwnd = parent
        result.extend(reversed(chain))
        known.update(w.hwnd for w in chain)

    for y in ys:
        for x in xs:
            hwnd = user.WindowFromPhysicalPoint(wt.POINT(x, y))
            samples.append((x, y, hwnd))
            add(hwnd)
    for _, x, y in _regions(result).values():
        add(user.WindowFromPhysicalPoint(wt.POINT(x, y)))
    return tuple(result)


def observe(user, dwm, previous=None):
    samples = []
    windows = _supplement(user, dwm, _walk(user, dwm), samples)
    if not windows:
        raise OSError("no_visible_window")
    by_handle = {window.hwnd: index for index, window in enumerate(windows)}
    hits = {}
    for mask, (_, x, y) in _regions(windows).items():
        hit = user.WindowFromPhysicalPoint(wt.POINT(x, y))
        if hit in by_handle and mask & (1 << by_handle[hit]):
            hits[mask] = hit
            samples.append((x, y, hit))
    # Transparent or shaped windows can have distinct actual hits even
    # where the same bounding rectangles overlap. Fail closed on ambiguity.
    layout = HitSnapshot(windows, ())
    probes = [(layout.mask(x, y), x, y, hwnd or 0) for x, y, hwnd in samples]
    mixed = {key for key, _, _, hwnd in probes if key in hits and hits[key] != hwnd}
    # A distant transparent edge must not disable the entire interior of a
    # flyout. Mixed masks require two or more agreeing local physical hits.
    for key in mixed:
        del hits[key]
    ambiguous = tuple(probe for probe in probes if probe[0] in mixed)
    if not hits and not ambiguous:
        raise OSError("no_valid_hit")
    current = HitSnapshot(windows, tuple(hits.items()), ambiguous)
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
