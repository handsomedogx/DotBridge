"""Exercise the GUI with a disposable controller. No tray, credentials or network."""

import tkinter as tk
from unittest.mock import Mock

import pytest

from app.portable import ui


@pytest.fixture(scope="module")
def interpreter():
    root = tk.Tk()
    root.withdraw()
    yield root
    root.destroy()


@pytest.fixture
def window(monkeypatch, interpreter):
    root = tk.Toplevel(interpreter)
    root.withdraw()
    fake = Mock()
    fake.snapshot.return_value = {
        "device": "Client-1",
        "session": "1 · 可控制",
        "resolution": "1920 × 1080",
        "uptime": "00:00:27",
        "port": 8765,
        "service": "已启动",
        "running": True,
        "tunnel": "尚未连接",
        "online": False,
        "tunnel_active": False,
        "hostname": "desk.example.org",
        "has_token": True,
        "has_password": True,
        "control": "空闲",
        "autostart": False,
        "minimized": False,
        "recover": True,
        "default_mode": "ai",
        "lease_ttl": 300,
        "message": "已就绪",
    }
    monkeypatch.setattr(ui.Window, "_tray", lambda self: None)
    monkeypatch.setattr(ui.Window, "show", lambda self: None)
    view = ui.Window(root, fake)
    root.update_idletasks()
    try:
        yield view
    finally:
        view.close()


def test_new_password_is_confirmed_and_never_read_back(window, monkeypatch):
    assert not window.token.get() and not window.password.get()
    window.generate()
    password = window.password.get()
    assert len(password) >= 24 and window.password["show"]
    window.toggle()
    assert not window.password["show"]
    copy = Mock()
    monkeypatch.setattr(window.root, "clipboard_clear", Mock())
    monkeypatch.setattr(window.root, "clipboard_append", copy)
    window.copy()
    copy.assert_called_once_with(password)
    monkeypatch.setattr(ui.messagebox, "askokcancel", Mock(side_effect=[False, True]))
    window.save_password()
    window.controller.save_password.assert_not_called()
    window.save_password()
    window.controller.save_password.assert_called_once_with(password)
    assert window.password["show"] and not window.password.get()


def test_tunnel_and_bitrate(window, monkeypatch):
    launch = Mock()
    monkeypatch.setattr(ui.webbrowser, "open", launch)
    window.open_public()
    launch.assert_not_called()
    window.save_tunnel()
    window.controller.save_tunnel.assert_called_once_with("desk.example.org", "")
    window.token.insert(0, "new")
    window.save_tunnel()
    assert not window.token.get()
    state = dict(window.status, online=True, tunnel_active=True)
    window.controller.snapshot.return_value = state
    window._render(state)
    window.hostname.delete(0, "end")
    window.hostname.insert(0, "unsaved.example.org")
    window.open_public()
    launch.assert_called_once_with("https://desk.example.org")
    window.mode.set("balanced")
    assert window.lease_ttl.get() == 300
    window.lease_ttl.set(600)
    window.flags["minimized"].set(True)
    window.save_settings()
    window.controller.save_settings.assert_called_once_with(
        False, True, True, "balanced", 600
    )


def test_import_requires_consent_and_clears_edits(window, monkeypatch):
    monkeypatch.setattr(
        ui.filedialog, "askopenfilename", Mock(return_value="prior.env")
    )
    monkeypatch.setattr(ui.messagebox, "askokcancel", Mock(side_effect=[False, True]))
    window.generate()
    window.token.insert(0, "unsaved")
    window.import_env()
    window.controller.import_env.assert_not_called()
    window.import_env()
    window.controller.import_env.assert_called_once_with("prior.env")
    assert not window.token.get() and not window.password.get()


def test_hide_is_not_exit_and_exit_is_idempotent(window):
    window.tray_ready = True
    window.tray = Mock()
    window.hide()
    window.tray.stop.assert_not_called()
    window.controller.close.assert_not_called()
    window.close()
    window.close()
    window.tray.stop.assert_called_once()
    window.controller.close.assert_called_once()
