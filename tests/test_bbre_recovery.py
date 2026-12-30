"""Exercise native backup boundaries with small, synthetic books only."""

import asyncio
from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
import secrets
import sqlite3
import subprocess
from threading import Event
import zipfile

import pytest
import pyzipper

from app import __version__
from app.portfolio import mcp_server as adapter
from app.portfolio import recovery, recovery_kit as kit


def identity():
    binding = {
        "company_session_id": "sample",
        "executable_sha256": "a" * 64,
        "command_schema_digest": "b" * 64,
    }
    return {
        "expected_connection": binding,
        "connection": {
            "company_session_id": "sample",
            "company_file": "company.db",
            "database_engine": "sqlite",
            "app_version": __version__,
            "build": {
                "executable_sha256": "a" * 64,
                "manifest": {"source_commit": "c" * 40, "dirty": False},
            },
        },
    }


def test_native_tools_scope_and_guards(monkeypatch):
    tools = {t.name: t for t in asyncio.run(adapter.mcp.list_tools())}
    create = "create_disaster_recovery_backup"
    status = "disaster_recovery_status"
    assert tools[status].annotations.readOnlyHint
    assert not tools[create].annotations.readOnlyHint
    assert tools[create].annotations.idempotentHint
    assert set(tools[create].inputSchema["properties"]) == {
        "key",
        "expected_connection",
    }
    calls = []

    def native(*args):
        calls.append(args)
        return {"status": "running"}

    async def lookup(projection):
        assert projection == "identity"
        return identity()

    def call(tool, **args):
        return asyncio.run(adapter.mcp.call_tool(tool, args))

    arguments = {
        "key": "quarter_end",
        "expected_connection": identity()["expected_connection"],
    }
    assert call(create, **arguments).isError
    monkeypatch.setattr(adapter, "context", lookup)
    monkeypatch.setattr(adapter, "native_preflight", object())
    monkeypatch.setattr(adapter, "native_recovery", native)
    for changes in (
        {"key": "../foo"},
        {"expected_connection": {}},
        {"expected_connection": {"company_session_id": "other"}},
        {"password": "private-value"},
        {"path": "/tmp/file"},
    ):
        rejected = call(create, **{**arguments, **changes})
        assert rejected.isError
        assert "private-value" not in str(rejected)
    for bad in (True, -1, 16):
        assert call(status, key="check", wait_seconds=bad).isError
    assert not calls
    assert json.loads(call(create, **arguments)[0].text) == {"status": "running"}
    call(status, key="quarter_end", wait_seconds=12)
    assert calls == [
        ("quarter_end", identity(), True, 0),
        ("quarter_end", identity(), False, 12),
    ]


@pytest.fixture
def book(tmp_path):
    source = tmp_path / "company.db"
    data = tmp_path / "Data"
    data.mkdir()
    credential = secrets.token_urlsafe(32)
    (data / "company.token").write_text(credential + "\n")
    with closing(sqlite3.connect(source)) as conn:
        conn.executescript("""
        PRAGMA journal_mode=WAL;
        PRAGMA wal_autocheckpoint=0;
        CREATE TABLE settings (key,value);
        INSERT INTO settings VALUES ('company_session_id','sample');
        CREATE TABLE api_tokens (label, is_active, role, token_hash);
        CREATE TABLE alembic_version (version_num);
        INSERT INTO alembic_version VALUES ('bb0012');
        CREATE TABLE re_agent_operations(status);
        CREATE TABLE transactions(id INTEGER PRIMARY KEY);
        CREATE TABLE children(parent INTEGER REFERENCES transactions(id));
        """)
        conn.execute(
            "INSERT INTO api_tokens VALUES ('BalancedBooksRE local Codex',1,'bookkeeper',?)",
            (sha256(credential.encode()).hexdigest(),),
        )
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.execute("INSERT INTO transactions VALUES(11)")
        conn.commit()
        yield source, data, conn


def test_wal_snapshot_excludes_uncommitted_changes(book):
    source, data, writer = book
    writer.execute("INSERT INTO transactions VALUES(22)")
    assert Path(str(source) + "-wal").stat().st_size > 0
    before = kit.digest(source)
    info = kit.snapshot(source, data, "sample")
    assert info["transactions"] == 1 and kit.digest(source) == before
    assert writer.execute("SELECT count(*) FROM transactions").fetchone() == (2,)
    with closing(
        sqlite3.connect((data / "Company.db").as_uri() + "?immutable=1", uri=True)
    ) as restored:
        assert restored.execute("select * from transactions").fetchall() == [(11,)]
    assert sorted(p.name for p in data.iterdir()) == ["Company.db", "company.token"]


@pytest.mark.parametrize(
    "sql,error",
    [
        ("UPDATE settings SET value='other'", "Company changed"),
        ("UPDATE api_tokens SET is_active=0", "credential"),
        ("UPDATE api_tokens SET token_hash='wrong'", "credential"),
        ("UPDATE api_tokens SET role='readonly'", "credential"),
        ("INSERT INTO re_agent_operations VALUES('running')", "outstanding"),
        ("INSERT INTO re_agent_operations VALUES('accepted')", "outstanding"),
        ("UPDATE alembic_version SET version_num='other'", "schema"),
        ("INSERT INTO children VALUES (200)", "foreign key"),
    ],
)
def test_reject_unrecoverable_snapshot(book, sql, error):
    source, data, writer = book
    writer.execute(sql)
    writer.commit()
    with pytest.raises(kit.BackupError, match=error):
        kit.snapshot(source, data, "sample")


def test_authenticated_archive_covers_every_file(tmp_path):
    folder = tmp_path / "kit"
    folder.mkdir()
    private = secrets.token_hex(32).encode()
    (folder / "RESTORE.txt").write_text("recovery instructions")
    (folder / "Data").mkdir()
    (folder / "Data/Company.db").write_bytes(private)
    (folder / "Mac-App.zip").write_bytes(b"app")
    password = secrets.token_urlsafe(32).encode()
    archive = tmp_path / "archive.zip"
    checks = kit.encrypt(folder, archive, password)
    assert private not in archive.read_bytes() and password not in archive.read_bytes()
    with pyzipper.AESZipFile(archive) as z:
        assert all(i.wz_aes_strength == 3 for i in z.infolist())
        for name in z.namelist():
            with pytest.raises(RuntimeError):
                z.read(name, pwd=b"wrong")
    restored = tmp_path / "restored"
    kit.decrypt_and_check(archive, password, checks, restored)
    assert (restored / "Data/Company.db").read_bytes() == private
    with pytest.raises(kit.BackupError, match="checksums"):
        kit.decrypt_and_check(
            archive,
            password,
            {**checks, "Data/Company.db": "wrong"},
            tmp_path / "changed",
        )


def test_release_inputs_and_portable_company_binding(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    source = tmp_path / "release.zip"
    root = Path(__file__).resolve().parents[1]
    with zipfile.ZipFile(source, "w") as z:
        z.comment = b"c" * 40
        for folder in ("plugins/bbre", "packaging/macos/recovery"):
            for p in (root / folder).rglob("*"):
                if p.is_file():
                    z.write(p, p.relative_to(root))
        z.writestr("plugins/unrelated/scripts/unused", "ignore")
    target = tmp_path / "kit"
    target.mkdir()
    info = dict(transactions=42, snapshot_utc="sample-time")
    with pytest.raises(kit.BackupError, match="source"):
        kit._software(target, source, "a" * 40, "company.db", info)
    with pytest.raises(kit.BackupError, match="filename"):
        kit._software(target, source, "c" * 40, "../outside.db", info)
    kit._software(target, source, "c" * 40, "company.db", info)
    market = target / "BBRE-Local"
    assert not (market / "plugins/unrelated").exists()
    assert (market / ".agents/plugins/marketplace.json").is_file()
    for config in ("mcp.json", ".mcp.json"):
        manifest = json.loads((market / "plugins/bbre" / config).read_text())
        assert manifest["mcpServers"]["bbre"]["args"] == [
            "--company-file",
            "company.db",
        ]
    assert "Transactions 42" in (target / "RESTORE.txt").read_text()
    assert "@BOOK@" not in (target / "restore.sh").read_text()


@pytest.fixture
def native(tmp_path):
    if os.name != "posix":
        pytest.skip("Native Mac launchers require POSIX file locking")
    tmp_path.chmod(0o700)
    return recovery.NativeRecovery(
        tmp_path, tmp_path / "company.db", tmp_path / "credential", tmp_path / "app"
    )


def test_one_export_across_clients_no_credential_in_receipt(native, monkeypatch):
    release = Event()
    launched = Event()

    def fake(job, session, binary, commit, output, password, progress):
        output.write_bytes(b"test")
        progress("verifying")
        launched.set()
        assert release.wait(10)
        return dict(archive_bytes=4, sha256=kit.digest(output), restore_verified=True)

    monkeypatch.setattr(recovery, "build", fake)
    args = ("sample", identity())
    assert native(*args, False, 0) == {"status": "not_found"}
    assert not list(native.root.iterdir())
    assert native(*args, True, 0)["status"] == "running"
    try:
        assert launched.wait(5)
        assert native(*args, True, 0) == {"status": "running", "stage": "verifying"}
        assert native("new", identity(), True, 0)["status"] == "busy"
        other = identity()
        other["connection"]["company_file"] = "other.db"
        assert native("sample", other, True, 0)["status"] == "rejected"
    finally:
        release.set()
    result = native(*args, False, 5)
    assert result["status"] == "completed"
    assert native(*args, True, 0) == result
    password = Path(result["password_path"])
    archive = Path(result["archive_path"])
    assert password.parent != archive.parent
    for path in (password, archive):
        assert not (path.stat().st_mode | path.parent.stat().st_mode) & 0o077
    assert len(password.read_text().strip()) == 43
    assert password.read_text().strip() not in json.dumps(result)
    assert len(list(native.archives.glob("*.zip"))) == 1
    password.unlink()
    assert native(*args, False, 0)["password_path"] is None
    archive.write_bytes(b"fake")
    assert native(*args, False, 0)["status"] == "archive_unavailable"
    archive.unlink()
    assert native(*args, True, 0)["status"] == "archive_unavailable"


def test_failure_is_sanitized_and_leaves_no_password_or_archive(native, monkeypatch):
    def fail(*args):
        raise ValueError("private-material")

    monkeypatch.setattr(recovery, "build", fail)
    native("q1", identity(), True, 0)
    result = native("q1", identity(), False, 5)
    assert result["status"] == "failed"
    assert "private-material" not in str(result)
    assert not list(native.archives.iterdir()) and not list(native.passwords.iterdir())
    assert native("q1", identity(), True, 0) == result


def test_interruption_is_visible_without_retrying(native, monkeypatch):
    monkeypatch.setattr(
        recovery,
        "build",
        lambda *args: (_ for _ in ()).throw(kit.BackupError("stopped")),
    )
    native("q1", identity(), True, 0)
    assert native("q1", identity(), False, 5)["status"] == "failed"
    receipt = next((native.root / "Recovery Jobs").glob("*.json"))
    recovery._save(receipt, {"status": "running", "stage": "starting"})
    assert native("q1", identity(), True, 0)["status"] == "interrupted"


def test_refuse_symlink_output_and_existing_file(native):
    native.passwords.symlink_to(native.root, target_is_directory=True)
    assert native("key", identity(), True, 0)["status"] == "rejected"
    first = native.root / "first"
    final = native.root / "second"
    first.write_bytes(b"new")
    final.write_bytes(b"old")
    with pytest.raises(FileExistsError):
        recovery._publish(first, final)
    assert final.read_bytes() == b"old"


@pytest.mark.skipif(os.name != "posix", reason="Mac restore script")
def test_restore_script_syntax_and_no_overwrite(tmp_path):
    script = Path(__file__).resolve().parents[1] / "packaging/macos/recovery/restore.sh"
    subprocess.run(["/bin/bash", "-n", script], check=True)
    app = tmp_path / "Applications/BalancedBooksRE.app"
    app.parent.mkdir()
    app.write_text("keep")
    result = subprocess.run(
        ["/bin/bash", script], env={"HOME": str(tmp_path)}, capture_output=True
    )
    assert result.returncode != 0 and app.read_text() == "keep"
    assert not (tmp_path / "Library").exists()


def test_status_checks_the_same_private_archive_through_publication(
    native, monkeypatch
):
    path = native.root / "sample.zip"
    path.write_bytes(b"first")
    path.chmod(0o600)
    checksum = kit.digest(path)
    assert recovery._archive_matches(path, 5, checksum)
    path.chmod(0o644)
    assert not recovery._archive_matches(path, 5, checksum)
    path.chmod(0o600)
    alias = native.root / "alias.zip"
    alias.hardlink_to(path)
    assert not recovery._archive_matches(path, 5, checksum)
    alias.unlink()
    alias.symlink_to(path)
    assert not recovery._archive_matches(alias, 5, checksum)
    alias.unlink()
    os.mkfifo(alias)
    assert not recovery._archive_matches(alias, 5, checksum)
    alias.unlink()
    read = recovery.file_digest

    def replace(stream, name):
        value = read(stream, name)
        alias.write_bytes(b"other")
        alias.chmod(0o600)
        alias.replace(path)
        return value

    monkeypatch.setattr(recovery, "file_digest", replace)
    assert not recovery._archive_matches(path, 5, checksum)


def test_password_location_requires_private_metadata_without_reading(
    native, monkeypatch
):
    native.passwords.mkdir(mode=0o700)
    path = native.passwords / "key.txt"
    path.touch(mode=0o600)
    monkeypatch.setattr(Path, "open", lambda *a, **kw: pytest.fail("opened password"))
    assert recovery._password_location(path) == str(path)
    path.chmod(0o640)
    assert recovery._password_location(path) is None
    path.chmod(0o600)
    native.passwords.chmod(0o755)
    assert recovery._password_location(path) is None
    native.passwords.chmod(0o700)
    alias = native.passwords / "linked"
    alias.hardlink_to(path)
    assert recovery._password_location(path) is None
    alias.unlink()
    alias.symlink_to(path)
    assert recovery._password_location(alias) is None


def test_receipt_reopens_after_atomic_stage_change(native, monkeypatch):
    receipt = native.root / "stage.json"
    finished = {"status": "failed", "stage": "snapshot"}
    recovery._save(receipt, {"status": "running"})
    original = os.open
    changed = False

    def update_after_open(path, *args, **kwargs):
        nonlocal changed
        fd = original(path, *args, **kwargs)
        if not changed and path == receipt:
            changed = True
            recovery._save(receipt, finished)
        return fd

    monkeypatch.setattr(os, "open", update_after_open)
    assert native._status(receipt, native.root / "active") == finished
    assert changed
    (native.root / "alias").hardlink_to(receipt)
    with pytest.raises(ValueError):
        native._status(receipt, native.root / "active")


def test_status_rereads_receipt_after_lock_handoff(native, monkeypatch):
    receipt = native.root / "stage.json"
    lock = native.root / "active"
    lock.write_text("different-key")
    lock.chmod(0o600)
    finished = {"status": "failed", "stage": "snapshot"}
    recovery._save(receipt, {"status": "running"})

    def handoff(path, create):
        assert path == lock and not create
        recovery._save(receipt, finished)
        return None

    monkeypatch.setattr(recovery, "_lock", handoff)
    assert native._status(receipt, lock) == finished
