"""Exercise the SDK boundary, including what actually reaches Codex over stdio."""

import asyncio
from contextlib import ExitStack
from concurrent.futures import Future
import http.client
import json
import os
from pathlib import Path
import socket
import stat
import sys
import threading
from types import SimpleNamespace

import pytest

from app.portfolio import mcp_server as adapter
import balancedbooks_launcher as native


def _call(name, arguments):
    return asyncio.run(adapter.mcp.call_tool(name, arguments))


def _failure(result):
    assert result.isError
    assert result.structuredContent == json.loads(result.content[0].text)
    assert result.structuredContent["ok"] is False
    return result.structuredContent


def test_sdk_compact_text_preserves_exact_data_and_legacy_lists(monkeypatch):
    payload = {
        "observation": {"id": 12, "cents": -(2**60), "note": "line 1\n高  café"},
        "rows": [True, None, "00123", {"proof": " " * 5}],
    }

    async def read(method, path, params):
        assert (method, path) == ("GET", "/observation-states")
        assert params == {"ids": [12, 8], "projection": "compact"}
        return payload

    monkeypatch.setattr(adapter, "request", read)
    for ids in ([12, 8], "[12,8]"):
        args = {"ids": ids, "projection": "compact"}
        result = _call("observation_states", args)
        assert len(result) == 1 and result[0].type == "text"
        assert json.loads(result[0].text) == payload
        assert "\n" not in result[0].text
        assert len(result[0].text) < len(
            json.dumps(payload, indent=2, ensure_ascii=False)
        )
    assert (
        asyncio.run(adapter.observation_states([12, 8], projection="compact"))
        == payload
    )


@pytest.mark.parametrize(
    "literal", ["null", " null ", "[]", '{"key":42}', "00123", "123", "0"]
)
def test_optional_text_is_not_a_scope_sentinel_or_a_number(monkeypatch, literal):
    async def echo(method, path, params):
        return params

    monkeypatch.setattr(adapter, "request", echo)
    for tool, field, args in (
        ("payee_register", "search", {}),
        (
            "check_register",
            "check_number",
            {"start": "2025-01-01", "end": "2025-01-31"},
        ),
    ):
        args[field] = literal
        result = _call(tool, args)
        assert json.loads(result[0].text)[field] == literal
        assert args[field] == literal


@pytest.mark.parametrize(
    "tool,arguments",
    [
        ("transaction_register", {"account_id": 3}),
        ("transaction_register", {"codes": []}),
        ("export_review_workbook", {"codes": "[]"}),
        ("shortage_assessment", {"review_id": 1, "corrective_event_ids": []}),
        ("observation_states", {"ids": [True]}),
        ("transaction_register", {"entity_ids": "[true]"}),
        ("transaction_register", {"entity_ids": "null"}),
        ("transaction_register", {"codes": "null"}),
        (
            "check_register",
            {"start": "2025-01-01", "end": "2025-01-31", "check_number": 123},
        ),
        ("commit", {"proposal_id": True, "digest": "sensitive"}),
        ("command", {"operation": "test", "data": {"private": "sensitive"}}),
        ("command", {"operation": "test", "key": "x", "data": {}, "sensitive": 1}),
        ("context", {"projection": "sensitive"}),
        ("sensitive", {}),
    ],
)
def test_invalid_arguments_do_not_widen_scope_or_echo_input(
    monkeypatch, tool, arguments
):
    monkeypatch.setattr(adapter, "configuration", lambda: pytest.fail("API reached"))
    error = _failure(_call(tool, arguments))
    assert error["code"] == "invalid_tool_arguments"
    assert error["execution_state"] == "not_sent"
    assert "sensitive" not in json.dumps(error)
    if tool == "command" and "key" not in arguments:
        assert error["detail"][0]["loc"] == ["key"]


def _transport(monkeypatch, status, content):
    attempts = []

    class Connection:
        def __init__(self, *args, **kwargs):
            pass

        def request(self, method, target, **kwargs):
            attempts.append((method, target))

        def getresponse(self):
            return SimpleNamespace(status=status, read=lambda: content)

        def close(self):
            pass

    monkeypatch.setattr(
        adapter, "configuration", lambda: ("http://127.0.0.1:3001", "private")
    )
    monkeypatch.setattr(http.client, "HTTPConnection", Connection)
    return attempts


@pytest.mark.parametrize("status", [302, 307, 500, 503])
def test_ambiguous_response_is_never_success_or_a_retry(monkeypatch, status):
    calls = _transport(monkeypatch, status, b'{"detail":"private"}')
    error = _failure(_call("cancel_operation", {"key": "exact-key"}))
    assert error["code"] == "unknown_outcome" and error["status"] == status
    assert error["key"] == "exact-key"
    assert "Do not resume" in error["recovery"]
    assert "private" not in json.dumps(error)
    error = _failure(_call("context", {"projection": "identity"}))
    assert error["code"] == "transport_error" and "private" not in json.dumps(error)
    assert calls == [
        ("POST", "/api/portfolio/operations/cancel"),
        ("GET", "/api/portfolio/context?projection=identity"),
    ]


def test_rejection_preserves_accounting_diagnostics(monkeypatch):
    details = {
        "code": "connection_precondition_failed",
        "diagnostics": {"mismatched_fields": ["company_session_id"]},
    }
    calls = _transport(monkeypatch, 409, json.dumps({"detail": details}).encode())
    error = _failure(_call("commit", {"proposal_id": 8, "digest": "a" * 64}))
    assert error["status"] == 409 and error["detail"] == details
    assert calls == [("POST", "/api/portfolio/proposals/8/commit?projection=full")]


def test_legacy_validation_details_keep_field_rules_without_the_submission(monkeypatch):
    details = [
        {
            "loc": ["body", "key"],
            "msg": "Too long",
            "input": {"notes": "sensitive"},
            "ctx": {"max_length": 120, "error": "sensitive"},
        }
    ]
    _transport(monkeypatch, 422, json.dumps({"detail": details}).encode())
    error = _failure(_call("command", {"key": "k", "operation": "example", "data": {}}))
    assert "sensitive" not in json.dumps(error)
    assert error["detail"] == [
        {"loc": ["body", "key"], "msg": "Too long", "ctx": {"max_length": 120}}
    ]


def test_nonfinite_command_is_declined_locally(monkeypatch):
    attempts = _transport(monkeypatch, 200, b"{}")
    error = _failure(
        _call(
            "command",
            {"operation": "example", "key": "test", "data": {"cents": float("nan")}},
        )
    )
    assert error["execution_state"] == "not_sent"
    assert not attempts


@pytest.mark.parametrize(
    "content", [b"", b"null", b'{"amount":NaN}', b'{"amount":Infinity}']
)
def test_invalid_response_does_not_establish_commit(monkeypatch, content):
    attempts = _transport(monkeypatch, 200, content)
    error = _failure(_call("command", {"key": "one", "operation": "test", "data": {}}))
    assert error["code"] == "unknown_outcome" and error["key"] == "one"
    assert len(attempts) == 1


def test_client_cancellation_during_preflight_stops_late_write(monkeypatch):
    attempts = _transport(monkeypatch, 200, b'{"committed":true}')
    waiting, release = threading.Event(), threading.Event()

    def preflight(connection):
        waiting.set()
        release.wait(10)

    async def exercise():
        work = asyncio.create_task(adapter.command("test", "same-key", {}))
        try:
            assert await asyncio.to_thread(waiting.wait, 5)
            work.cancel()
            with pytest.raises(asyncio.CancelledError):
                await work
        finally:
            release.set()

    monkeypatch.setattr(adapter, "native_preflight", preflight)
    asyncio.run(exercise())  # also joins the worker
    assert not attempts


@pytest.mark.parametrize("error", [RuntimeError("private"), TimeoutError("private")])
def test_native_setup_failure_is_not_a_dispatch(monkeypatch, error):
    startup = Future()
    startup.set_exception(error)
    monkeypatch.setattr(adapter, "native_startup", startup)
    monkeypatch.setattr(
        adapter, "configuration", lambda: pytest.fail("credential read")
    )
    failure = _failure(
        _call("command", {"operation": "example", "key": "one-only", "data": {}})
    )
    assert failure["code"] == "native_connection_unavailable"
    assert failure["execution_state"] == "not_sent"
    assert "private" not in json.dumps(failure)
    assert error.__traceback__ is None  # No retained request frames.


def test_cancelled_setup_wait_never_reads_the_credential(monkeypatch):
    waiting, release = threading.Event(), threading.Event()
    attempts = []

    def wait(timeout):
        waiting.set()
        assert release.wait(timeout)

    async def exercise():
        work = asyncio.create_task(adapter.command("example", "same-key", {}))
        try:
            assert await asyncio.to_thread(waiting.wait, 5)
            work.cancel()
            with pytest.raises(asyncio.CancelledError):
                await work
        finally:
            release.set()

    monkeypatch.setattr(adapter, "native_startup", SimpleNamespace(exception=wait))
    monkeypatch.setattr(adapter, "configuration", lambda: attempts.append("credential"))
    asyncio.run(exercise())
    assert attempts == []


@pytest.mark.parametrize(
    "content", [b"rejected private", b'{"detail":"credential private"}']
)
def test_error_details_never_include_the_bearer(monkeypatch, content):
    _transport(monkeypatch, 401, content)
    error = _failure(_call("context", {}))
    assert "private" not in json.dumps(error) and error["status"] == 401


@pytest.mark.parametrize(
    "content,diagnostic",
    [
        (b"allocation_source_deficit: sensitive input", "allocation_source_deficit"),
        (b"<html>sensitive input</html>", "Request refused"),
        (b"sensitive_input: do not repeat", "Request refused"),
        (b'{"detail": "sensitive input"', "Request refused"),
    ],
)
def test_plain_rejection_only_keeps_recognized_codes(monkeypatch, content, diagnostic):
    _transport(monkeypatch, 409, content)
    error = _failure(
        _call("propose", {"operation": "example", "key": "stable", "data": {}})
    )
    assert error["detail"] == diagnostic and error["execution_state"] == "rejected"
    assert "sensitive" not in json.dumps(error)


@pytest.mark.parametrize("timeout", [1, 600])
def test_native_probe_caps_only_readiness_timeout(tmp_path, monkeypatch, timeout):
    listener = native.NativeListener(tmp_path, "portfolio.db", 31234)
    seen = []
    connection = SimpleNamespace(
        host="127.0.0.1",
        port=listener.port,
        timeout=timeout,
        sock=SimpleNamespace(settimeout=seen.append),
    )

    def verify(conn, credential):
        assert conn is connection and credential == listener.credential
        seen.append(conn.timeout)

    monkeypatch.setattr(native, "_verify_listener", verify)
    listener.connect(connection)
    assert seen == [min(timeout, 5), timeout]
    assert connection.timeout == timeout


@pytest.mark.parametrize(
    "url",
    [
        "https://localhost",
        "http://localhost:0",
        "http://:private@127.0.0.1",
        "http://localhost/path",
    ],
)
def test_invalid_local_address_is_rejected_before_token_read(monkeypatch, url):
    monkeypatch.setenv("BALANCEDBOOKS_URL", url)
    monkeypatch.setattr(
        adapter, "private_text", lambda _path: pytest.fail("credential read")
    )
    with pytest.raises(ValueError, match="loopback"):
        adapter.configuration()


@pytest.mark.skipif(os.name != "posix", reason="Mac credential permissions")
def test_token_permissions_checked_on_each_request_without_logging_credentials(
    tmp_path, monkeypatch
):
    path = tmp_path / "private.token"
    monkeypatch.setenv("BALANCEDBOOKS_TOKEN_FILE", str(path))
    monkeypatch.setenv("BALANCEDBOOKS_URL", "http://127.0.0.1:31313")
    path.write_text("before\n")
    path.chmod(0o600)
    assert adapter.configuration()[1] == "before"
    path.write_text("after")
    assert adapter.configuration()[1] == "after"
    path.chmod(0o644)
    with pytest.raises(ValueError, match="owner-only"):
        adapter.configuration()
    assert stat.S_IMODE(path.stat().st_mode) == 0o644
    assert native._private_text(path) == "after"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    monkeypatch.setattr(
        http.client, "HTTPConnection", lambda *_a, **_kw: pytest.fail("sent")
    )
    for data in (b"secret\r\nprivate", b"secret\x00", b"secret\xff", b"secret" * 1000):
        path.write_bytes(data)
        error = _failure(_call("context", {}))
        assert error["execution_state"] == "not_sent"
        assert "secret" not in json.dumps(error) and str(tmp_path) not in json.dumps(
            error
        )


@pytest.mark.skipif(os.name != "posix", reason="Mac private files")
def test_credentials_and_logs_refuse_indirect_and_nonregular_files(
    tmp_path, monkeypatch
):
    path = tmp_path / "native"
    other = tmp_path / "outside"
    other.write_text("untouched")
    other.chmod(0o644)
    monkeypatch.setenv("BALANCEDBOOKS_TOKEN_FILE", str(path))
    for make in (
        lambda: path.symlink_to(other),
        lambda: path.hardlink_to(other),
        lambda: os.mkfifo(path),
    ):
        make()
        with pytest.raises(ValueError):
            adapter.configuration()
        with pytest.raises(RuntimeError):
            native._private_text(path)
        with pytest.raises((OSError, RuntimeError)):
            with native._private_log(path):
                pytest.fail("Unexpected log")
        path.unlink()
        assert other.read_text() == "untouched"
        assert stat.S_IMODE(other.stat().st_mode) == 0o644
    for append in (False, True):
        with native._private_log(path, append=append) as stream:
            stream.write("test")
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert path.read_text() == "testtest"


@pytest.mark.skipif(os.name != "posix", reason="Native Mac launcher")
def test_stdio_discovery_identity_and_validated_receipt(tmp_path):
    """Real transport, real listener and one disposable company."""
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    params = StdioServerParameters(
        command=sys.executable,
        args=[
            str(Path(native.__file__).resolve()),
            "--data-dir",
            str(tmp_path),
            "--port",
            str(port),
            "--mcp",
        ],
        env={"HOME": str(tmp_path), "PYTHONDONTWRITEBYTECODE": "1"},
        cwd=tmp_path,
    )

    async def exercise():
        with (tmp_path / "stderr.log").open("w") as log, ExitStack() as lock:
            # An existing process may still be setting up the book. Tool
            # discovery must work without acquiring its lock or a credential.
            lock.enter_context(native._startup_lock(tmp_path))
            async with stdio_client(params, errlog=log) as streams:
                async with ClientSession(*streams) as session:
                    await session.initialize()
                    tools = {t.name: t for t in (await session.list_tools()).tools}
                    assert {"identity", "startup"} <= set(
                        tools["context"].inputSchema["properties"]["projection"]["enum"]
                    )
                    assert not (tmp_path / "ai-connection.token").exists()
                    lock.close()

                    async def call(tool, arguments):
                        result = await session.call_tool(tool, arguments)
                        assert not result.isError, result.content
                        assert len(result.content) == 1
                        assert "\n" not in result.content[0].text
                        return json.loads(result.content[0].text)

                    startup = await call("context", {"projection": "startup"})
                    context = await call("context", {"projection": "compact"})
                    identity = await call("context", {"projection": "identity"})
                    connection = identity["connection"]
                    assert connection["company_file"] == "portfolio.db"
                    guard = identity["expected_connection"]
                    assert startup == {
                        **context,
                        "projection": "startup",
                        "expected_connection": guard,
                        "command_schemas": await call(
                            "command_schemas", {"names_only": True}
                        ),
                    }
                    assert all(
                        context["connection"][key] == guard[key]
                        for key in ("company_session_id", "command_schema_digest")
                    )
                    assert (
                        guard["source_tree_sha256"]
                        == connection["build"]["source_tree_sha256"]
                    )
                    command = dict(
                        operation="create_entity",
                        key="one-only",
                        data={"code": "CLI", "name": "Synthetic"},
                        expected_connection=guard,
                    )
                    invalid = await session.call_tool(
                        "command", {**command, "typo": "discarded"}
                    )
                    assert _failure(invalid)["execution_state"] == "not_sent"
                    stale = await session.call_tool(
                        "command",
                        {
                            **command,
                            "expected_connection": {
                                **guard,
                                "company_session_id": "wrong",
                            },
                        },
                    )
                    assert (
                        _failure(stale)["detail"]["code"]
                        == "connection_precondition_failed"
                    )
                    assert not (await call("request_result", {"key": command["key"]}))[
                        "committed"
                    ]
                    first = await call("command", command)
                    replay = await call("command", command)
                    assert first["execution_state"] == "committed"
                    assert (
                        replay["replayed"]
                        and first["effect_digest"] == replay["effect_digest"]
                    )

    asyncio.run(asyncio.wait_for(exercise(), timeout=90))


@pytest.mark.parametrize(
    "name, arguments",
    [
        ("context", {"projection": "startup"}),
        ("transaction_register", {"projection": "compact"}),
        ("transaction_register", {"counts_only": True}),
        ("verification_export", {"projection": "compact"}),
        (
            "overview",
            {"start": "2026-01-01", "end": "2026-01-31", "projection": "compact"},
        ),
    ],
)
def test_older_listener_cannot_silently_expand_a_requested_view(
    monkeypatch, name, arguments
):
    calls = _transport(
        monkeypatch, 200, b'{"transactions":[{"source":"private"}],"flags":1}'
    )
    error = _failure(_call(name, arguments))
    assert error["code"] == "unsupported_projection"
    assert "private" not in json.dumps(error)
    assert len(calls) == 1


def test_counts_only_has_no_projection_marker_or_transactions(monkeypatch):
    _transport(monkeypatch, 200, b'{"flags":0}')
    data = _call("transaction_register", {"counts_only": True, "projection": "compact"})
    assert json.loads(data[0].text) == {"flags": 0}
