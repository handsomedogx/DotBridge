"""Bounded byte pacing and independently decodable screen updates.

The encoder's reference is the source RGB image represented by the last
confirmed message. The lossy tile set describes where the receiver still
differs from that RGB image. Neither is used by the input safety index.
"""

import io
import re
import time
from dataclasses import dataclass
from fractions import Fraction

import av
from PIL import Image, ImageChops

from app.core.screen import _encode

PROFILES = {
    "ai": {"fps": 8, "mbps": 2},
    "balanced": {"fps": 15, "mbps": 4},
    "smooth": {"fps": 30, "mbps": 8},
}
TILE = 128
MAX_UPDATE = 512 * 1024
MAX_AGE = 0.40
RESYNC_INTERVAL = 2.0
ACK_TIMEOUT = 3.0
REPAIR_AFTER = 0.9
RESERVE = 1800


class Budget:
    """Bytes, including application framing. Heartbeats may borrow future credit."""

    def __init__(self, profile, now=None):
        self.profile = profile
        spec = PROFILES[profile]
        self.rate = spec["mbps"] * 125000
        self.fps = spec["fps"]
        self.cap = min(MAX_UPDATE, int(self.rate * 0.65))
        self.balance = float(self.cap)
        self.last = time.monotonic() if now is None else now
        self.total = 0

    def available(self, now):
        self.balance = min(self.cap, self.balance + self.rate * max(0, now - self.last))
        self.last = max(self.last, now)
        return int(self.balance)

    def debit(self, n, now, *, control=False):
        if self.available(now) < n and not control:
            return False
        self.balance -= n
        self.total += n
        return True


@dataclass(slots=True)
class Reference:
    frame_id: str
    raw: Image.Image
    lossy: frozenset
    scale: float
    captured: float


@dataclass(slots=True)
class Encoded:
    encoding: str
    regions: list
    parts: list
    lossy: frozenset
    scale: float = 1.0
    quality: int = 100
    codec: str = ""
    tier: int = 0


def tiles(boxes):
    result = set()
    for x, y, right, bottom in boxes:
        for j in range(y // TILE, (bottom - 1) // TILE + 1):
            for i in range(x // TILE, (right - 1) // TILE + 1):
                result.add((i, j))
    return result


def tile_bounds(tile, size):
    i, j = tile
    return (
        i * TILE,
        j * TILE,
        min(size[0], (i + 1) * TILE),
        min(size[1], (j + 1) * TILE),
    )


def area(box):
    return (box[2] - box[0]) * (box[3] - box[1])


def differences(raw, base, hints):
    # Hints cover ALL captures since the previous snapshot, not just the
    # last DXGI poll. A large/fragmented union is compared in bounded tiles.
    whole = (0, 0, *raw.size)
    if base is None:
        return [whole]
    if hints and len(hints) <= 24 and sum(map(area, hints)) < area(whole) * 0.15:
        return [
            b
            for b in hints
            if ImageChops.difference(raw.crop(b), base.raw.crop(b)).getbbox()
        ]
    diff = ImageChops.difference(raw, base.raw)
    box = diff.getbbox()
    if box is None:
        return []
    if area(box) < area(whole) * 0.06:
        return [box]
    # Coalesce adjacent dirty tiles horizontally, retaining actual bounds for
    # isolated islands (e.g. a clock and a small caret across the desktop).
    changed = []
    for y in range(box[1], box[3], TILE):
        row = []
        for x in range(box[0], box[2], TILE):
            local = diff.crop(
                (x, y, min(x + TILE, box[2]), min(y + TILE, box[3]))
            ).getbbox()
            if not local:
                continue
            a, b, c, d = local
            rect = (x + a, y + b, x + c, y + d)
            if row and rect[0] - row[-1][2] <= 4:
                l, t, _, bot = row[-1]
                merged = (l, min(t, rect[1]), rect[2], max(bot, rect[3]))
                if area(merged) <= (area(rect) + area(row[-1])) * 1.25:
                    row[-1] = merged
                    continue
            row.append(rect)
        changed.extend(row)
    if len(changed) > 48 or sum(map(area, changed)) > area(whole) * 0.65:
        return [whole]
    return changed


class Nvenc:
    """One independently decodable Annex B IDR per packet, no B-frame delay."""

    def __init__(self):
        self.context = None
        self.key = None
        self.index = 0
        self.disabled = False

    def encode(self, image, qp):
        if self.disabled:
            return None
        try:
            if self.key != (image.size, qp):
                self.context = None
                c = av.CodecContext.create("h264_nvenc", "w")
                c.width, c.height = image.size
                c.time_base = Fraction(1, 30)
                c.framerate = Fraction(30, 1)
                c.pix_fmt = "yuv420p"
                c.gop_size = 1
                c.max_b_frames = 0
                c.options = {
                    "preset": "p1",
                    "tune": "ull",
                    "rc": "constqp",
                    "qp": str(qp),
                    "profile": "baseline",
                    "zerolatency": "1",
                    "forced-idr": "1",
                    "delay": "0",
                }
                c.open()
                self.context = c
                self.key = (image.size, qp)
            frame = av.VideoFrame.from_image(image)
            self.index += 1
            frame.pts = self.index
            data = b"".join(bytes(p) for p in self.context.encode(frame))
            sps = re.search(rb"\x00\x00\x01\x67(.{3})", data, re.DOTALL)
            if not sps or not re.search(rb"\x00\x00\x01[\x25\x45\x65]", data):
                raise ValueError("no independent IDR")
            return data, "avc1." + sps[1].hex().upper()
        except (av.error.FFmpegError, ValueError, RuntimeError, OSError):
            self.disabled = True
            self.context = None
            return None


def webp(image, quality):
    buf = io.BytesIO()
    image.save(buf, "WEBP", method=1, quality=quality)
    return buf.getvalue()


def scaled(raw, scale):
    if scale >= 1:
        return raw
    size = tuple(max(2, round(n * scale / 2) * 2) for n in raw.size)
    return raw.resize(size, Image.Resampling.BILINEAR)


def region(box, data, image):
    x, y, r, b = box
    info = [x, y, r - x, b - y, len(data)]
    if image.size != (r - x, b - y):
        info.extend(image.size)
    return info


class Encoder:
    def __init__(self):
        self.video = Nvenc()

    def repair(self, raw, base, limit):
        # Repair only whole native tiles. Never advance the clean frontier
        # without an ACK for the exact bytes containing that tile.
        todo = set(base.lossy)
        regions = []
        parts = []
        for tile in sorted(todo, key=lambda t: (t[1], t[0])):
            box = tile_bounds(tile, raw.size)
            image = raw.crop(box)
            data = _encode(image, "raw")
            if len(data) + 64 > limit or len(regions) >= 32:
                break
            todo.remove(tile)
            limit -= len(data) + 64
            parts.append(data)
            regions.append(region(box, data, image))
        if not parts:
            return None
        return Encoded(
            "png", regions, parts, frozenset(todo), base.scale if todo else 1.0
        )

    def encode(self, raw, base, hints, codecs, limit, level, continuous, repair=False):
        if repair:
            return self.repair(raw, base, limit)
        boxes = differences(raw, base, hints)
        full = (0, 0, *raw.size)
        pixels = sum(map(area, boxes))
        old = base.lossy if base else frozenset()
        if not boxes:
            return Encoded("png", [], [], old, base.scale if base else 1.0)
        if (
            pixels <= 48000
            or not ({"webp", "h264"} & codecs)
            or (
                not base
                and not continuous
                and len(boxes) == 1
                and raw.resize((64, 36)).getcolors(200) is not None
            )
        ):
            images = [raw.crop(b) for b in boxes]
            parts = [_encode(i, "raw") for i in images]
            if sum(map(len, parts)) + 64 * len(parts) <= limit:
                return Encoded(
                    "png",
                    [
                        region(b, d, i)
                        for b, d, i in zip(boxes, parts, images, strict=True)
                    ],
                    parts,
                    frozenset() if boxes == [full] else old,
                    1.0 if boxes == [full] else base.scale,
                )
            if pixels <= 48000:
                # Reserve enough tokens for native text, never make a clock
                # lossy simply because a large update just spent the budget.
                return None
        use_video = (
            continuous
            and pixels >= area(full) * 0.4
            and "h264" in codecs
            and not self.video.disabled
        )
        if use_video:
            boxes = [full]
        # First reduce cadence in the scheduler, then quality, then size.
        tiers = [
            (1.0, 78, 32),
            (1.0, 52, 38),
            (0.75, 46, 38),
            (0.5, 40, 40),
            (0.375, 35, 42),
            (0.25, 30, 44),
            (0.125, 25, 46),
        ]
        for tier in range(min(level, len(tiers) - 1), len(tiers)):
            scale, quality, qp = tiers[tier]
            if use_video:
                image = scaled(raw, scale)
                pair = self.video.encode(image, qp)
                if pair:
                    data, codec = pair
                    if len(data) <= limit:
                        return Encoded(
                            "h264",
                            [region(full, data, image)],
                            [data],
                            frozenset(tiles([full])),
                            scale,
                            quality,
                            codec,
                            tier,
                        )
                    continue
                use_video = False
            kind = "webp" if "webp" in codecs else "png"
            regions = []
            parts = []
            remaining = limit
            for box in boxes:
                image = scaled(raw.crop(box), scale)
                data = webp(image, quality) if kind == "webp" else _encode(image, "raw")
                remaining -= len(data) + 64
                if remaining < 0:
                    break
                parts.append(data)
                regions.append(region(box, data, image))
            if len(parts) == len(boxes):
                dirty = old | tiles(boxes)
                return Encoded(
                    kind,
                    regions,
                    parts,
                    frozenset(dirty),
                    scale if boxes == [full] else base.scale,
                    quality,
                    tier=tier,
                )
        return None
