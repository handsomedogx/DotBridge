"""Isolated Edge client and loopback server shared by the local acceptance runs."""

import json
import secrets
import socket
import threading
import time
from contextlib import contextmanager, nullcontext
from pathlib import Path

import uvicorn
from playwright.sync_api import sync_playwright

from app.core.config import Settings
from app.main import create_app
from tools.turn import local_turn


def save(name, result):
    output = Path("docs") / (name + ".json")
    output.parent.mkdir(exist_ok=True)
    output.write_text(
        json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf8"
    )
    print(result, flush=True)


def wait(probe, timeout=12):
    deadline = time.perf_counter() + timeout
    while time.perf_counter() < deadline:
        result = probe()
        if result:
            return result
        time.sleep(0.025)
    raise TimeoutError("Check failed: " + str(probe.__code__.co_firstlineno))


@contextmanager
def serve(app, sock):
    config = uvicorn.Config(
        app,
        access_log=False,
        proxy_headers=False,
        ws="websockets-sansio",
        ws_max_size=512,
        ws_per_message_deflate=False,
        log_config=None,
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(
        target=server.run, kwargs={"sockets": [sock]}, daemon=True
    )
    thread.start()
    try:
        wait(lambda: server.started)
        yield
    finally:
        server.should_exit = True
        thread.join(timeout=5)


@contextmanager
def browser():
    with sync_playwright() as pw:
        driver = pw.chromium.launch(channel="msedge", headless=True)
        try:
            page = driver.new_page(viewport={"width": 1440, "height": 960})
            page.on("pageerror", lambda e: print("JS error:", str(e)[:160], flush=True))
            page.set_default_timeout(7000)
            yield page
        finally:
            driver.close()


@contextmanager
def client(adapter, factory=None, relay=False):
    with local_turn() if relay else nullcontext() as turn, socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        password = secrets.token_urlsafe()
        extra = (
            {
                "turn_url": turn[0],
                "turn_user": turn[1],
                "turn_credential": turn[2],
                "ice_policy": "relay",
            }
            if turn
            else {}
        )
        app = create_app(
            Settings(password=password, port=port, **extra),
            adapter=adapter,
            capture_factory=factory,
        )
        with serve(app, sock), browser() as page:
            page.goto(f"http://127.0.0.1:{port}")
            page.fill("#password", password)
            page.click("#login [type=submit]")
            page.locator("#acquire").wait_for()
            page.evaluate("""() => {
              window.lab = {frames:[], wire:0, cursors:0, shapes:0, screens:0};
              const receive = live.receive.bind(live), paint = live.paint.bind(live);
              const original = window.fetch;
              window.fetch = (url,...args) => {
                if (url === '/api/screen') lab.screens++;
                return original(url,...args);
              };
              live.receive = (link, chunk) => { lab.wire += chunk.length; receive(link,chunk); };
              live.paint = async (link, packet) => {
                const prev = link.frame;
                await paint(link,packet);
                if (link.frame && prev !== link.frame) {
                  const f = link.frame;
                  lab.frames.push({time:performance.now(), bytes:f.image_bytes,
                    full:f.base_frame_id===null, count:f.regions.length,
                    area:f.regions.reduce((s,[x,y,w,h])=>s+w*h,0)});
                } else lab.cursors++;
              };
              document.getElementById('acquire').addEventListener('click', () => lab.start = performance.now(), true);
            }""")
            page.click("#acquire")
            try:
                wait(lambda: page.evaluate("valid()"), 18)
            except TimeoutError:
                print(
                    page.evaluate("""() => [document.getElementById('captureState').textContent,
                  lab.frames.length, live.link?.pc?.connectionState, live.link?.sample, frame?.controllable,
                  live.link?.reset, document.getElementById('feedback').textContent]""")
                )
                raise
            try:
                yield page
            finally:
                if page.evaluate("mine()"):
                    page.evaluate("api('control/stop', {})")


def command(page, step):
    result = page.evaluate(
        """async step => {
      if (!valid()) return ['not-ready'];
      lab.input = performance.now();
      lab.before = lab.frames.length;
      const reply = await api('execute', {action_id:crypto.randomUUID(), frame_id:frame.frame_id,
        actions:[step], refresh:false, wait_ms:0});
      return [reply.status,reply.reason,reply.physical,reply.captured];
    }""",
        step,
    )
    if result[0] != "sent" or result[-1]:
        raise AssertionError(result)
    return result
