"""Real canvas decoding and diagnostics on synthetic data only."""

import json
import re
import struct
from fractions import Fraction
from io import BytesIO

import av
import pytest
from PIL import Image
from test_api import PASSWORD

pw = pytest.importorskip("playwright.sync_api")
pytest_plugins = ["test_console"]


@pytest.fixture
def panel(page, console):
    page.goto(console[0])
    page.get_by_label("访问口令").fill(PASSWORD)
    page.get_by_role("button", name="登录", exact=True).click()
    page.locator("#acquire").wait_for()
    page.evaluate("""() => {
      const make = () => document.createElement('canvas');
      window.rendered = [];
      window.viewer = new LiveScreen(make(), make(), {
        onFrame:f => rendered.push(f.frame_id), onState:() => {}
      });
      viewer.adaptive = true;
      window.acknowledgements = [];
      window.testLink = viewer.link = {id:'sample',channel:{readyState:'open',send:msg => {
        const ctx=viewer.canvas.getContext('2d');
        acknowledgements.push([msg, ...ctx.getImageData(42,40,1,1).data]);
      }},options:{profile:'ai'},queue:Promise.resolve(),
      bytes:0,totalBytes:0,pending:0,frames:0,opened:performance.now()};
      window.deliver = async data => {
        viewer.receive(testLink,new Uint8Array(data));
        await testLink.queue;
        return acknowledgements.at(-1);
      };
    }""")
    return page


def frame(seq, encoding, image, *, base=None, rect=(0, 0, 160, 90)):
    codec = None
    if encoding == "h264":
        ctx = av.CodecContext.create("libx264", "w")
        ctx.width, ctx.height = image.size
        ctx.time_base = Fraction(1, 30)
        ctx.pix_fmt = "yuv420p"
        ctx.options = {"tune": "zerolatency", "profile": "baseline"}
        ctx.open()
        payload = b"".join(
            bytes(packet) for packet in ctx.encode(av.VideoFrame.from_image(image))
        )
        codec = (
            "avc1."
            + re.search(rb"\x00\x00\x01\x67(.{3})", payload, re.DOTALL)[1].hex().upper()
        )
    else:
        raw = BytesIO()
        image.save(raw, encoding.upper())
        payload = raw.getvalue()
    meta = {
        "session_id": "sample",
        "frame_id": f"sample.{seq}",
        "base_frame_id": f"sample.{base}" if base else None,
        "screen": {"x": -80, "y": 0, "width": 160, "height": 90},
        "mapping_id": "map",
        "version": seq,
        "kind": "frame",
        "age_ms": 12,
        "encoding": encoding,
        "codec": codec,
        "regions": [[*rect, len(payload), *image.size]],
    }
    head = json.dumps(meta).encode()
    return list(b"\x07" + struct.pack("!I", len(head)) + head + payload)


def test_scaled_webp_and_native_patch_ack_after_drawing(panel):
    first = frame(10, "webp", Image.new("RGB", (80, 45), "blue"))
    ack = panel.evaluate("deliver", first)
    assert ack[0] == "ack:sample:10:sample.10" and ack[3] > 240
    assert panel.evaluate("[viewer.canvas.width,viewer.canvas.height]") == [160, 90]
    patch = frame(
        14, "png", Image.new("RGB", (30, 20), "red"), base=10, rect=(40, 30, 30, 20)
    )
    assert panel.evaluate("deliver", patch) == [
        "ack:sample:14:sample.14",
        255,
        0,
        0,
        255,
    ]
    assert (
        panel.evaluate("viewer.canvas.getContext('2d').getImageData(39,40,1,1).data[2]")
        > 240
    )
    assert panel.evaluate("rendered") == ["sample.10", "sample.14"]
    bad = frame(
        18, "png", Image.new("RGB", (30, 20), "green"), base=12, rect=(40, 30, 30, 20)
    )
    assert panel.evaluate("deliver", bad) == ["reset", 255, 0, 0, 255]
    assert panel.evaluate("testLink.reset && !viewer.valid('sample.14')")


def test_actual_avc_and_no_decoder_fallback(panel):
    options = panel.evaluate("viewer.screenOptions()")
    assert options["profile"] == "ai" and "webp" in options["codecs"]
    if "h264" in options["codecs"]:
        encoded = frame(1, "h264", Image.new("RGB", (160, 90), "blue"))
        ack = panel.evaluate("deliver", encoded)
        assert ack[0] == "ack:sample:1:sample.1" and ack[3] > 220
    panel.evaluate("""() => {
        window.VideoDecoder = undefined;
        window.calls = 0;
        viewer.connect = () => { window.calls++; };
    }""")
    assert "h264" not in panel.evaluate("availableScreenCodecs()")
    encoded = frame(2, "h264", Image.new("RGB", (160, 90), "green"))
    panel.evaluate("deliver", encoded)
    assert panel.evaluate("calls") == 1
    assert "h264" not in panel.evaluate("viewer.screenOptions()")["codecs"]
    assert "sample.2" not in panel.evaluate("rendered")


def test_profile_and_transport_states_are_separate(panel):
    panel.evaluate("configureDisplay(true)")
    pw.expect(panel.locator("#streamProfile")).to_have_value("ai")
    for name in ("smooth", "balanced", "ai"):
        panel.select_option("#streamProfile", name)
        assert panel.evaluate("live.profile") == name
    panel.click("#openDiagnostics")
    panel.evaluate("""() => {
      window.qualitySample = data => qualityMetrics({open:true, responding:true,
        state:'live', fps:4.5, captureHealthy:true, healthy:true,
        totalBytes:2048, bps:512, route:'WSS', codec:'webp',
        ageMs:287, encodeMs:13, lossless:false, congested:true,
        metrics:{capture_fps:24.3,quality:44,scale:0.5,queue_bytes:934,
          unacked:1,merged:12,skipped:3,congested:true},...data});
      qualitySample({});
      connected(false);
    }""")
    for key, text in {
        "Control": "请求失败",
        "Channel": "WSS",
        "Capture": "正常",
        "Fresh": "已同步",
        "Up": "512 B/s",
        "Bytes": "2.00 KiB",
        "Age": "287 ms",
        "CaptureFps": "24.3 fps",
        "ReceiveFps": "4.5 fps",
        "Queue": "934 B",
        "Unacked": "1",
        "Skip": "12 / 3",
        "Encode": "13 ms",
        "Codec": "WebP",
        "Pressure": "链路拥堵",
    }.items():
        pw.expect(panel.locator("#diag" + key)).to_have_text(text)
    panel.evaluate("qualitySample({state:'stale',captureHealthy:false,healthy:false})")
    pw.expect(panel.locator("#diagCapture")).to_have_text("采集异常")
    pw.expect(panel.locator("#diagFresh")).to_have_text("已过期")
    panel.evaluate("qualitySample({state:'static',ageMs:61000,congested:false})")
    pw.expect(panel.locator("#diagFresh")).to_have_text("静止 · 已同步")
    pw.expect(panel.locator("#diagAge")).to_have_text("1 分 1 秒")
    assert panel.evaluate(
        "document.querySelector('#diagnostics').scrollWidth <= document.querySelector('#diagnostics').clientWidth"
    )


def test_live_profile_uses_new_session_and_current_canvas(panel, console):
    _, desktop = console
    requests = []
    panel.on(
        "request",
        lambda req: (
            requests.append(req.post_data_json)
            if req.url.endswith("/api/live/connect")
            else None
        ),
    )
    panel.click("#compatMode")
    panel.click("#acquire")
    panel.locator("#picture[aria-disabled=false]").wait_for(timeout=10000)
    old_id = panel.evaluate("live.link.id")
    assert requests[0]["profile"] == "ai"
    assert "webp" in requests[0]["codecs"]
    panel.fill("#command", '{"type":"click","x":4,"y":9}')
    panel.select_option("#streamProfile", "smooth")
    pw.expect(panel.locator("#confirmFrame")).to_be_visible(timeout=10000)
    pw.expect(panel.locator("#executeCommand")).to_be_disabled()
    assert requests[-1]["profile"] == "smooth"
    assert old_id != panel.evaluate("live.link.id")
    panel.click("#openDiagnostics")
    pw.expect(panel.locator("#diagnosticEvents")).to_contain_text(
        "收到画面确认", timeout=12000
    )
    pw.expect(panel.locator("#diagBudget")).to_contain_text("流畅")
    pw.expect(panel.locator("#diagAge")).not_to_have_text("—")
    assert panel.evaluate("live.link.metrics.profile==='smooth' && live.frameAge()>=0")
    assert not desktop.events
