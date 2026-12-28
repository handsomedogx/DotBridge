"""Opt-in local DXGI integration check. No input, files, server or network.

Run with python -m tools.verify_dxgi on an interactive desktop. The second
full read of each mapped texture is a correctness oracle only. Do not use
these timings to benchmark normal capture.
"""

import argparse
import json
from contextlib import contextmanager
from unittest.mock import patch

import numpy as np
from PIL import Image

from app.adapters._duplication import Output
from app.adapters.dxgi import DxgiCapture
from app.adapters.windows import WindowsAdapter


def verify(samples=100):
    device = WindowsAdapter().device()
    screen = device["screen"]
    size = (screen["width"], screen["height"])
    baseline = np.zeros(size[::-1], np.uint32)
    canvas = Image.new("RGB", size)
    read = Output.read
    counts = {"size": size, "mapped": 0, "full": 0, "partial": 0, "empty": 0}

    @contextmanager
    def checked(output, resource, boxes):
        with read(output, resource, boxes) as tiles:
            yield tiles
        # Still holding this exact DXGI frame. A second capture via GDI would
        # race the next desktop change and could not be used as an oracle.
        x, y = output.x - screen["x"], output.y - screen["y"]
        w, h = output.width, output.height
        with read(output, resource, [(0, 0, w, h)]) as whole:
            baseline[y : y + h, x : x + w] = whole
            counts["mapped"] += 1

    capture = DxgiCapture(device)
    try:
        with patch.object(Output, "read", checked):
            for index in range(samples):
                updates, _ = capture.poll(40)
                kind = "empty"
                for x, y, image in updates:
                    kind = "full" if image.size == size else "partial"
                    canvas.paste(image, (x, y))
                counts[kind] += 1
                expected = Image.frombytes(
                    "RGB", size, baseline.tobytes(), "raw", "BGRX"
                )
                if expected.tobytes() != canvas.tobytes():
                    raise AssertionError(
                        f"DXGI reconstruction mismatch at poll {index}"
                    )
    finally:
        capture.close()
    return counts


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--samples", type=int, default=100)
    args = parser.parse_args()
    if args.samples < 1:
        parser.error("samples must be positive")
    print(json.dumps(verify(args.samples)))
