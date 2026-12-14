# ruff: noqa: F811
"""Synthetic SQLite restore acceptance checks, including real portfolio guards."""

import os
import sqlite3
from contextlib import closing

import pytest
from fastapi.testclient import TestClient
from app.main import app
from app.portfolio.operation_models import AgentOperation
from app.portfolio.runtime import ConnectionExpectation, check_connection
from app.portfolio.service import Problem
from app.services import auth, backup_service
from app.services.restore_guard import desktop_gate
from tests.test_backups_per_company import (
    _backup,
    _change,
    _make_books,
    _value,
    books,  # noqa: F401
)
from tests.test_company_files import company_template, companies  # noqa: F401

RESTORE = "/api/backups/restore"


@pytest.mark.parametrize(
    "bad", ["empty", "plain", "unrelated", "wal", "multiple_heads", "trigger"]
)
def test_refuse_an_invalid_snapshot_before_creating_any_backup(books, client, bad):
    path = books.backups / "harbor-light-bakery_20260701_010101.db"
    if bad == "empty":
        path.touch()
    elif bad == "plain":
        path.write_bytes(b"not a database")
    elif bad == "unrelated":
        with closing(sqlite3.connect(path)) as db:
            db.execute("CREATE TABLE other(id integer)")
    else:
        _make_books(path, "Harbor Light Bakery", "replacement")
        if bad == "wal":
            (path.parent / (path.name + "-wal")).write_bytes(b"outstanding changes")
        elif bad == "trigger":
            with closing(sqlite3.connect(path)) as db:
                db.execute(
                    "CREATE TRIGGER unsupported AFTER INSERT ON users BEGIN SELECT 1; END"
                )
        else:
            with closing(sqlite3.connect(path)) as db:
                db.executescript(
                    "CREATE TABLE alembic_version(version_num text); INSERT INTO alembic_version VALUES ('bb0004'),('bb0005')"
                )
    before = set(books.backups.iterdir())
    r = client.post(RESTORE, json={"filename": path.name})
    assert r.status_code == 409 and r.json()["detail"]["code"] == "not_a_backup"
    assert _value(books.live) == "original"
    assert set(books.backups.iterdir()) == before
    assert client.get("/api/auth/status").json()["authenticated"]


@pytest.mark.skipif(os.name == "nt", reason="Symlinks and renames on the Mac desktop")
def test_refuse_symlink_and_pin_validated_snapshot(books, client, monkeypatch):
    from app.routes import backups

    name = _backup(client)
    picked = books.backups / name
    link = books.backups / "harbor-light-bakery_20260701_010102.db"
    link.symlink_to(picked)
    assert client.get(f"/api/backups/download/{link.name}").status_code == 400
    assert client.post(RESTORE, json={"filename": link.name}).status_code == 400
    changed = books.backups / "swapped.db"
    _make_books(changed, "Other Company", "other")
    original = backups.create_backup

    def change_after_confirmation(*args, **kwargs):
        changed.replace(picked)
        return original(*args, **kwargs)

    monkeypatch.setattr(backups, "create_backup", change_after_confirmation)
    _change(books.live, "newer")
    assert client.post(RESTORE, json={"filename": name}).status_code == 200
    assert _value(books.live) == "original"
    assert _value(picked) == "other"


def test_success_invalidates_other_sessions_and_stale_codex_writes(
    books, client, db_session
):
    ident = auth._company_id()
    other = TestClient(app)
    other.cookies.update(client.cookies)
    assert other.get("/api/auth/status").json()["authenticated"]
    assert client.post(RESTORE, json={"filename": _backup(client)}).is_success
    assert not client.get("/api/auth/status").json()["authenticated"]
    assert other.get("/api/settings").status_code == 401
    auth.forget_company_ids()
    assert auth._company_id() != ident
    assert auth.signed_in_to_another_company({"authenticated": True})
    db_session.expire_all()
    with pytest.raises(Problem, match="Company or application contract changed"):
        check_connection(
            db_session, ConnectionExpectation(company_session_id=ident), ""
        )


def test_recovers_previous_books_if_sign_out_fails(books, client, monkeypatch):
    name = _backup(client)
    _change(books.live, "most recent")

    def fail():
        raise OSError("simulated settings failure")

    monkeypatch.setattr(auth, "end_sign_ins_after_restore", fail)
    assert client.post(RESTORE, json={"filename": name}).status_code == 500
    assert _value(books.live) == "most recent"
    assert client.get("/api/auth/status").json()["authenticated"]


def test_api_busy_during_restore(client):
    with desktop_gate.replace():
        assert client.get("/api/auth/status").status_code == 503
        assert client.get("/api/portfolio/context").status_code == 503
    assert client.get("/api/auth/status").json()["authenticated"]


@pytest.mark.parametrize("status", ["accepted", "running"])
def test_recover_active_work_before_restoring(books, client, db_session, status):
    db_session.add(
        AgentOperation(
            key="queued",
            digest="a" * 64,
            request={},
            binding={},
            authorization={},
            actor="test",
            status=status,
        )
    )
    db_session.commit()
    name = _backup(client)
    r = client.post(RESTORE, json={"filename": name})
    assert r.status_code == 409 and r.json()["detail"]["code"] == "operation_pending"
    assert list(books.backups.iterdir()) == [books.backups / name]


def test_managed_portfolio_rejects_nonportfolio_and_preserves_guards(
    companies, client, monkeypatch, tmp_path
):
    import app.database as db_module
    from app.services import company_service

    book = companies.open(companies.a)
    path = tmp_path / "backups"
    path.mkdir()
    monkeypatch.setattr(
        backup_service, "DATABASE_URL", "sqlite:///" + book.path.as_posix()
    )
    monkeypatch.setattr(backup_service, "BACKUP_DIR", path)
    monkeypatch.setattr(db_module, "engine", book.engine)
    monkeypatch.setattr(company_service, "sync_manifest_name", lambda name: None)
    invalid = path / "acme-signs_20260701_010101.db"
    _make_books(invalid, "Acme Signs", "other")
    assert client.post(RESTORE, json={"filename": invalid.name}).status_code == 409
    before = auth._company_id()
    with closing(sqlite3.connect(book.path)) as db:
        guards = db.execute(
            "SELECT name, sql FROM sqlite_master WHERE type='trigger' ORDER BY name"
        ).fetchall()
    assert guards
    from app.portfolio.models import Entity

    with book.Session() as db:
        db.add(Entity(code="E", name="Test Entity", revision=7))
        db.commit()
    good = _backup(client)
    result = client.post(RESTORE, json={"filename": good})
    assert result.status_code == 200, result.text
    with closing(sqlite3.connect(book.path)) as db:
        assert (
            guards
            == db.execute(
                "SELECT name, sql FROM sqlite_master WHERE type='trigger' ORDER BY name"
            ).fetchall()
        )
        assert (
            db.execute(
                "SELECT value FROM settings WHERE key='company_session_id'"
            ).fetchone()[0]
            != before
        )
        assert db.execute(
            "SELECT revision FROM re_entities WHERE code='E'"
        ).fetchone() == (8,)
        assert db.execute("PRAGMA quick_check").fetchall() == [("ok",)]


def test_safety_copy_verified_before_replace(books, client, monkeypatch):
    from app.routes import backups

    name = _backup(client)
    _change(books.live, "latest")
    original = backups.create_backup

    def corrupted(*args, **kwargs):
        safety = original(*args, **kwargs)
        (books.backups / safety["filename"]).write_bytes(b"corrupt backup")
        return safety

    monkeypatch.setattr(backups, "create_backup", corrupted)
    r = client.post(RESTORE, json={"filename": name})
    assert r.status_code == 500 and "verify the safety backup" in r.json()["detail"]
    assert _value(books.live) == "latest"
    assert client.get("/api/auth/status").json()["authenticated"]


def test_rollback_survives_partial_schema_replacement(books, client, monkeypatch):
    from app.routes import backups

    with closing(sqlite3.connect(books.live)) as db:
        db.execute(
            "CREATE TRIGGER before_change BEFORE UPDATE ON t BEGIN SELECT 1; END"
        )
    name = _backup(client)
    _change(books.live, "last edit")
    original = backups.restore_backup

    def partial(db, filename):
        if filename == name:
            with closing(sqlite3.connect(books.live)) as conn:
                conn.executescript(
                    "DROP TRIGGER before_change; UPDATE t SET v='partial';"
                )
            return {"success": False, "error": "Interrupted restore"}
        return original(db, filename)

    monkeypatch.setattr(backups, "restore_backup", partial)
    r = client.post(RESTORE, json={"filename": name})
    assert r.status_code == 500 and "Automatic recovery failed" not in r.text
    assert _value(books.live) == "last edit"
    with closing(sqlite3.connect(books.live)) as db:
        assert db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='trigger' AND name='before_change'"
        ).fetchone() == (1,)
