"""Control lease presets and upgrades using disposable settings and no real input."""

import json
import secrets
from dataclasses import asdict, replace

import pytest
from test_api import PASSWORD, Desktop, browser, login

from app.core.config import Settings
from app.main import create_app
from app.portable.store import (
    Profile,
    Store,
    _dpapi,
    hash_password,
    verify_password,
)


def test_legacy_v64_ciphertext_reused_without_rewriting(tmp_path):
    profile = Profile(
        password_hash=hash_password(PASSWORD),
        hostname="desk.example.org",
        token=secrets.token_urlsafe(48),
        port=18865,
        default_mode="smooth",
        minimized=True,
        autostart=True,
        run_service=True,
        run_tunnel=True,
        recover=False,
    )
    original = asdict(profile)
    del original["lease_ttl"]
    record = json.dumps({"version": 1, "profile": original}).encode()
    vault = Store(tmp_path)
    ciphertext = _dpapi(record, protect=True)
    vault.path.write_bytes(ciphertext)
    loaded = vault.load()
    assert loaded == profile and loaded.lease_ttl == 300
    assert verify_password(PASSWORD, loaded.password_hash)
    assert vault.path.read_bytes() == ciphertext
    vault.save(replace(loaded, lease_ttl=1800))
    assert Store(tmp_path).load() == replace(profile, lease_ttl=1800)
    saved = vault.path.read_bytes()
    assert profile.token.encode() not in saved
    # The unpatched executable only reads version and profile. Its dataclass
    # rejects extra keyword arguments, so the profile keys must not change.
    record = json.loads(_dpapi(saved, protect=False))
    assert record["version"] == 1 and record["profile"] == original
    assert record["lease_ttl"] == 1800


@pytest.mark.parametrize("seconds", [90, 300, 600, 1800])
def test_presets_and_expiry(seconds, tmp_path):
    vault = Store(tmp_path)
    vault.save(Profile(lease_ttl=seconds))
    assert vault.load().lease_ttl == seconds
    desktop = Desktop()
    settings = Settings(password=PASSWORD, port=8765, lease_ttl=seconds)
    app = create_app(settings, adapter=desktop, clock=lambda: desktop.now)
    with browser(app) as tab:
        login(tab)
        control = tab.post("/api/control/acquire", json={}).raise_for_status().json()
        assert control == {"state": "mine", "seconds": seconds}
        desktop.now += seconds - 1
        assert tab.get("/api/status").json()["control"]["seconds"] == 1
        desktop.now += 1
        assert tab.get("/api/status").json()["control"]["state"] == "free"


def test_default_and_bounds(tmp_path):
    assert Settings(password=PASSWORD).lease_ttl == Profile().lease_ttl == 300
    with pytest.raises(ValueError):
        Settings(password=PASSWORD, lease_ttl=1801)
    with pytest.raises(ValueError):
        Settings(password=PASSWORD, lease_ttl=600, session_ttl=300)
    with pytest.raises(ValueError):
        Settings(password=PASSWORD, frame_ttl=301, lease_ttl=1800)
    for value in (True, 900, 300.0, "300"):
        with pytest.raises(ValueError):
            Store(tmp_path).save(Profile(lease_ttl=value))


@pytest.mark.parametrize(
    "ttl,expect", [("", 300), ("90", 90), ("600", 600), ("120", 90)]
)
def test_import_legacy_ttl(tmp_path, ttl, expect):
    legacy = tmp_path / "prior.env"
    legacy.write_text(f"DOTBRIDGE_PASSWORD={PASSWORD}\nDOTBRIDGE_LEASE_TTL={ttl}\n")
    imported = Store(tmp_path).import_env(legacy)
    assert imported.lease_ttl == expect
    assert verify_password(PASSWORD, imported.password_hash)
