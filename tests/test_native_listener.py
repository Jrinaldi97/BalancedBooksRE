"""Native clients share a service without replaying a submitted mutation."""

import asyncio
import http.client
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from mcp.server.fastmcp.exceptions import ToolError
from app import __version__
from app.portfolio import mcp_server
import balancedbooks_launcher as native


class Probe:
    port = 41055
    host = "127.0.0.1"

    def __init__(self, *args, **kwargs):
        self.calls = []
        self.sock = object()
        self.instance = "1" * 32
        self.fail_once = False

    def request(self, method, target, **kwargs):
        self.calls.append((method, target, kwargs))
        if self.fail_once:
            self.fail_once = False
            raise ConnectionRefusedError()
        if method == "POST":
            raise http.client.RemoteDisconnected()

    def getresponse(self):
        data = dict(native_listener=self.instance, status="ok", version=__version__)
        nonce = self.calls[-1][2]["headers"]["X-BBRE-Challenge"]
        data["native_proof"] = native._listener_proof(self.secret, self.tag, nonce)
        return SimpleNamespace(status=200, read=lambda count: json.dumps(data).encode())

    def close(self):
        pass


def _fixture(tmp_path):
    listener = native.NativeListener(tmp_path, "portfolio.db", Probe.port)
    probe = Probe()
    receipt = native._receipt(listener.credential, probe.port)
    probe.secret = b"z" * 32
    probe.tag = native._instance_tag(listener.credential, probe.instance)
    native._atomic_create(receipt, probe.secret.hex())
    return listener, probe


def test_native_liveness_is_specific_to_book_and_instance(tmp_path):
    listener, probe = _fixture(tmp_path)
    native._verify_listener(probe, listener.credential)
    assert not probe.auto_open
    other = tmp_path / "copy" / listener.credential.name
    other.parent.mkdir()
    native._atomic_create(
        native._receipt(other, probe.port),
        native._receipt(listener.credential, probe.port).read_text(),
    )
    with pytest.raises(RuntimeError):
        native._verify_listener(probe, other)
    probe.instance = "2" * 32
    with pytest.raises(RuntimeError):
        native._verify_listener(probe, listener.credential)
    assert all(
        c[1] == "/health" and set(c[2]["headers"]) == {"X-BBRE-Challenge"}
        for c in probe.calls
    )


def test_lost_owner_reconnects_before_mutation_but_never_replays_it(
    tmp_path, monkeypatch
):
    listener, probe = _fixture(tmp_path)
    probe.fail_once = True
    elections = []
    monkeypatch.setattr(listener, "ensure", lambda: elections.append(True))
    monkeypatch.setattr(mcp_server, "native_preflight", listener.connect)
    monkeypatch.setattr(
        mcp_server,
        "configuration",
        lambda: (f"http://127.0.0.1:{probe.port}", "synthetic"),
    )
    monkeypatch.setattr(http.client, "HTTPConnection", lambda *args, **kwargs: probe)
    with pytest.raises(ToolError, match="unknown_outcome"):
        asyncio.run(
            mcp_server.request("POST", "/commands", body={"key": "repeat-only-the-key"})
        )
    assert elections == [True]
    assert [r[0] for r in probe.calls] == ["GET", "GET", "POST"]


def test_old_stdio_process_cannot_restart_after_an_upgrade(tmp_path, monkeypatch):
    listener, probe = _fixture(tmp_path)
    monkeypatch.setattr(native, "_binary_revision", lambda: (1, 2, 3, 4))
    monkeypatch.setattr(mcp_server, "native_preflight", listener.connect)
    monkeypatch.setattr(
        mcp_server,
        "configuration",
        lambda: (f"http://127.0.0.1:{probe.port}", "synthetic"),
    )
    monkeypatch.setattr(http.client, "HTTPConnection", lambda *args, **kwargs: probe)
    with pytest.raises(ToolError, match="not_sent"):
        asyncio.run(mcp_server.request("POST", "/commands", body={"key": "unknown"}))
    assert not probe.calls


def test_foreign_port_never_receives_a_bearer_token(tmp_path, monkeypatch):
    listener, probe = _fixture(tmp_path)
    Path(listener.credential).write_text("synthetic")
    monkeypatch.setattr(http.client, "HTTPConnection", lambda *args, **kwargs: probe)
    probe.instance = "b" * 32
    assert not native.matching_server(probe.port, listener.credential)
    assert len(probe.calls) == 1
    assert probe.calls[0][:2] == ("GET", "/health")
    assert set(probe.calls[0][2]["headers"]) == {"X-BBRE-Challenge"}


def test_old_health_response_is_insufficient_for_a_fresh_request(tmp_path, monkeypatch):
    listener, probe = _fixture(tmp_path)
    native._verify_listener(probe, listener.credential)
    earlier = probe.getresponse()
    monkeypatch.setattr(probe, "getresponse", lambda: earlier)
    with pytest.raises(RuntimeError):
        native._verify_listener(probe, listener.credential)
    assert probe.calls[0][2] != probe.calls[1][2]


def test_receipt_is_owner_only_and_never_followed_through_a_link(tmp_path):
    listener, probe = _fixture(tmp_path)
    marker = native._receipt(listener.credential, probe.port)
    marker.chmod(0o644)
    with pytest.raises(RuntimeError):
        native._verify_listener(probe, listener.credential)
    marker.chmod(0o600)
    saved = tmp_path / "marker"
    marker.rename(saved)
    marker.symlink_to(saved)
    with pytest.raises(RuntimeError):
        native._verify_listener(probe, listener.credential)
