"""Real loopback service handoffs using only temporary native books."""

import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

import balancedbooks_launcher as native
import desktop_launcher as desktop

pytestmark = pytest.mark.skipif(
    os.name != "posix", reason="Native setup requires POSIX/macOS locks"
)


def test_native_launcher_disables_incompatible_upstream_updates(tmp_path, monkeypatch):
    import dotenv

    class SettingsReady(Exception):
        pass

    def observe_settings(path):
        assert path == tmp_path / "settings.env"
        assert os.environ["SLOWBOOKS_DESKTOP"] == "1"
        assert os.environ["SLOWBOOKS_UPDATE_CHECK"] == "0"
        raise SettingsReady

    monkeypatch.setattr(os, "environ", os.environ.copy())
    monkeypatch.setenv("SLOWBOOKS_UPDATE_CHECK", "1")
    monkeypatch.setattr(native, "_ensure_settings", lambda path: None)
    monkeypatch.setattr(dotenv, "load_dotenv", observe_settings)
    with pytest.raises(SettingsReady):
        native._prepare_locked(tmp_path, "portfolio.db")


def _wait_ready(owner, port, credential, previous=None):
    receipt = native._receipt(credential, port)
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        if owner is not None:
            assert owner.poll() is None
        if (
            receipt.is_file()
            and receipt.read_text() != previous
            and native.matching_server(port, credential)
        ):
            return receipt.read_text()
        time.sleep(0.1)
    pytest.fail("Synthetic company service never became ready")


def _ports(data_dir):
    # Exercise a custom original port and the picker's real hashed company
    # port, reserving both while choosing a previously unused company name.
    with socket.socket() as original:
        original.bind(("127.0.0.1", 0))
        companies = data_dir / "companies"
        companies.mkdir()
        for _ in range(20):
            name = f"book-{secrets.token_hex(5)}.db"
            file = companies / name
            file.touch()
            _, _, port = native.company_paths(data_dir, name)
            with socket.socket() as other:
                try:
                    other.bind(("127.0.0.1", port))
                except OSError:
                    file.unlink()
                    continue
                return original.getsockname()[1], name, port
    pytest.fail("No free synthetic company port")


def test_desktop_survives_original_and_switched_mcp_exit(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("SLOWBOOKS_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SLOWBOOKS_ENV_FILE", str(tmp_path / "settings.env"))
    monkeypatch.setenv("DATABASE_URL", "sqlite:///:memory:")
    port, name, other_port = _ports(tmp_path)
    argv = [str(Path(native.__file__).resolve()), "--data-dir", str(tmp_path)]
    owners = []
    bridge = {}

    def owner(filename, server_port):
        with (tmp_path / "owner.log").open("a") as log:
            proc = subprocess.Popen(
                [
                    sys.executable,
                    *argv,
                    "--company-file",
                    filename,
                    "--port",
                    str(server_port),
                    "--mcp",
                ],
                stdin=subprocess.PIPE,
                stdout=log,
                stderr=subprocess.STDOUT,
            )
        owners.append(proc)
        _, token, _ = native.company_paths(tmp_path, filename)
        return proc, token, _wait_ready(proc, server_port, token)

    def create_window(*args, **kwargs):
        bridge["picker"] = kwargs["js_api"]
        return object()

    def exercise_window(**kwargs):
        assert native.matching_server(port, original_key)
        assert not (tmp_path / "company-server.log").exists()
        original.stdin.close()
        assert original.wait(timeout=30) == 0
        _wait_ready(None, port, original_key, original_receipt)
        marker = tmp_path / "active-company.json"
        assert not marker.exists()
        assert bridge["picker"].show_picker()["success"]
        assert bridge["picker"].open_company(name) == {
            "success": True,
            "url": f"http://127.0.0.1:{other_port}",
        }
        marker_time = marker.stat().st_mtime_ns
        other.stdin.close()
        assert other.wait(timeout=30) == 0
        _wait_ready(None, other_port, other_key, other_receipt)
        assert marker.stat().st_mtime_ns == marker_time
        assert native.selected_company(tmp_path) == name
        assert bridge["picker"].open_company("portfolio.db") == {
            "success": True,
            "url": f"http://127.0.0.1:{port}",
        }

    # Only the native window UI is substituted. Lifecycle, credential and
    # company probes, MCP stdio exits and replacement processes are real.
    monkeypatch.setitem(
        sys.modules,
        "webview",
        SimpleNamespace(
            settings={}, create_window=create_window, start=exercise_window
        ),
    )
    monkeypatch.setattr(sys, "argv", [*argv, "--port", str(port)])
    try:
        original, original_key, original_receipt = owner("portfolio.db", port)
        other, other_key, other_receipt = owner(name, other_port)
        files = [original_key, other_key, tmp_path / "settings.env"]
        before = [f.read_bytes() for f in files]
        assert native.main() == 0
        assert [f.read_bytes() for f in files] == before
        assert not native._listener_present(port, original_key)
        assert not native._listener_present(other_port, other_key)
    finally:
        for proc in owners:
            proc.stdin.close()
            desktop.stop_server(proc)


def test_watch_only_checks_active_book_and_cannot_recreate_files(tmp_path, monkeypatch):
    port, name, other_port = _ports(tmp_path)
    listener = native.NativeListener(tmp_path, "portfolio.db", port)
    services = native._DesktopServices(listener, desktop)
    _, credential, _ = native.company_paths(tmp_path, name)
    credential.write_text("synthetic")
    settings = tmp_path / "settings.env"
    settings.touch()
    launches = []
    probes = []
    monkeypatch.setattr(native, "matching_server", lambda *args: True)
    services.open_company(name)
    monkeypatch.setattr(
        native, "matching_server", lambda *args: pytest.fail("auth poll")
    )
    monkeypatch.setattr(
        native,
        "_listener_present",
        lambda p, key, timeout: probes.append((p, key)) or True,
    )
    monkeypatch.setattr(services, "_start", lambda *args: launches.append(args))
    services._check()
    assert probes == [(other_port, credential)]
    assert not launches
    monkeypatch.setattr(native, "_listener_present", lambda *args, **kwargs: False)
    settings.unlink()
    services._check()
    assert not launches and not settings.exists()
    settings.touch()
    monkeypatch.setattr(native, "_binary_revision", lambda: (0, 0, 0, 0))
    with pytest.raises(RuntimeError, match="application changed"):
        services._check()
    assert not launches


def test_switch_failure_preserves_running_service(tmp_path, monkeypatch):
    port, name, _ = _ports(tmp_path)
    service = native._DesktopServices(
        native.NativeListener(tmp_path, "portfolio.db", port), desktop
    )
    service.children[name] = SimpleNamespace(poll=lambda: None)
    monkeypatch.setattr(native, "matching_server", lambda *args: False)
    monkeypatch.setattr(native, "_listener_present", lambda *args, **kwargs: True)
    monkeypatch.setattr(desktop, "stop_server", lambda proc: pytest.fail("shutdown"))
    with pytest.raises(RuntimeError, match="could not open"):
        service.open_company(name)
    assert service.active == "portfolio.db"
    assert not (tmp_path / "active-company.json").exists()


def test_switch_waits_for_verified_receipt_before_authentication(tmp_path, monkeypatch):
    port, name, other_port = _ports(tmp_path)
    service = native._DesktopServices(
        native.NativeListener(tmp_path, "portfolio.db", port), desktop
    )
    child = SimpleNamespace(poll=lambda: None)
    service.children[name] = child
    checks = []

    def verify(p, key, timeout):
        assert p == other_port
        checks.append("health")
        if checks.count("health") == 1:
            raise RuntimeError("Receipt not ready")
        return True

    def authenticate(p, key):
        checks.append("match")
        return checks.count("health") == 2

    monkeypatch.setattr(native, "_listener_present", verify)
    monkeypatch.setattr(native, "matching_server", authenticate)
    assert service.open_company(name)["success"]
    assert checks == ["match", "health", "health", "match"]
