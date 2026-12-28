"""Exercise the GUI supervisor with a deterministic clock and no real sockets or processes."""

import math
import secrets
from dataclasses import replace
from io import BytesIO
from types import SimpleNamespace

import pytest

from app.portable import controller as manager
from app.portable import service
from app.portable.store import Profile, Store, hash_password, verify_password


class Process:
    def __init__(self):
        self.closed = False
        self.crashed = False

    def alive(self):
        return not (self.closed or self.crashed)

    def close(self):
        self.closed = True


class Worker(Process):
    def __init__(self, profile, started):
        super().__init__()
        self.port = profile.port
        self.origin = "https://" + profile.hostname
        self.key = secrets.token_bytes(32)
        self.started = started
        self.words = [0] * 8
        self.words[service.RUN] = self.words[service.DESKTOP] = 1

    def disable(self):
        self.words[service.RUN] = self.words[service.REMOTE] = 0

    def close(self):
        self.disable()
        super().close()

    def release(self):
        self.words[service.RELEASE] += 1


@pytest.fixture(scope="module")
def configured():
    return Profile(
        password_hash=hash_password(secrets.token_urlsafe(32)),
        hostname="desktop.example.org",
        token=secrets.token_urlsafe(32),
    )


@pytest.fixture
def rig(monkeypatch, tmp_path, configured):
    # Advance one _tick at a time. No sleep, GUI, task registration or network.
    state = SimpleNamespace(
        now=100,
        workers=[],
        connectors=[],
        probes=[],
        local=True,
        preflight="offline",
        public="online",
    )

    def start(profile):
        worker = Worker(profile, state.now)
        state.workers.append(worker)
        return worker

    def connector(token):
        assert token == configured.token
        child = Process()
        state.connectors.append(child)
        return child

    def local(port, key):
        assert port == configured.port and key == state.workers[-1].key
        state.probes.append("local")
        return state.local

    def public(origin, key=None):
        assert origin == "https://" + configured.hostname
        if key is None:
            state.probes.append("preflight")
            return state.preflight
        assert key == state.workers[-1].key
        state.probes.append("public")
        return state.public

    def probe(self, function, *args):
        self.pending = [function(*args)]

    monkeypatch.setattr(manager, "Service", start)
    monkeypatch.setattr(manager, "time", SimpleNamespace(monotonic=lambda: state.now))
    monkeypatch.setattr(manager.network, "Connector", connector)
    monkeypatch.setattr(manager.network, "local_ok", local)
    monkeypatch.setattr(manager.network, "check_public", public)
    monkeypatch.setattr(manager.Controller, "_watch", lambda self: None)
    monkeypatch.setattr(manager.Controller, "_probe", probe)
    Store(tmp_path).save(configured)
    state.c = manager.Controller(tmp_path)
    state.c.start()
    state.c._tick()
    try:
        yield state
    finally:
        state.c._drop_service()
        state.c.close()


def connect(rig):
    c = rig.c
    worker = c.worker
    c._tick()
    assert not rig.probes  # Worker spawned, not yet listening.
    worker.words[service.READY] = 1
    c._tick()
    assert rig.probes == ["local"] and not c.up
    c._tick()
    assert c.up and rig.probes[-1] == "preflight" and not rig.connectors
    c._tick()
    assert len(rig.connectors) == 1 and not c.snapshot()["online"]
    rig.now += 3
    c._tick()
    assert rig.probes[-1] == "public" and not worker.words[service.REMOTE]
    c._tick()
    assert c.snapshot()["online"]
    return worker


def test_verified_online_then_lease_and_lock_state(rig):
    worker = connect(rig)
    worker.words[service.LEASE] = 1
    assert rig.c.snapshot()["control"] == "已占用"
    worker.words[service.DESKTOP] = 0
    assert rig.c.snapshot()["control"] == "桌面不可用"
    rig.c.release()
    assert worker.words[service.RELEASE] == 1
    assert rig.c.profile.token not in rig.c.logs()
    assert rig.c.profile.password_hash not in rig.c.logs()


def test_bad_local_health_prevents_even_a_public_probe(rig):
    rig.local = False
    rig.c.worker.words[service.READY] = 1
    rig.c._tick()
    rig.c._tick()
    assert rig.workers[0].closed and not rig.c.up
    assert rig.probes == ["local"] and not rig.connectors


@pytest.mark.parametrize("status", ["conflict", "unknown", "denied", None])
def test_ambiguous_or_other_public_origin_never_attaches(rig, status):
    rig.preflight = status
    rig.c.worker.words[service.READY] = 1
    for _ in range(12):
        rig.c._tick()
        rig.now += 10
    assert not rig.connectors
    assert rig.c.snapshot()["running"] and not rig.c.snapshot()["online"]
    if status == "conflict":
        assert rig.probes.count("preflight") == 1


def test_failed_identity_revokes_remote_before_retry(rig):
    worker = connect(rig)
    worker.words[service.LEASE] = 1
    rig.public = "unknown"
    rig.now += 31
    rig.c._tick()
    rig.c._tick()
    assert not worker.words[service.REMOTE] and worker.words[service.RELEASE]
    assert not rig.c.snapshot()["online"]
    # Even an existing connector must be closed on another desk's proof.
    rig.public = "conflict"
    rig.now += 10
    rig.c._tick()
    rig.c._tick()
    assert rig.connectors[0].closed and rig.c.up
    assert math.isinf(rig.c.after["tunnel"])


def test_password_rotation_and_stale_probe(rig):
    old = connect(rig)
    rig.now += 31
    rig.c._tick()
    assert rig.c.pending == ["online"]
    stale = rig.c.pending
    stale.clear()
    password = secrets.token_urlsafe(36)
    rig.c.save_password(password)
    assert not old.words[service.RUN] and not old.words[service.REMOTE]
    assert verify_password(password, rig.c.store.load().password_hash)
    rig.c._tick()
    assert old.closed and rig.connectors[0].closed
    assert rig.c.worker is not old
    assert rig.c.worker.key != old.key
    stale.append("online")
    rig.c._tick()
    assert rig.c.pending is None and not rig.c.snapshot()["online"]
    assert password not in rig.c.logs()


@pytest.mark.parametrize("action", ["stop", "emergency"])
def test_intentional_stop_persists_even_with_recovery_enabled(rig, action):
    worker = connect(rig)
    getattr(rig.c, action)()
    assert not worker.words[service.RUN] and not worker.words[service.REMOTE]
    rig.c._tick()
    rig.now += 3600
    rig.c._tick()
    assert rig.c.worker is None and rig.c.connector is None
    assert len(rig.workers) == len(rig.connectors) == 1
    saved = rig.c.store.load()
    assert not saved.run_service and not saved.run_tunnel


@pytest.mark.parametrize("exception", [ValueError, OSError])
def test_emergency_fails_closed_if_profile_write_fails(rig, monkeypatch, exception):
    def fail(_):
        raise exception

    worker = connect(rig)
    monkeypatch.setattr(rig.c.store, "save", fail)
    rig.c.emergency()
    rig.c._tick()
    rig.now += 300
    rig.c._tick()
    assert worker.closed and rig.c.worker is None
    assert len(rig.workers) == 1


def test_stop_only_tunnel_keeps_loopback_but_revokes_access(rig):
    worker = connect(rig)
    rig.c.stop_tunnel()
    assert not worker.words[service.REMOTE]
    assert worker.words[service.RELEASE]
    rig.c._tick()
    rig.now += 100
    rig.c._tick()
    assert rig.c.up and rig.c.worker is worker
    assert rig.connectors[0].closed and len(rig.connectors) == 1
    assert not rig.c.store.load().run_tunnel


def test_worker_crash_backoff_is_bounded_then_requires_manual_retry(rig):
    for delay in (1, 2, 4, 8, 16):
        rig.c.worker.crashed = True
        rig.c._tick()
        assert rig.c.after["service"] == rig.now + delay
        rig.now += delay - 0.25
        rig.c._tick()
        assert rig.c.worker is None
        rig.now += 0.25
        rig.c._tick()
    rig.c.worker.crashed = True
    rig.c._tick()
    rig.now += 3600
    rig.c._tick()
    assert rig.c.worker is None and len(rig.workers) == 6
    rig.c.restart()
    rig.c._tick()
    assert rig.c.worker is not None and not rig.c.worker.words[service.REMOTE]


def test_port_collision_is_permanent_not_an_invitation_to_terminate(rig):
    rig.c.worker.crashed = True
    rig.c.worker.words[service.ERROR] = 1
    rig.c._tick()
    rig.now += 600
    rig.c._tick()
    assert len(rig.workers) == 1 and not rig.probes
    assert math.isinf(rig.c.after["service"])


def test_disabled_recovery_does_not_respawn_failed_connector(rig):
    worker = connect(rig)
    rig.c.profile = replace(rig.c.profile, recover=False)
    rig.c.connector.crashed = True
    rig.c._tick()
    rig.now += 3600
    rig.c._tick()
    assert not worker.words[service.REMOTE] and worker.words[service.RELEASE]
    assert not rig.c.connector and len(rig.connectors) == 1
    assert rig.c.up


def test_invalid_password_input_never_replaces_active_profile(rig, tmp_path):
    worker = connect(rig)
    old = rig.c.store.load()
    invalid = secrets.token_urlsafe(32) + "\ud800"
    assert not verify_password(invalid, old.password_hash)
    with pytest.raises(ValueError):
        rig.c.save_password(invalid)
    legacy = tmp_path / "invalid.env"
    legacy.write_bytes(b"DOTBRIDGE_PASSWORD=" + secrets.token_bytes(32) + b"\xff")
    with pytest.raises(ValueError):
        rig.c.import_env(legacy)
    assert rig.c.profile == old == rig.c.store.load()
    assert worker.words[service.RUN] and worker.words[service.REMOTE]


def test_service_checks_child_heartbeat(monkeypatch):
    clock = SimpleNamespace(now=1)
    monkeypatch.setattr(service, "time", SimpleNamespace(monotonic=lambda: clock.now))
    child = service.Service.__new__(service.Service)
    child.process = SimpleNamespace(is_alive=lambda: True)
    child.words = [0] * 8
    child.last_tick = child.tick = 0
    child.words[service.TICK] = 1
    assert child.alive()
    clock.now += 29
    assert child.alive()
    clock.now += 2
    assert not child.alive()


def test_probe_must_match_current_worker_and_fresh_nonce(monkeypatch):
    key = secrets.token_bytes(32)
    origin = "https://desktop.example.org"
    requests = []

    def respond(request, timeout):
        assert request.full_url.startswith(origin + service.PROBE)
        nonce = request.full_url.rsplit("/", 1)[1]
        assert nonce not in requests
        requests.append(nonce)
        signature = service.proof(key, requests[0]).encode()
        return Reply(signature)

    class Reply(BytesIO):
        status = 200

    monkeypatch.setattr(
        manager.network.urllib.request,
        "build_opener",
        lambda *_: SimpleNamespace(open=respond),
    )
    assert manager.network.check_public(origin, key) == "online"
    assert manager.network.check_public(origin, key) == "conflict"
    requests.clear()
    assert manager.network.check_public(origin, secrets.token_bytes(32)) == "conflict"
