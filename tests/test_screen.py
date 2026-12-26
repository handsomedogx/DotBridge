from io import BytesIO

import pytest
from PIL import Image

from app.core.screen import capture_frame


class Desktop:
    def __init__(self):
        self.calls = []

    def capture(self, region):
        self.calls.append(region.copy())
        return Image.new("RGB", (region["width"], region["height"]), (19, 137, 245))


@pytest.fixture
def device():
    return {
        "screen": {"x": -1200, "y": -20, "width": 3200, "height": 1000},
        "monitors": [
            {
                "x": -1200,
                "y": -20,
                "width": 1200,
                "height": 700,
                "dpi_x": 120,
                "dpi_y": 120,
                "primary": False,
            },
            {
                "x": 0,
                "y": 0,
                "width": 2000,
                "height": 980,
                "dpi_x": 96,
                "dpi_y": 96,
                "primary": True,
            },
        ],
    }


def decode(frame, mime):
    payload = frame.payload()
    assert "image" not in payload
    assert payload["image_url"] == f"/api/frames/{frame.id}"
    assert payload["mime_type"] == f"image/{mime}"
    assert isinstance(frame.data, bytes) and len(frame.data) == payload["image_bytes"]
    image = Image.open(BytesIO(frame.data))
    assert image.format == mime.upper()
    assert image.size == (payload["width"], payload["height"])
    return image


def test_full_desktop_pixel_centres_and_monitor_gaps(device):
    desktop = Desktop()
    frame = capture_frame(desktop, device, "auto", None)
    payload = frame.payload()
    assert desktop.calls == [device["screen"]]
    assert payload["screen"] == payload["region"] == device["screen"]
    assert payload["frame_id"] == frame.id
    assert decode(frame, "jpeg").size == (1600, 500)
    assert frame.point(0, 0) == (-1199, -19)
    assert frame.point(599, 349) == (-1, 679)
    assert frame.point(600, 10) == (1, 1)
    assert frame.point(1599, 499) == (1999, 979)
    for xy in [
        (599, 350),
        (600, 9),
        (-1, 0),
        (0, -1),
        (1600, 0),
        (0, 500),
        (False, 1),
        (1, 0.0),
    ]:
        with pytest.raises(ValueError, match="invalid_point"):
            frame.point(*xy)


def test_raw_crop_keeps_resolution_colour_and_offset(device):
    desktop = Desktop()
    region = {"x": -1000, "y": 24, "width": 2619, "height": 40}
    frame = capture_frame(desktop, device, "raw", region)
    payload = frame.payload()
    assert desktop.calls == [region] == [payload["region"]]
    image = decode(frame, "png")
    assert image.size == (2619, 40)
    assert image.getpixel((0, 0)) == (19, 137, 245)
    region["x"] = payload["region"]["x"] = 0
    assert frame.point(0, 0) == (-1000, 24)
    assert frame.point(2618, 39) == (1618, 63)


def test_scaled_crop_uses_rounded_dimensions_of_each_axis(device):
    region = {"x": -1000, "y": 24, "width": 2619, "height": 40}
    frame = capture_frame(Desktop(), device, "auto", region)
    assert decode(frame, "jpeg").size == (1600, 24)
    assert frame.point(1200, 23) == (965, 63)


def test_small_frame_layout_snapshot_and_unique_id(device):
    region = {"x": 5, "y": 6, "width": 12, "height": 26}
    frame = capture_frame(Desktop(), device, "auto", region)
    assert decode(frame, "jpeg").size == (12, 26)
    assert capture_frame(Desktop(), device, "auto", region).id != frame.id
    device["monitors"].reverse()
    assert frame.matches(device)
    device["monitors"][0]["dpi_x"] += 24
    assert not frame.matches(device)
    device["monitors"][0]["dpi_x"] -= 24
    device["screen"]["x"] -= 1
    assert not frame.matches(device)


@pytest.mark.parametrize(
    "region",
    [
        {},
        {"x": 0, "y": 0, "width": 1, "height": 1, "extra": 0},
        {"x": -1201, "y": 0, "width": 1, "height": 1},
        {"x": -1200, "y": -21, "width": 1, "height": 1},
        {"x": 1999, "y": 0, "width": 2, "height": 1},
        {"x": 0, "y": 979, "width": 1, "height": 2},
        {"x": -1, "y": 680, "width": 1, "height": 1},
        {"x": 0, "y": 0, "width": 0, "height": 1},
        {"x": 0, "y": 0, "width": 1, "height": -1},
        {"x": 0, "y": 0, "width": True, "height": 1},
        {"x": 0.0, "y": 0, "width": 1, "height": 1},
    ],
)
def test_invalid_region_rejected_before_capture(device, region):
    desktop = Desktop()
    with pytest.raises(ValueError, match="invalid_region"):
        capture_frame(desktop, device, "raw", region)
    assert not desktop.calls
