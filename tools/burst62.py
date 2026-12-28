"""Headless 1080p WSS test. Keys, clicks and all pixels stay in memory."""

import json
import random
from datetime import UTC, datetime

from PIL import Image
from playwright.sync_api import sync_playwright

from tools.lab import wait
from tools.synthetic import RECT, Capture, Desktop, patch
from tools.target_lab import bench


class Counter(Desktop):
    def device(self):
        device = super().device()
        for rect in (device["screen"], device["monitors"][0]):
            rect.update(width=1920, height=1080)
        return device

    def key(self, keys):
        assert keys == ["5"]
        self.value += 1


class Motion(Capture):
    def __init__(self, desktop, device):
        super().__init__(desktop, device)
        rng = random.Random(905)
        self.noise = [
            Image.frombytes("RGB", (1200, 1080), rng.randbytes(1200 * 1080 * 3))
            for _ in range(3)
        ]
        self.simple = [
            Image.new("RGB", (1200, 1080), c) for c in ("navy", "green", "white")
        ]

    def poll(self, timeout_ms):
        d = self.desktop
        d.polls += 1
        # Start at a constrained resolution. After one input, leave lots of
        # headroom but keep the background moving throughout the input burst.
        background = (self.simple if d.value else self.noise)[d.polls % 3]
        if self.last is None:
            image = Image.new("RGB", (1920, 1080), "#efefef")
            image.paste(background, (720, 0))
            image.paste(patch(d.value), RECT)
            self.last = d.value
            return [(0, 0, image)], None
        changes = [(720, 0, background)]
        if self.last != d.value:
            self.last = d.value
            changes.append((*RECT[:2], patch(d.value)))
        return changes, None


def trial():
    d = Counter()
    report = {
        "utc": datetime.now(UTC).isoformat(),
        "stage": "burst",
        "synthetic": True,
        "actions": [],
    }
    with sync_playwright() as pw, bench(pw, d, lambda dev: Motion(d, dev), report) as p:
        p.evaluate("""() => {
            window.history62=[];
            const draw=live.onFrame;
            live.onFrame=f=>{
              history62.push([f.version,f.scale,f.encoding,f.image_bytes]);
              draw(f);
            };
        }""")
        wait(lambda: p.evaluate("valid() && frame.scale<1 && lab.frames>=4"), 12)
        p.evaluate("window.starting=frame.mapping_id")
        report["initial_scale"] = p.evaluate("frame.scale")
        for i in range(20):
            p.evaluate("lab.observe({x:360,y:200})")
            p.wait_for_timeout(180)
            step = (
                {"type": "key", "keys": ["5"]}
                if i < 8
                else {"type": "click", "x": 360, "y": 200}
            )
            receipt = p.evaluate("lab.execute", [step, [48, 24, 184, 32]])
            report["actions"].append(receipt)
            assert receipt["status"] == "sent" and d.value == i + 1, receipt
            wait(lambda: p.evaluate("lab.latency>0"), 3)
            receipt["visible_ms"] = round(p.evaluate("lab.latency"), 2)
            assert p.evaluate("starting===frame.mapping_id"), (
                i,
                p.evaluate("history62"),
            )
        report.update(
            completed=d.value,
            click_count=len(d.clicks),
            mapping_stable=True,
            final_scale=p.evaluate("frame.scale"),
            frames=p.evaluate("lab.frames"),
        )
        assert d.value == 20 and len(d.clicks) == 12
    return report


if __name__ == "__main__":
    print(json.dumps(trial(), indent=2))
