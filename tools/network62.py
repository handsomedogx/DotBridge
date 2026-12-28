"""Reproducible WSS slow-receiver, missing-update and restart tests with no OS input."""

import asyncio
import json
import threading
import time
from datetime import UTC, datetime
from unittest.mock import patch

from playwright.sync_api import sync_playwright

from app.core.compat import SocketStream
from tools.lab import wait
from tools.synthetic import Capture, Desktop, verify_pixels
from tools.target_lab import server


def trial(pw):
    desktop = Desktop()
    report = {
        "utc": datetime.now(UTC).isoformat(),
        "route": "WSS loopback",
        "synthetic": True,
    }
    original = SocketStream._send
    delays = []
    sent = []
    fault = {"slow": False, "drop": False}

    async def send(stream, data):
        # Delay the outbound picture task, leaving capture, input and heartbeats live.
        if fault["slow"]:
            await asyncio.sleep(0.23)
        if fault["drop"]:
            fault["drop"] = False
            return
        sent.append(
            (
                stream.sequence,
                stream.delivery.flight.size if stream.delivery.flight else 0,
            )
        )
        await original(stream, data)

    with (
        patch.object(SocketStream, "_send", send),
        server(desktop, lambda d: Capture(desktop, d)) as (origin, password, pin),
    ):
        b = pw.chromium.launch(
            channel="msedge",
            args=["--ignore-certificate-errors-spki-list=" + pin, "--no-proxy-server"],
        )
        try:
            p = b.new_page()
            p.goto(origin)
            p.fill("#password", password)
            p.click("#login [type=submit]")
            p.click("#compatMode")
            p.evaluate("""() => {
                window.fault={delay:0,seen:[],miss:0,metrics:[],pending:0};
                const onFrame=live.onFrame,paint=live.paint.bind(live),receive=live.receive.bind(live);
                live.onFrame=f=>{
                    if (f.base_frame_id && f.base_frame_id!==fault.last) fault.miss++;
                    fault.last=f.frame_id;
                    fault.seen.push({version:f.version,full:!f.base_frame_id,age:live.frameAge?.(live.link)??0});
                    onFrame(f);
                };
                live.paint=async(link,bytes)=>{
                    if (fault.delay) await new Promise(resolve=>setTimeout(resolve,fault.delay));
                    return paint(link,bytes);
                };
                live.receive=(link,b)=>{
                    if (fault.dropMiddle && b[0]===4) {
                        fault.dropMiddle=false;
                        fault.omitted=b.length;
                        return;
                    }
                    receive(link,b);
                    if(b[0]===0) fault.metrics.push(link.metrics);
                    fault.pending=Math.max(fault.pending,link.pending);
                };
            }""")
            p.click("#acquire")
            wait(lambda: p.evaluate("valid() && live.link.route==='WSS'"))
            verify_pixels(p, desktop)
            stop = threading.Event()

            def change():
                while not stop.wait(0.032):
                    desktop.value += 1

            fault["slow"] = True
            p.evaluate("fault.delay=420")
            initial = desktop.polls
            producer = threading.Thread(target=change)
            producer.start()
            try:
                for _ in range(6):
                    p.wait_for_timeout(550)
                    ms = p.evaluate("""async()=> {
                      const t=performance.now();
                      const result=await api('execute',{frame_id:frame.frame_id,action_id:crypto.randomUUID(),
                        actions:[{type:'click',x:500,y:300}],wait_ms:0,refresh:false});
                      if(result.status!=='sent') throw Error('unrelated command blocked');
                      return Math.round(performance.now()-t);
                    }""")
                    delays.append(ms)
            finally:
                stop.set()
                producer.join()
            then = time.perf_counter()
            report["slow"] = p.evaluate("""() => ({
                paints:fault.seen.length,versions:fault.seen.map(x=>x.version),
                max_decoder_queue:fault.pending,
                max_unacked:Math.max(...fault.metrics.map(m=>m?.unacked||0)),
                max_queue_bytes:Math.max(...fault.metrics.map(m=>m?.queue_bytes||0)),
                merged:Math.max(...fault.metrics.map(m=>m?.merged||0)),
                stale_base:fault.miss
            })""")
            report["slow"].update(
                captures=desktop.polls - initial,
                delay_ms=230,
                decode_ms=420,
                receipt_ms=delays,
            )
            assert report["slow"]["max_unacked"] == 1 and report["slow"]["merged"] > 0
            assert (
                report["slow"]["max_decoder_queue"] <= 1
                and not report["slow"]["stale_base"]
            )
            assert len(desktop.clicks) == 6
            fault["slow"] = False
            p.evaluate("fault.delay=0")
            p.wait_for_timeout(900)
            verify_pixels(p, desktop)
            report["caught_up_checked_ms"] = round(1000 * (time.perf_counter() - then))
            old = p.evaluate("frame.frame_id")
            fault["drop"] = True
            desktop.value += 1
            wait(lambda: not fault["drop"])
            desktop.value += 1
            start = time.monotonic()
            wait(
                lambda: p.evaluate(
                    "old=>valid() && frame.frame_id!==old && !frame.base_frame_id", old
                ),
                8,
            )
            verify_pixels(p, desktop)
            report["discarded_packet_resync_ms"] = round(
                (time.monotonic() - start) * 1000
            )
            old = p.evaluate("frame.frame_id")
            p.evaluate("live.link.frame.frame_id+='-broken'")
            desktop.value += 1
            wait(
                lambda: p.evaluate(
                    "old=>valid() && frame.frame_id!==old && !frame.base_frame_id", old
                ),
                8,
            )
            verify_pixels(p, desktop)
            report["damaged_base_recovered"] = True
            # A receiver loses a middle fragment of a large keyframe. The
            # incomplete PNG must never be painted, ACKed or used as a base.
            count = p.evaluate("fault.seen.length")
            p.evaluate("fault.dropMiddle=true;live.link.channel.send('reset')")
            wait(lambda: p.evaluate("fault.omitted>0"), 7)
            start = time.monotonic()
            wait(
                lambda: p.evaluate(
                    "n=>valid() && fault.seen.length>n && !frame.base_frame_id", count
                ),
                9,
            )
            report["lost_fragment_bytes"] = p.evaluate("fault.omitted")
            report["lost_fragment_recovery_ms"] = round(
                (time.monotonic() - start) * 1000
            )
            report["paints_during_fragment_recovery"] = (
                p.evaluate("fault.seen.length") - count
            )
            assert report["paints_during_fragment_recovery"] == 1
            verify_pixels(p, desktop)
            before = p.evaluate("frame.session_id")
            p.evaluate("live.link.channel.close()")
            wait(
                lambda: p.evaluate(
                    "sid=>valid() && frame.session_id!==sid && !frame.base_frame_id",
                    before,
                ),
                10,
            )
            verify_pixels(p, desktop)
            report["restart_full"] = True
            report["post_restart_route"] = p.evaluate("live.link.route")
            report["commands"] = len(desktop.clicks)
            assert report["commands"] == 6
            p.click("#release")
            wait(lambda: not desktop.open)
        finally:
            b.close()
    return report


if __name__ == "__main__":
    with sync_playwright() as playwright:
        print(json.dumps(trial(playwright), indent=2))
