"""Real child on a private loopback port. No tunnel, screenshots or input."""

import http.client
import json
import secrets
import socket
import time

from app.portable.controller import Controller
from app.portable.network import local_ok
from app.portable.store import Profile, Store, hash_password
from app.portable.windows import Activation


def wait_for(check, timeout=16):
    until = time.monotonic() + timeout
    while not check():
        assert time.monotonic() < until, "Controller transition timed out"
        time.sleep(0.1)


def test_activation_notifies_original():
    name = "Local\\DotBridge.Test." + secrets.token_hex(16)
    first = Activation(name)
    second = Activation(name)
    try:
        assert first.primary and not second.primary
        assert first.requested() and not first.requested()
    finally:
        first.close()
        second.close()


def test_unauthorized_during_lock(monkeypatch):
    from test_api import PASSWORD, Desktop, browser, login

    from app.core.config import Settings
    from app.main import create_app

    app = create_app(Settings(password=PASSWORD, port=8765), adapter=Desktop())
    with browser(app) as client:
        login(client)
        bridge = app.state.bridge
        bridge.desktop_available = lambda: False
        assert client.post("/api/control/acquire", json={}).status_code == 503
        assert not bridge.owner


def test_worker_lifecycle(tmp_path):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    first, second = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
    store = Store(tmp_path)
    store.save(Profile(password_hash=hash_password(first), port=port))
    manager = Controller(tmp_path)
    origin = f"http://127.0.0.1:{port}"

    def request(path, password=None, cookie=None):
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=4)
        headers = {"Origin": origin, "Content-Type": "application/json"}
        if cookie:
            headers["Cookie"] = cookie
        try:
            connection.request(
                "POST" if password else "GET",
                "/api/" + path,
                body=json.dumps({"password": password}) if password else None,
                headers=headers,
            )
            r = connection.getresponse()
            return (
                r.status,
                (r.getheader("Set-Cookie") or "").split(";")[0],
                json.loads(r.read()),
            )
        finally:
            connection.close()

    try:
        manager.start()
        wait_for(lambda: manager.snapshot()["running"])
        worker = manager.worker
        assert local_ok(port, worker.key)
        assert not local_ok(port, secrets.token_bytes(32))
        status, cookie, _ = request("login", first)
        assert status == 200 and cookie
        info = request("status", cookie=cookie)[2]
        assert info["portable"] and not info["rtc_enabled"]
        manager.release()
        wait_for(lambda: request("status", cookie=cookie)[0] == 401)
        _, old_cookie, _ = request("login", first)
        manager.save_password(second)
        wait_for(lambda: manager.worker is not worker and manager.up)
        assert request("status", cookie=old_cookie)[0] == 401
        assert request("login", first)[0] == 401
        assert request("login", second)[0] == 200
        old = manager.worker
        old.process.terminate()
        wait_for(lambda: manager.worker is not old and manager.up)
        manager.emergency()
        wait_for(lambda: manager.worker is None)
        assert not store.load().run_service
        assert all(
            first.encode() not in f.read_bytes()
            and second.encode() not in f.read_bytes()
            for f in tmp_path.iterdir()
            if f.is_file()
        )
    finally:
        manager.close()
