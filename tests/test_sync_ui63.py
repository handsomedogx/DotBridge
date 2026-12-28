"""V6.3 sync and input invariants on synthetic pixels in a headless browser."""

import io
import json
import struct
import zlib

import pytest
from PIL import Image
from test_api import PASSWORD

from tools.lab import wait

pw = pytest.importorskip("playwright.sync_api")
pytest_plugins = ["test_console"]


def login(page, console, mode):
    origin, desktop = console
    page.goto(origin)
    page.fill("#password", PASSWORD)
    page.click("#login [type=submit]")
    page.locator("#acquire").wait_for()
    if mode == "compat":
        page.click("#compatMode")
    elif mode == "https":
        page.evaluate("live.setMode('https')")
    page.select_option("#streamProfile", "balanced")
    page.click("#acquire")
    wait(lambda: page.evaluate("valid() && live.link.confirmedFrame===frame.frame_id"))
    return desktop


@pytest.mark.parametrize("mode", ["compat", "https", "auto"])
def test_replace_live_baseline_requires_applied_ack(page, console, mode):
    desktop = login(page, console, mode)
    assert page.evaluate("live.link.options.sync_protocol===1")
    page.fill("#command", '{"type":"click","x":21,"y":40}')
    page.evaluate("""() => {
        const link=live.link,send=link.channel.send.bind(link.channel);
        window.check63={link,old:frame,send,requests:0};
        link.channel.send=text=>{
          if (text.startsWith('reset:')) check63.requests++;
          if (text.startsWith('ack:')) {
            check63.pixel=$('screen').getContext('2d').getImageData(6,8,1,1).data[2];
            check63.held=text;return;
          }
          send(text);
        };
    }""")
    desktop.capture = lambda r: Image.new("RGB", (r["width"], r["height"]), "blue")
    page.click("#syncLatest")
    assert page.evaluate("""() => {
        $('syncLatest').click();
        $('screen').click();
        $('executeCommand').click();
        return !valid() && $('syncLatest').disabled && $('readTree').disabled &&
               !$('release').disabled && !$('emergency').disabled && check63.requests===1;
    }""")
    wait(lambda: page.evaluate("!!check63.held"), 6.5)
    assert page.evaluate("""() => {
        const t=check63;
        return !valid() && t.link===live.link && frame.epoch!==t.old.epoch &&
          t.link.options.profile==='balanced' && frame.base_frame_id===null && frame.sync_id &&
          t.held==='ack:'+frame.session_id+':'+frame.version+':'+frame.frame_id &&
          t.pixel===255 && $('captureState').dataset.state==='recovering';
    }""")
    assert not desktop.events
    page.evaluate("check63.send(check63.held)")
    wait(lambda: page.evaluate("valid() && live.link.confirmedFrame===frame.frame_id"))
    pw.expect(page.locator("#confirmFrame")).to_be_visible()
    pw.expect(page.locator("#executeCommand")).to_be_disabled()
    assert not desktop.events


def chunk(version, color):
    png = io.BytesIO()
    Image.new("RGB", (12, 12), color).save(png, format="PNG")
    body = png.getvalue()
    header = json.dumps(
        {
            "kind": "frame",
            "session_id": "s",
            "version": version,
            "frame_id": f"s.{version}",
            "base_frame_id": None,
            "mapping_id": "physical",
            "encoding": "png",
            "controllable": True,
            "epoch": f"epoch{version}",
            "sync_id": "",
            "crc32": zlib.crc32(body),
            "screen": {"x": 0, "y": 0, "width": 12, "height": 12},
            "regions": [[0, 0, 12, 12, len(body)]],
        },
        separators=(",", ":"),
    ).encode()
    return list(struct.pack("!I", len(header)) + header + body)


def test_pong_during_server_initiated_full_frame_preserves_new_generation(
    page, console
):
    page.goto(console[0])
    result = page.evaluate(
        """async ([a,b])=>{
        const canvas=document.createElement('canvas'),pointer=document.createElement('canvas');
        const viewer=new LiveScreen(canvas,pointer,{onFrame:()=>{},onState:()=>{}});
        const received=[];
        const link=viewer.link={id:'s',syncId:'',nextSync:0,queue:Promise.resolve(),pending:0,
          session_id:'s',channel:{readyState:'open',send:text=>{
            if(text.startsWith('ack:')){
              const p=canvas.getContext('2d').getImageData(0,0,1,1).data;
              received.push([text,p[0],p[2]]);
            }
          }},options:{profile:'ai',sync_protocol:1},bytes:0,totalBytes:0,frames:0,
          compat:'ws',opened:performance.now(),sample:-1,decodeGeneration:0};
        const send=(flag,buf)=>viewer.receive(link,new Uint8Array([flag,...buf]));
        let seq=0;
        const status=(v,syncing,nonce='')=>send(0,new TextEncoder().encode(JSON.stringify({
          session_id:'s',sync_id:nonce,pong:Math.floor(performance.now()),healthy:true,
          epoch:'epoch'+v,ack:syncing?null:'s.'+v,frame_id:'s.'+v,syncing,
          sample:++seq,server_ms:seq+80000
        })));
        send(7,a);await link.queue;
        status(1,false);
        const first=viewer.valid('s.1');
        send(5,b.slice(0,100));
        status(2,true);
        const blocked=!viewer.valid('s.1');
        send(6,b.slice(100)); await link.queue;
        status(1,false,'retired');
        const waiting=!viewer.valid('s.2');
        status(2,false);
        return [first,blocked,waiting,viewer.valid('s.2'),received];
    }""",
        [chunk(1, "red"), chunk(2, "blue")],
    )
    assert result == [
        True,
        True,
        True,
        True,
        [["ack:s:1:s.1", 255, 0], ["ack:s:2:s.2", 0, 255]],
    ]


def test_recover_failed_draw_without_ack_and_release_during_sync(page, console):
    desktop = login(page, console, "compat")
    page.evaluate("""() => {
        const link=live.link,ctx=$('screen').getContext('2d');
        const send=link.channel.send.bind(link.channel),draw=ctx.drawImage.bind(ctx);
        window.check63={acks:[],resets:0,old:frame};
        link.channel.send=text=>{
          if(text.startsWith('ack:')) check63.acks.push(text);
          if(text.startsWith('reset:')) check63.resets++;
          send(text);
        };
        ctx.drawImage=(...args)=>{ctx.drawImage=draw;throw Error("simulated draw failure");};
    }""")
    desktop.patches.put(([(10, 12, Image.new("RGB", (4, 6), "red"))], None))
    wait(lambda: page.evaluate("check63.resets===1"))
    wait(lambda: page.evaluate("frame.epoch!==check63.old.epoch && valid()"), 6.5)
    assert page.evaluate(
        "check63.acks.length===1 && check63.acks[0].endsWith(':'+frame.frame_id)"
    )
    page.click("#syncLatest")
    page.click("#release")
    wait(lambda: page.evaluate("!mine() && !live.link && !frame"))
    assert not desktop.events


def test_explicit_unknown_result_looks_up_receipt_without_repeating_post(page, console):
    desktop = login(page, console, "compat")
    posted = []
    lookups = []

    def uncertain(route):
        posted.append(route.request.post_data_json["action_id"])
        res = route.fetch()
        result = res.json()
        result.update(status="unknown", sent=None)
        route.fulfill(response=res, json=result)

    page.route("**/api/execute", uncertain)
    page.on(
        "request",
        lambda r: (
            lookups.append(r.url.rsplit("/", 1)[1])
            if "/api/actions/" in r.url
            else None
        ),
    )
    page.fill("#command", '{"type":"key","keys":["5"]}')
    page.click("#executeCommand")
    pw.expect(page.locator("#feedback")).to_contain_text("回查原动作已发送")
    assert len(posted) == 1 and posted == lookups
    assert desktop.events == [("key", ["5"])]
    assert page.evaluate("uncertain && !valid()")
