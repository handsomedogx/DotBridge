"""All connector processes in these tests are local Python stubs with no network I/O."""

import subprocess
import sys
from http.client import HTTPConnection
from io import BytesIO
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from app import tunnel

ORIGIN = "https://little-blue-bean-5.trycloudflare.com"
REGISTER = "INF Registered tunnel connection connIndex=0"
PIN = "INF | Authentication: One-Time PIN (using Cloudflare Access) |"
EMAIL = "bean+test@example.org"


@pytest.fixture
def stub(monkeypatch, tmp_path):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(tunnel.shutil, "which", lambda name: "fake-connector.exe")
    popen = subprocess.Popen
    state = {"lines": [], "children": []}

    def start(command, **options):
        state.update(command=command, options=options)
        program = (
            "import sys, time\n"
            "print('hidden log output', flush=True)\n"
            f"for line in {state['lines']!r}: print(line, file=sys.stderr, flush=True)\n"
            "time.sleep(5)\n"
        )
        child = popen([sys.executable, "-I", "-c", program], **options)
        state["children"].append(child)
        return child

    monkeypatch.setattr(tunnel.subprocess, "Popen", start)
    yield state
    for child in state["children"]:
        assert child.poll() is not None
        assert child.stdout.closed


@pytest.mark.parametrize("email", [None, EMAIL])
def test_tunnel_protection_and_cleanup(stub, monkeypatch, capsys, email):
    monkeypatch.setenv("TUNNEL_TOKEN", "private")
    monkeypatch.setenv("DOTBRIDGE_PASSWORD", "private")
    stub["lines"] = [f"INF | {ORIGIN}  |", PIN if email else "", REGISTER]
    with tunnel.quick_tunnel(8765, email) as url:
        assert url == ORIGIN
        assert stub["children"][0].poll() is None
        args = stub["command"]
        assert args[args.index("--url") + 1] == "http://127.0.0.1:8765"
        if email:
            assert args[args.index("--allowed-mail") + 1] == email
        else:
            assert "--allowed-mail" not in args
        assert not {"TUNNEL_TOKEN", "DOTBRIDGE_PASSWORD"}.intersection(
            stub["options"]["env"]
        )
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize(
    "banner",
    [
        ORIGIN + ".example.org",
        ORIGIN + ":1234",
        ORIGIN + "/?private",
        ORIGIN.replace("https:", "http:"),
    ],
)
def test_reject_unexpected_origins(stub, banner):
    stub["lines"] = [banner, REGISTER]
    with (
        pytest.raises(RuntimeError, match="Quick Tunnel failed"),
        tunnel.quick_tunnel(8765, None),
    ):
        pytest.fail("unexpected origin")


def test_fail_closed_when_pin_missing(stub):
    stub["lines"] = [ORIGIN, REGISTER]
    with (
        pytest.raises(RuntimeError, match="Quick Tunnel failed"),
        tunnel.quick_tunnel(8765, EMAIL),
    ):
        pytest.fail("missing OTP")


def test_start_timeout_terminates_child(stub, monkeypatch):
    monkeypatch.setattr(tunnel, "_TIMEOUT", 0.05)
    with (
        pytest.raises(RuntimeError, match="timed out"),
        tunnel.quick_tunnel(8765, None),
    ):
        pytest.fail("not registered")


@pytest.mark.parametrize(
    "email", ["*@example.com", "", "one@example.com,two@example.com"]
)
def test_invalid_email_never_starts_connector(stub, email):
    with pytest.raises(ValueError), tunnel.quick_tunnel(8765, email):
        pytest.fail("invalid email")
    assert not stub["children"]


def test_existing_config_untouched(stub, tmp_path):
    config = tmp_path / ".cloudflared" / "config.yml"
    config.parent.mkdir()
    config.write_text("existing", encoding="utf-8")
    with (
        pytest.raises(RuntimeError, match="Existing cloudflared"),
        tunnel.quick_tunnel(8765, None),
    ):
        pytest.fail("inherited configuration")
    assert not stub["children"]
    assert config.read_text(encoding="utf-8") == "existing"


def test_server_error_stops_tunnel(stub):
    stub["lines"] = [ORIGIN, REGISTER]
    with pytest.raises(ConnectionError), tunnel.quick_tunnel(8765, None):
        raise ConnectionError("server failed")


def test_registration_only_posts_to_cloudflare(monkeypatch):
    calls = []

    def respond(request, timeout):
        calls.append((request.full_url, request.data))
        answer = BytesIO(b"{}")
        answer.status = 200
        return answer

    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
    monkeypatch.setattr(tunnel, "urlopen", respond)
    with tunnel._registration() as args:
        url = urlsplit(args[1])
        assert url.hostname == "127.0.0.1"
        with_connection = HTTPConnection(url.hostname, url.port, timeout=3)
        try:
            with_connection.request("POST", "/tunnel", b"{}")
            assert with_connection.getresponse().status == 400
            with_connection.request("POST", url.path + "/tunnel", b"{}")
            assert with_connection.getresponse().status == 200
        finally:
            with_connection.close()
    assert calls == [("https://api.trycloudflare.com/tunnel", b"{}")]
    monkeypatch.delenv("HTTPS_PROXY")
    with tunnel._registration() as args:
        assert not args
