"""Recovery before the very first pixel, using a synthetic desktop and headless Edge."""

import pytest
from test_api import PASSWORD
from test_sync_ui63 import chunk

from tools.lab import wait

pw = pytest.importorskip("playwright.sync_api")
pytest_plugins = ["test_console"]


def ready(page, console, mode):
    page.goto(console[0])
    page.fill("#password", PASSWORD)
    page.click("#login [type=submit]")
    page.locator("#acquire").wait_for()
    page.evaluate("mode => live.setMode(mode)", mode)


@pytest.mark.parametrize("mode", ["compat", "https"])
def test_manual_reset_without_first_image_then_hold_ack(page, console, mode):
    ready(page, console, mode)
    page.evaluate("""() => {
        const receive = live.receive.bind(live);
        window.block = true;
        live.receive = (link, bytes) => {
          if (block && bytes[0] !== 0) {window.dropped = true; return;}
          receive(link,bytes);
        };
    }""")
    page.click("#acquire")
    wait(lambda: page.evaluate("window.dropped && mine() && !frame && !valid()"))
    pw.expect(page.locator("#syncLatest")).to_be_enabled()
    page.evaluate("""() => {
        const link = live.link, send = link.channel.send.bind(link.channel);
        window.check = {link, send};
        link.channel.send = msg => {
          if (msg.startsWith("ack:")) {check.ack=msg;return;}
          send(msg);
        };
        window.block = false;
    }""")
    page.click("#syncLatest")
    wait(lambda: page.evaluate("check.ack && live.link.awaitingBase"))
    assert page.evaluate("""() => {
      $('screen').click();
      return !valid() && check.link === live.link && !!frame.sync_id &&
        frame.base_frame_id===null && $('picture').getAttribute('aria-disabled')==='true' &&
        $('executeCommand').disabled && !$('release').disabled && !$('emergency').disabled;
    }""")
    page.evaluate("check.send(check.ack)")
    wait(lambda: page.evaluate("valid() && live.link.confirmedFrame===frame.frame_id"))
    wait(lambda: page.evaluate("live.events.some(e=>e.event==='收到画面确认')"))
    events = page.evaluate("live.events.map(e=>e.event)")
    for name in (
        "桌面捕获成功",
        "首帧已编码",
        "首帧已提交到通道",
        "全帧接收完成",
        "全帧解码完成",
        "首帧已绘制",
        "全帧绘制确认",
        "收到画面确认",
    ):
        assert name in events
    assert not console[1].events


@pytest.mark.parametrize("fault", ["offline", "ack", "reset"])
def test_manual_reconnect_while_automatic_recovery_unavailable(page, console, fault):
    ready(page, console, "compat")
    acquisitions = []
    page.on(
        "request",
        lambda req: (
            acquisitions.append(1) if req.url.endswith("/control/acquire") else None
        ),
    )
    page.evaluate(
        """fault => {
        if (fault !== 'ack') return;
        const paint=live.paint.bind(live);
        live.paint = (link,packet) => {
            live.paint = paint;
            const send = link.channel.send.bind(link.channel);
            link.channel.send = text => {if (!text.startsWith('ack:')) send(text)};
            return paint(link,packet);
        };
    }""",
        fault,
    )
    page.click("#acquire")
    if fault == "ack":
        wait(lambda: page.evaluate("live.link?.awaitingBase && !valid()"))
    else:
        wait(lambda: page.evaluate("valid()"))
    page.evaluate(
        """fault => {
        window.previous=live.link;
        if(fault==='offline') live.lost(previous,'测试断开',false);
        if(fault==='reset') live.pauseInput(previous,false);
    }""",
        fault,
    )
    pw.expect(page.locator("#syncLatest")).to_be_enabled()
    assert page.evaluate("mine() && !valid()")
    page.click("#syncLatest")
    wait(lambda: page.evaluate("valid() && live.link.confirmedFrame===frame.frame_id"))
    assert page.evaluate("""() => {
        const current=live.link;
        live.receive(previous, new Uint8Array([7,0]));
        return previous!==current && current===live.link && frame.base_frame_id===null &&
          previous.id!==frame.session_id && valid();
    }""")
    assert acquisitions == [1] and not console[1].events


def test_distinct_pipeline_failures_and_rolling_server_events(page, console):
    page.goto(console[0])
    errors = page.evaluate(
        """async packet => {
        const canvas=document.createElement('canvas'),cursor=document.createElement('canvas');
        const viewer=new LiveScreen(canvas,cursor,{onFrame:()=>{},onState:()=>{}});
        const create=window.createImageBitmap;
        const context=canvas.getContext('2d');
        const draw=context.drawImage.bind(context);
        const fail=()=>{throw Error("details must not be logged")};
        for (const failure of ["receive","decode","draw","ack"]) {
            const link=viewer.link={id:'s',syncId:'',nextSync:0,queue:Promise.resolve(),pending:0,
              channel:{readyState:'open',send:text=>{
                if(failure==='ack' && text.startsWith("ack:")) fail()
              }},options:{profile:'ai',sync_protocol:1},bytes:0,totalBytes:0,frames:0,
              compat:'ws',opened:performance.now(),sample:-1,decodeGeneration:0};
            window.createImageBitmap=failure==='decode'?fail:create;
            context.drawImage=failure==='draw'?fail:draw;
            const buf=new Uint8Array([7,...packet]);
            if(failure==='receive') buf[buf.length-1]^=1;
            viewer.receive(link,buf);
            await link.queue;
            if(viewer.valid('s.1')) throw Error('illegal input enabled');
        }
        const deliver = seqs => viewer.importTrace(viewer.link, {
            ref:'test',events:seqs.map(seq=>({seq,event:'step'+seq}))});
        deliver([1,2]);deliver([2,3]);deliver([5,6]);
        if(JSON.stringify(viewer.events.filter(e=>e.side==='桌面').map(e=>e.event))
          !== JSON.stringify(['step1','step2','step3','step5','step6'])) throw Error();
        if(JSON.stringify(viewer.events).includes('details must not be logged')) throw Error();
        return viewer.events.filter(e=>e.error).map(e=>e.event);
    }""",
        chunk(1, "blue"),
    )
    assert errors == ["接收校验失败", "解码失败", "绘制失败", "ACK 发送失败"]


@pytest.mark.parametrize("mode", ["compat", "https"])
def test_sync_clicked_while_connect_request_is_in_flight(page, console, mode):
    ready(page, console, mode)
    page.evaluate("""() => {
        const api=live.api;
        window.connections=0;
        live.api=async (path,...args)=>{
            if (path==='live/connect' && ++connections===1) {
                await new Promise(resolve=>{window.unblock=resolve});
            }
            return api(path,...args);
        };
    }""")
    page.click("#acquire")
    wait(lambda: page.evaluate("!!window.unblock"))
    page.click("#syncLatest")
    assert page.evaluate("live.link.queuedSync && !valid() && connections===1")
    page.evaluate("unblock()")
    wait(lambda: page.evaluate("valid() && live.link.confirmedFrame===frame.frame_id"))
    assert page.evaluate(
        "connections===1 && !!frame.sync_id && frame.base_frame_id===null"
    )
    assert not console[1].events
