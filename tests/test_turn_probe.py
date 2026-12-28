"""No real configuration reads, DNS, sockets, TLS or TURN allocations."""

import asyncio
import json
import socket
import ssl
from unittest.mock import AsyncMock, Mock

import pytest
from aioice import stun

from app.core.config import Settings
from tools.turn import probe

HOST = "relay.example.invalid"


@pytest.fixture
def lab(monkeypatch):
    settings = Settings(
        "test" * 8,
        turn_user="fixture-user",
        turn_credential="fixture-secret",
        turn_url=f"turn:{HOST}:3478",
        turn_tcp_url=f"turn:{HOST}:443?transport=tcp",
        turn_tls_url=f"turns:{HOST}:443?transport=tcp",
    )
    monkeypatch.setattr(Settings, "load", lambda: settings)
    writer = Mock(start_tls=AsyncMock(), wait_closed=AsyncMock())
    writer.get_extra_info.return_value = ("127.0.0.1", 9)
    dial = AsyncMock(return_value=(None, writer))
    monkeypatch.setattr(asyncio, "open_connection", dial)

    endpoint = Mock()
    endpoint.get_extra_info.return_value = ("8.8.8.8", 8)

    def allocate(factory, **_kwargs):
        receiver = factory()
        endpoint.close.side_effect = lambda: asyncio.get_running_loop().call_soon(
            receiver.connection_lost, None
        )
        return endpoint, receiver

    allocation = AsyncMock(side_effect=allocate)
    monkeypatch.setattr(probe.turn, "create_turn_endpoint", allocation)
    return dial, writer, allocation, endpoint


def check_redaction(result):
    text = json.dumps(result)
    for private in [HOST, "8.8.8.8", "127.0.0.1", "fixture-user", "fixture-secret"]:
        assert private not in text


@pytest.mark.parametrize("mode", ["udp", "tcp", "tls"])
def test_one_allocation_and_close(lab, mode):
    dial, writer, allocation, endpoint = lab
    result = asyncio.run(probe.probe(mode))
    check_redaction(result)
    assert result["ok"]
    assert result["steps"][-2]["public"] is True
    assert result["steps"][-1]["stage"] == "transport_close"
    allocation.assert_awaited_once()
    endpoint.close.assert_called_once()
    args = allocation.await_args.kwargs
    assert args == {
        "server_addr": (HOST, 3478 if mode == "udp" else 443),
        "username": "fixture-user",
        "password": "fixture-secret",
        "lifetime": 60,
        "transport": "udp" if mode == "udp" else "tcp",
        "ssl": mode == "tls",
    }
    if mode == "udp":
        dial.assert_not_awaited()
    else:
        dial.assert_awaited_once_with(HOST, 443)
        assert result["steps"][1]["public"] is False
        writer.close.assert_called_once()
    if mode == "tls":
        args = writer.start_tls.await_args
        assert args.kwargs == {"server_hostname": HOST}
        assert args.args[0].check_hostname
        assert args.args[0].verify_mode == ssl.CERT_REQUIRED
    else:
        writer.start_tls.assert_not_awaited()


def test_tls_failure_never_falls_back(lab):
    _, writer, allocation, _ = lab
    error = ssl.SSLCertVerificationError(HOST)
    error.verify_code = 62
    writer.start_tls.side_effect = error
    result = asyncio.run(probe.probe("tls"))
    check_redaction(result)
    assert (
        not result["ok"] and result["error"] == "certificate" and result["code"] == 62
    )
    assert result["steps"][-1]["stage"] == "tls"
    writer.close.assert_called_once()
    allocation.assert_not_awaited()


@pytest.mark.parametrize(
    "error, category, code",
    [
        (socket.gaierror(11001, HOST), "dns", 11001),
        (TimeoutError(HOST), "timeout", None),
        (ConnectionRefusedError(10061, HOST), "refused", 10061),
        (ValueError(HOST), "invalid_configuration_or_response", None),
    ],
)
def test_connection_error_redacted(lab, error, category, code):
    dial, _, allocation, _ = lab
    dial.side_effect = error
    result = asyncio.run(probe.probe("tcp"))
    check_redaction(result)
    assert not result["ok"] and result["error"] == category and result["code"] == code
    allocation.assert_not_awaited()


def test_turn_error_in_cli(lab, monkeypatch, capsys):
    _, _, allocation, _ = lab
    response = stun.Message(stun.Method.ALLOCATE, stun.Class.ERROR)
    response.attributes["ERROR-CODE"] = (486, f"{HOST} fixture-user fixture-secret")
    allocation.side_effect = stun.TransactionFailed(response)
    monkeypatch.setattr(probe.sys, "argv", ["probe", "udp"])
    monkeypatch.setattr(probe.logging, "disable", Mock())
    assert probe.main() == 1
    out = capsys.readouterr()
    assert not out.err
    result = json.loads(out.out)
    check_redaction(result)
    assert result["error"] == "turn_rejected" and result["code"] == 486
    assert result["steps"][-1]["stage"] == "turn_allocate"


def test_reject_extra_arguments(lab, monkeypatch, capsys):
    monkeypatch.setattr(probe.sys, "argv", ["probe", "udp", HOST])
    monkeypatch.setattr(probe.logging, "disable", Mock())
    assert probe.main() == 1
    result = json.loads(capsys.readouterr().out)
    check_redaction(result)
    assert result["error"] == "protocol_required"
    lab[2].assert_not_awaited()
