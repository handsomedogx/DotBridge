"""On-demand captures and mapping from encoded image pixels to the Windows desktop."""

import secrets
from dataclasses import dataclass, field
from io import BytesIO

from PIL import Image

from app.core.content import extract_content
from app.core.guard import signature

_RECT = ("x", "y", "width", "height")
_MONITOR = (*_RECT, "dpi_x", "dpi_y", "primary")


def _layout(device: dict) -> tuple:
    # Enumeration order can change without moving a monitor.
    return tuple(sorted(tuple(m[k] for k in _MONITOR) for m in device["monitors"]))


def _on_desktop(layout: tuple, x: int, y: int, width: int = 1, height: int = 1) -> bool:
    return any(
        x < mx + mw and x + width > mx and y < my + mh and y + height > my
        for mx, my, mw, mh, *_ in layout
    )


def _check_region(screen: dict, region: dict, layout: tuple) -> None:
    if not isinstance(region, dict) or region.keys() != set(_RECT):
        raise ValueError("invalid_region")
    if any(type(v) is not int for v in region.values()):
        raise ValueError("invalid_region")
    x, y, w, h = (region[k] for k in _RECT)
    if (
        w <= 0
        or h <= 0
        or x < screen["x"]
        or y < screen["y"]
        or x + w > screen["x"] + screen["width"]
        or y + h > screen["y"] + screen["height"]
        or not _on_desktop(layout, x, y, w, h)
    ):
        raise ValueError("invalid_region")


def _encode(image: Image.Image, mode: str) -> bytes:
    with BytesIO() as buf:
        if mode == "raw":
            image.save(buf, "PNG", compress_level=2)
        else:
            if image.mode != "RGB":
                image = image.convert("RGB")
            # Preserve text edges on typical desktops, compress busy scenes more.
            image.save(buf, "JPEG", quality=88, subsampling=0)
            if buf.tell() > 512 * 1024:
                buf.seek(0)
                buf.truncate()
                image.save(buf, "JPEG", quality=74, subsampling=2)
        return buf.getvalue()


@dataclass(slots=True)
class Frame:
    screen: dict
    region: dict
    width: int
    height: int
    _layout: tuple = field(repr=False)
    data: bytes = field(repr=False)
    mode: str
    focus: tuple | None = field(repr=False)
    signature: bytes = field(repr=False)
    tree: dict = field(repr=False)
    id: str = field(default_factory=lambda: secrets.token_urlsafe(24), init=False)

    @property
    def mime_type(self) -> str:
        return "image/png" if self.mode == "raw" else "image/jpeg"

    def payload(self) -> dict:
        """Only metadata goes into JSON. The reader must authenticate again."""
        return {
            "frame_id": self.id,
            "screen": self.screen.copy(),
            "region": self.region.copy(),
            "width": self.width,
            "height": self.height,
            "mode": self.mode,
            "image_bytes": len(self.data),
            "mime_type": self.mime_type,
            "image_url": f"/api/frames/{self.id}",
            "tree": self.tree,
        }

    def matches(self, device: dict) -> bool:
        return self.screen == device["screen"] and self._layout == _layout(device)

    def point(self, x: int, y: int) -> tuple[int, int]:
        if type(x) is not int or type(y) is not int:
            raise ValueError("invalid_point")
        if not (0 <= x < self.width and 0 <= y < self.height):
            raise ValueError("invalid_point")
        # Map the pixel centre before rounding down. Negative monitor origins are valid.
        r = self.region
        px = r["x"] + (2 * x + 1) * r["width"] // (2 * self.width)
        py = r["y"] + (2 * y + 1) * r["height"] // (2 * self.height)
        if not _on_desktop(self._layout, px, py):
            raise ValueError("invalid_point")
        return px, py


def capture_frame(
    adapter, device: dict, mode: str, region: dict | None, *, with_tree=True
) -> Frame:
    if mode not in ("auto", "raw"):
        raise ValueError("invalid_mode")
    screen = device["screen"].copy()
    layout = _layout(device)
    if region is None:
        region = screen
    _check_region(screen, region, layout)
    region = region.copy()
    focus = adapter.focus() if hasattr(adapter, "focus") else None
    with adapter.capture(region) as image:
        if focus and focus != adapter.focus():
            focus = None
        if image.size != (region["width"], region["height"]):
            raise RuntimeError("capture_size_changed")
        baseline = signature(image) if focus else b""
        if mode == "auto":
            image.thumbnail((1600, 1000), Image.Resampling.LANCZOS)
        encoded = _encode(image, mode)
        unavailable = {"status": "unavailable", "window": "", "nodes": []}
        tree = unavailable
        if with_tree and focus and hasattr(adapter, "accessibility"):
            try:
                tree = adapter.accessibility(focus, region)
            except (OSError, RuntimeError, ValueError):
                tree = unavailable
            if adapter.focus() != focus:
                tree, focus = unavailable, None
        tree["content"] = extract_content(tree)
        return Frame(
            screen,
            region,
            image.width,
            image.height,
            layout,
            encoded,
            mode,
            focus,
            baseline,
            tree,
        )
