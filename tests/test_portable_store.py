"""Only temporary profiles and in-memory task definitions. No task registration."""

import os
import secrets
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.portable import autostart, store
from app.portable.store import Profile, Store, hash_password, verify_password

windows = pytest.mark.skipif(os.name != "nt", reason="Windows APIs")


def test_verifier_randomized_salt_and_invalid_values():
    password = secrets.token_urlsafe(32)
    first, second = hash_password(password), hash_password(password)
    assert first != second and password not in first
    assert verify_password(password, first)
    assert not verify_password(password + "x", first)
    assert not verify_password(password, "")
    assert not verify_password(password, first.replace("600000", "1", 1))
    assert not verify_password(password, second + "$bad")
    for value in ("", "a" * 23, " " * 24, "b" * 257, password + "\n"):
        with pytest.raises(ValueError):
            hash_password(value)


@windows
def test_current_user_roundtrip_and_corruption(tmp_path):
    password = secrets.token_urlsafe(32)
    token = secrets.token_urlsafe(48)
    original = Profile(
        password_hash=hash_password(password),
        token=token,
        hostname="desk.example.org",
        default_mode="smooth",
        minimized=True,
        run_service=True,
        run_tunnel=True,
    )
    data_dir = tmp_path / "个人配置"
    vault = Store(data_dir)
    assert vault.load() == Profile()
    vault.save(original)
    assert list(data_dir.iterdir()) == [vault.path]
    ciphertext = vault.path.read_bytes()
    for secret in (token, password, original.password_hash):
        assert secret not in repr(original)
        assert secret.encode() not in ciphertext
    assert password.encode() not in store._dpapi(ciphertext, protect=False)
    assert Store(data_dir).load() == original
    vault.path.write_bytes(ciphertext[:20])
    with pytest.raises(ValueError):
        vault.load()
    assert vault.path.read_bytes() == ciphertext[:20]


@windows
def test_save_failure_preserves_previous_file(monkeypatch, tmp_path):
    vault = Store(tmp_path)
    vault.save(Profile())
    old = vault.path.read_bytes()
    token = secrets.token_urlsafe(36)

    def interrupt(source, dest):
        assert Path(dest) == vault.path
        assert token.encode() not in Path(source).read_bytes()
        raise OSError("test")

    monkeypatch.setattr(os, "replace", interrupt)
    with pytest.raises(OSError):
        vault.save(Profile(hostname="desk.example.org", token=token))
    assert list(tmp_path.iterdir()) == [vault.path]
    assert vault.path.read_bytes() == old


@windows
def test_explicit_import_is_independent_and_ignores_turn(monkeypatch, tmp_path):
    old = tmp_path / ".env"
    password = secrets.token_urlsafe(32)
    token = secrets.token_urlsafe(48)
    turn = secrets.token_urlsafe(48)
    monkeypatch.setenv("DOTBRIDGE_PASSWORD", secrets.token_urlsafe(32))
    monkeypatch.setenv("DOTBRIDGE_PORT", "9999")
    old.write_text(
        f"DOTBRIDGE_PASSWORD={password}\nDOTBRIDGE_CF_TUNNEL_TOKEN={token}\n"
        f"DOTBRIDGE_CF_TURN_KEY_API_TOKEN={turn}\n"
        "DOTBRIDGE_CF_HOSTNAME=Desk.example.org\nDOTBRIDGE_PORT=18999\n",
        encoding="utf-8-sig",
    )
    previous = old.read_bytes()
    destination = tmp_path / "user"
    vault = Store(destination)
    profile = vault.import_env(old)
    assert not vault.path.exists()
    assert profile.port == 18999 and profile.token == token
    assert profile.hostname == "desk.example.org"
    assert not profile.run_service and not profile.run_tunnel
    vault.save(profile)
    assert old.read_bytes() == previous
    assert turn.encode() not in store._dpapi(vault.path.read_bytes(), protect=False)
    old.rename(tmp_path / "old")
    assert verify_password(password, Store(destination).load().password_hash)


@pytest.mark.parametrize(
    "changes",
    [
        {"port": True},
        {"port": 80},
        {"port": 65536},
        {"autostart": "no"},
        {"run_tunnel": 1},
        {"default_mode": "auto"},
        {"password_hash": "not-a-hash"},
        {"hostname": "desk.example.org"},
        {"token": "unpaired"},
        {"hostname": "https://desk.example.org", "token": "x"},
        {"hostname": "desk.example.org", "token": "invalid value"},
    ],
)
def test_reject_invalid_settings_before_writing(tmp_path, changes):
    vault = Store(tmp_path)
    with pytest.raises(ValueError):
        vault.save(replace(Profile(), **changes))
    assert not vault.path.exists()


@windows
def test_scheduler_definition_and_relocation_without_registering(monkeypatch, tmp_path):
    sid = autostart._user_sid()
    assert sid.startswith("S-1-")
    first = tmp_path / "x & 路径" / "DotBridge.exe"
    first.parent.mkdir()
    first.touch()
    second = tmp_path / "DotBridge.exe"
    second.touch()

    # Only NewTask(0) is called on the real service. The fake folder handles
    # all queries and changes, so these tests cannot modify real tasks.
    with autostart._scheduler() as (service, _):

        class Folder:
            entry = None

            def GetTask(self, name):
                import comtypes

                if self.entry is None:
                    raise comtypes.COMError(-2147024894, "missing", None)
                return self.entry

            def DeleteTask(self, name, flags):
                assert sid in name and self.entry
                self.entry = None

            def RegisterTask(self, name, xml, flags, user, pwd, logon):
                assert sid in name and user == sid and pwd is None
                assert flags == (2 if self.entry is None else 4)
                assert logon == 3
                task = service.NewTask(0)
                task.XmlText = xml
                # COM getters can resolve account names in place of SIDs.
                assert xml.count(f"<UserId>{sid}</UserId>") == 2
                assert task.Settings.RestartCount == 3
                assert task.Settings.ExecutionTimeLimit == "PT0S"
                assert not task.Settings.DisallowStartIfOnBatteries
                self.entry = SimpleNamespace(Definition=task, Enabled=True)

        folder = Folder()
        monkeypatch.setattr(
            autostart, "_scheduler", lambda: nullcontext((service, folder))
        )
        assert not autostart.is_enabled(first)
        autostart.set_autostart(True, first)
        assert autostart.is_enabled(first)
        autostart.set_autostart(True, second)
        assert not autostart.is_enabled(first)
        assert autostart.is_enabled(second)
        autostart.set_autostart(False, second)
        assert not autostart.is_enabled(second)
