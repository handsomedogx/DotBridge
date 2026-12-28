"""Headless Edge, loopback WSS and synthetic RGB pixels. No Windows input.

Run python -m tools.sync63 --out .runtime/sync63.json. Only the test receiver
is instrumented. Screen acquisition, delta generation and ACK handling use
the application's normal paths. No tokens, frame IDs or images are exported.
"""

import argparse
import hashlib
import json
import time
from datetime import UTC, datetime
from pathlib import Path

from PIL import Image
from playwright.sync_api import sync_playwright

from tools.lab import wait
from tools.synthetic import Capture, Desktop
from tools.target_lab import server

BLUE, RED, GREEN, YELLOW = "0000ff", "ff0000", "00ff00", "ffff00"
SIZE = 800, 450
RECT = 64, 48, 192, 144


class Panel(Desktop):
    def __init__(self):
        super().__init__()
        self.value = self.corner = BLUE
        self.sampled = None
        self.opens = 0

    def click(self, x, y, button, count):
        self.clicks.append([x, y])

    def expected(self):
        image = Image.new("RGB", SIZE, "#" + BLUE)
        image.paste("#" + self.value, RECT)
        # This corner intentionally receives no delta. Only fresh acquisition
        # of the entire surface can correct it during a manual sync.
        image.paste("#" + self.corner, (0, 0, 16, 16))
        return image


class Source(Capture):
    def poll(self, timeout_ms):
        d = self.desktop
        d.polls += 1
        if self.last == d.value:
            time.sleep(timeout_ms / 1000)
            return [], None
        full = self.last is None
        d.opens += int(full)
        picture = d.expected()
        d.sampled = self.last = d.value
        if full:
            return [(0, 0, picture)], None
        return [(*RECT[:2], picture.crop(RECT))], None


INSTRUMENT = r"""() => {
  const t=window.probe={paints:[],acks:[],requests:[],corruptions:0,failures:0,pongs:0};
  const ctx=()=>$('screen').getContext('2d');
  t.rgb=()=>Array.from(ctx().getImageData(90,70,1,1).data.slice(0,3))
    .map(x=>x.toString(16).padStart(2,'0')).join('');
  t.digest=async()=>Array.from(new Uint8Array(await crypto.subtle.digest(
    'SHA-256',ctx().getImageData(0,0,$('screen').width,$('screen').height).data)));
  t.synced=()=>valid() && t.status?.session_id===frame.session_id &&
    t.status.epoch===frame.epoch && t.status.ack===frame.frame_id && !t.status.syncing;
  t.execute=async (id,x,y)=>{
    const start=performance.now();
    const r=await fetch('/api/execute',{method:'POST',
      headers:{'Content-Type':'application/json','X-CSRF-Token':csrf},
      body:JSON.stringify({frame_id:id,action_id:crypto.randomUUID(),
        actions:[{type:'click',x,y}],wait_ms:0,refresh:false})});
    const reply=await r.json();
    return {http:r.status,reason:reply.detail||reply.reason,status:reply.status,
      completed:reply.completed||0,receipt_ms:Math.round(performance.now()-start)};
  };
  const send=WebSocket.prototype.send;
  WebSocket.prototype.send=function(msg) {
    if (typeof msg==='string' && msg.startsWith('ack:')) {
      t.acks.push({msg, color:t.rgb()});
      if (t.hold) { t.held=msg; return; }
    }
    if (typeof msg==='string' && msg.startsWith('reset:')) t.requests.push(msg.slice(6));
    return send.call(this,msg);
  };
  t.flush=()=>{
    t.hold=false;
    live.link.channel.send(t.held);
    t.held=null;
  };
  const paint=CanvasRenderingContext2D.prototype.drawImage;
  CanvasRenderingContext2D.prototype.drawImage=function(...args) {
    if (this.canvas===$('screen') && t.failPaint) {
      t.failPaint=false;
      t.drawFailure=true;
      throw new DOMException('Injected Canvas failure','InvalidStateError');
    }
    return paint.apply(this,args);
  };
  const decode=window.createImageBitmap;
  window.createImageBitmap=async(...args)=>{
    if (t.reject) {
      t.reject--;
      t.failures++;
      throw new DOMException('Injected decode failure','EncodingError');
    }
    const bitmap=await decode(...args);
    if (t.pause) {
      t.pause=false;
      await new Promise(resolve=>{t.resume=resolve;});
    }
    return bitmap;
  };
  const draw=live.onFrame;
  live.onFrame=f=>{
    t.paints.push({full:f.base_frame_id===null,version:f.version,color:t.rgb(),
      base:f.base_frame_id && Number(f.base_frame_id.split('.').at(-1)),bytes:f.image_bytes});
    draw(f);
  };
  const receive=live.receive.bind(live);
  live.receive=(link,b)=>{
    if (!b[0] && link===live.link) {
      t.status=JSON.parse(new TextDecoder().decode(b.subarray(1)));
      t.pongs++;
    }
    if (b[0]===7 && link===live.link) {
      t.lastPacket=b.slice();
      t.initialPacket??=b.slice();
      if (t.corrupt) {
        // Mutate metadata only. The original PNG is still decodable and all
        // lengths are valid, so the test cannot pass on a decoder error.
        const n=new DataView(b.buffer,b.byteOffset+1).getUint32(0);
        const raw=new TextDecoder().decode(b.subarray(5,5+n));
        const key=t.corrupt;
        const value=JSON.parse(raw)[key];
        const text=JSON.stringify(value);
        const i=typeof value==='number'?text.length-1:text.length-2;
        const changed=text.slice(0,i)+(text[i]==='1'?'2':'1')+text.slice(i+1);
        const updated=raw.replace('"'+key+'":'+text,'"'+key+'":'+changed);
        if (raw===updated) throw Error('missing field');
        b=b.slice();
        b.set(new TextEncoder().encode(updated),5);
        t.corrupt=null;
        t.corruptions++;
      }
    }
    return receive(link,b);
  };
}"""


def check(page, panel):
    wait(lambda: page.evaluate("probe.synced()"), 12)
    actual = bytes(page.evaluate("probe.digest()"))
    expected = panel.expected().convert("RGBA").tobytes()
    assert actual == hashlib.sha256(expected).digest(), "Canvas/source mismatch"


def elapsed(start):
    return round((time.perf_counter() - start) * 1000)


def reversal(page, panel):
    start = time.perf_counter()
    page.evaluate("probe.hold=true")
    panel.value = RED
    wait(lambda: page.evaluate("!!probe.held"))
    held = time.perf_counter()
    assert page.evaluate(
        "probe.rgb()===probe.acks.at(-1).color && probe.rgb()==='ff0000'"
    )
    panel.value = BLUE
    wait(lambda: panel.sampled == BLUE)
    # Several polls have now consumed C while the only confirmed image is A.
    page.wait_for_timeout(500)
    assert page.evaluate("probe.status.ack!==frame.frame_id && probe.paints.length===2")
    delay = elapsed(start)
    held_ms = elapsed(held)
    start = time.perf_counter()
    page.evaluate("probe.flush()")
    wait(lambda: page.evaluate("probe.paints.length>=3"))
    check(page, panel)
    paints = page.evaluate("probe.paints")
    assert [f["color"] for f in paints] == [BLUE, RED, BLUE]
    assert [f["base"] for f in paints] == [
        None,
        paints[0]["version"],
        paints[1]["version"],
    ]
    assert page.evaluate(
        "probe.acks[0].color==='0000ff' && probe.acks.at(-1).color==='0000ff'"
    )
    return {
        "frames": paints,
        "red_ack_held_ms": held_ms,
        "red_update_to_ack_release_ms": delay,
        "release_to_confirmed_check_ms": elapsed(start),
    }


def manual(page, panel):
    before = panel.opens
    page.evaluate("""() => {
      probe.prev=frame;
      probe.pause=true;
      probe.before=probe.paints.length;
      probe.sent=probe.acks.length;
    }""")
    panel.value = RED
    wait(lambda: page.evaluate("!!probe.resume"))
    panel.corner = YELLOW
    panel.value = GREEN
    wait(lambda: panel.sampled == GREEN)
    page.evaluate("probe.hold=true")
    start = time.perf_counter()
    page.click("#syncLatest")
    wait(lambda: page.evaluate("probe.requests.length===1"))
    assert page.evaluate("""() => {
        $('syncLatest').click();
        return !valid() && $('syncLatest').disabled && !$('release').disabled && !$('emergency').disabled;
    }""")
    page.evaluate("probe.resume()")
    wait(
        lambda: page.evaluate(
            "!!probe.held && probe.status?.sync_id===probe.requests[0]"
        )
    )
    page.evaluate("""() => {
      probe.n=probe.pongs;
      live.receive(live.link,probe.initialPacket);
    }""")
    wait(lambda: page.evaluate("probe.pongs>probe.n"))
    assert page.evaluate("""!valid() && probe.requests.length===1 && probe.status.syncing &&
        $('captureState').dataset.state==='recovering' &&
        probe.paints.length===probe.before+1 && probe.paints.at(-1).full &&
        probe.acks.length===probe.sent+1 && probe.acks.at(-1).color==='00ff00' &&
        probe.prev.epoch!==live.link.frame.epoch &&
        live.link.frame.sync_id===probe.requests[0]""")
    assert panel.opens == before + 1
    refusal = page.evaluate("probe.execute(probe.prev.frame_id,600,300)")
    assert refusal["http"] == 409 and not panel.clicks
    assert not page.evaluate("valid()")
    page.evaluate("probe.flush()")
    check(page, panel)
    assert page.evaluate("live.link.route==='WSS' && live.link.options.profile==='ai'")
    return {
        "elapsed_with_held_ack_ms": elapsed(start),
        "new_captures": panel.opens - before,
        "discarded_decode": True,
        "discarded_old_full": True,
        "blocked_until_ack": True,
        "old_observation": refusal,
        "release_and_stop_enabled": True,
        "coalesced_double_click": True,
        "full_pixel_match": True,
    }


def recover(page, panel, kind):
    page.evaluate(
        """key=>{
      const t=probe;
      t.prev=frame;
      t.before=t.paints.length;
      t.sent=t.acks.length;
      if(key==='ack_timeout') t.hold=true;
      else if(key==='decode') t.reject=2;
      else if(key==='draw') t.failPaint=true;
      else t.corrupt=key;
    }""",
        kind,
    )
    start = time.perf_counter()
    panel.value = RED if panel.value != RED else GREEN
    if kind == "ack_timeout":
        wait(lambda: page.evaluate("!!probe.held"))
        page.evaluate("probe.hold=false")
    wait(lambda: page.evaluate("probe.synced() && frame.epoch!==probe.prev.epoch"), 12)
    duration = elapsed(start)
    check(page, panel)
    assert page.evaluate("live.link.route==='WSS' && frame.base_frame_id===null")
    frames = page.evaluate("probe.paints.slice(probe.before)")
    if kind == "ack_timeout":
        assert len(frames) == 2 and frames[0]["full"] is False
        page.evaluate("probe.flush()")
    else:
        assert len(frames) == 1 and page.evaluate("probe.acks.length===probe.sent+1")
        if kind == "decode":
            assert page.evaluate("probe.failures===2")
        elif kind == "draw":
            assert page.evaluate("probe.drawFailure")
        else:
            assert page.evaluate("probe.corrupt===null")
    return {
        "recovery_ms": duration,
        "paint_count": len(frames),
        "confirmed_full": True,
        "full_pixel_match": True,
    }


def reconnect(page, panel):
    # Delayed ACK of a genuinely applied but unconfirmed update on the old socket.
    page.evaluate("probe.hold=true")
    panel.value = BLUE
    wait(lambda: page.evaluate("!!probe.held"))
    page.evaluate("""() => {
      probe.old=live.link;
      probe.packet=probe.lastPacket;
      probe.hold=false;
      probe.old.channel.close();
    }""")
    start = time.perf_counter()
    wait(lambda: page.evaluate("probe.synced() && live.link.id!==probe.old.id"))
    check(page, panel)
    route = page.evaluate("live.link.route")
    first = elapsed(start)
    # Keep the new session's first ACK outstanding, then inject both a delayed
    # old ACK and the original session's valid ACK with this same version.
    page.evaluate("""() => {
      probe.stale=probe.held;
      probe.held=null;
      probe.hold=true;
      live.setMode('compat');
    }""")
    wait(lambda: page.evaluate("live.link?.route==='WSS' && !!probe.held"))
    assert page.evaluate("""probe.acks[0].msg.split(':')[2]===probe.held.split(':')[2] &&
        probe.acks[0].msg.split(':')[1]!==probe.held.split(':')[1]""")
    page.evaluate("""() => {
      probe.hold=false;
      probe.n=probe.pongs;
      live.receive(probe.old,probe.packet);
      live.link.channel.send(probe.stale);
      live.link.channel.send(probe.acks[0].msg);
    }""")
    wait(lambda: page.evaluate("probe.pongs>probe.n+1"))
    assert page.evaluate("!valid() && probe.status.syncing && !probe.status.ack")
    page.evaluate("probe.flush()")
    check(page, panel)
    page.evaluate("probe.fresh=frame")
    panel.value = RED
    wait(
        lambda: page.evaluate(
            "probe.synced() && frame.base_frame_id===probe.fresh.frame_id"
        )
    )
    check(page, panel)
    return {
        "automatic_route": route,
        "recovery_ms": first,
        "late_ack_test_route": "WSS",
        "late_ack_ignored": True,
        "old_ack_with_same_version_ignored": True,
        "next_delta_pixel_match": True,
    }


def with_pending_ack(page, panel, changed):
    page.evaluate("probe.hold=true")
    panel.value = GREEN
    wait(lambda: page.evaluate("!!probe.held"))
    page.evaluate("""() => {
      probe.result=null;
      probe.execute(frame.frame_id,90,70).then(r=>probe.result=r);
    }""")
    if changed:
        panel.value = BLUE
        wait(lambda: panel.sampled == BLUE)
    page.wait_for_timeout(100)
    assert page.evaluate("probe.result===null")
    page.evaluate("probe.flush()")
    result = wait(lambda: page.evaluate("probe.result"))
    if changed:
        assert result["reason"] == "target_changed" and result["completed"] == 0
        wait(lambda: page.evaluate("probe.rgb()==='0000ff'"))
    else:
        assert result["status"] == "sent" and result["completed"] == 1
    check(page, panel)
    return result


def trial(pw, report):
    desktop = Panel()
    with server(desktop, lambda d: Source(desktop, d)) as (origin, password, pin):
        browser = pw.chromium.launch(
            channel="msedge",
            headless=True,
            args=["--ignore-certificate-errors-spki-list=" + pin, "--no-proxy-server"],
        )
        try:
            page = browser.new_page(viewport={"width": 1440, "height": 960})
            page.set_default_timeout(10000)
            page.route(
                "**/*",
                lambda r: (
                    r.continue_()
                    if r.request.url.startswith(origin + "/")
                    else r.abort()
                ),
            )
            page.goto(origin)
            page.fill("#password", password)
            page.click("#login [type=submit]")
            page.click("#compatMode")
            page.evaluate(INSTRUMENT)
            page.click("#acquire")
            check(page, desktop)
            assert page.evaluate(
                "live.link.route==='WSS' && live.link.options.sync_protocol===1"
            )
            polls = desktop.polls
            page.wait_for_timeout(2300)
            check(page, desktop)
            assert desktop.polls > polls and page.evaluate(
                "probe.paints.length===1 && $('captureState').dataset.state==='static'"
            )
            report["idle"] = {
                "wait_ms": 2300,
                "capture_polls": desktop.polls - polls,
                "additional_images": 0,
            }
            report["blue_red_blue"] = reversal(page, desktop)
            report["manual"] = manual(page, desktop)
            for kind in (
                "crc32",
                "base_frame_id",
                "session_id",
                "version",
                "frame_id",
                "decode",
                "draw",
                "ack_timeout",
            ):
                report[kind] = recover(page, desktop, kind)
            report["reconnect"] = reconnect(page, desktop)
            assert not desktop.clicks
            report["target_changed_while_waiting"] = with_pending_ack(
                page, desktop, True
            )
            assert not desktop.clicks
            report["ack_before_dispatch"] = with_pending_ack(page, desktop, False)
            assert desktop.clicks == [[90, 70]]
            report["dispatches"] = len(desktop.clicks)
            page.click("#release")
            wait(lambda: not desktop.open)
            report["passed"] = True
        finally:
            browser.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=Path(".runtime/sync63.json"))
    args = parser.parse_args()
    report = {
        "utc": datetime.now(UTC).isoformat(),
        "synthetic": True,
        "resolution": SIZE,
        "route": "WSS loopback",
        "passed": False,
    }
    try:
        with sync_playwright() as pw:
            trial(pw, report)
    finally:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf8")
        print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
