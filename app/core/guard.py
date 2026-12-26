"""Read-only preflight for short batches. Never keep signatures in responses or logs."""

from mss.exception import ScreenShotError
from PIL import Image, ImageChops, ImageFilter

from app.adapters.windows import WindowFocus

_GRID = (96, 64)
_CELLS = _GRID[0] * _GRID[1]
_DIFFERENT = [0] * 16 + [255] * 240


def signature(image: Image.Image) -> bytes:
    """Sample the uncompressed region before any transport downscaling."""
    with image.resize(_GRID, Image.Resampling.BOX) as small:
        return small.convert("RGB").tobytes()


def changed(before: bytes, after: bytes) -> bool:
    """Reject widespread changes and smaller, dense overlays such as dialogs."""
    if not before or not after or len(before) != 3 * _CELLS or len(after) != 3 * _CELLS:
        return True
    if before == after:
        return False
    baseline = Image.frombytes("RGB", _GRID, before)
    current = Image.frombytes("RGB", _GRID, after)
    r, g, b = ImageChops.difference(baseline, current).split()
    mask = ImageChops.lighter(ImageChops.lighter(r, g), b).point(_DIFFERENT)
    # Delta >= 16 in any channel. Allow small digit edits and caret blinks.
    if mask.histogram()[255] >= 0.04 * _CELLS:
        return True
    # Ignore the replicated border of the 11x11 moving average.
    density = mask.filter(ImageFilter.BoxBlur(5)).crop(
        (5, 5, _GRID[0] - 5, _GRID[1] - 5)
    )
    return density.getextrema()[1] >= 170


def check(adapter, region: dict, focus, baseline: bytes) -> str | None:
    """Check the frame's original target on both sides of the blocking capture."""
    if not focus or adapter.focus() != focus:
        return "focus_changed"
    if isinstance(focus, WindowFocus):
        left, top, right, bottom = focus.rect
        if (
            region["x"] >= right
            or region["y"] >= bottom
            or region["x"] + region["width"] <= left
            or region["y"] + region["height"] <= top
        ):
            return "screen_changed"
    try:
        with adapter.capture(region) as image:
            if image.size != (region["width"], region["height"]):
                return "screen_changed"
            if changed(baseline, signature(image)):
                return "screen_changed"
    except (OSError, ValueError, RuntimeError, ScreenShotError):
        return "screen_changed"
    if adapter.focus() != focus:
        return "focus_changed"
    return None
