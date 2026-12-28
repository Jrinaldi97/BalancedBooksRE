"""Exercise both sides of restore with temporary, migrated SQLite company files."""

import json
import secrets
import sqlite3
from contextlib import closing

import pytest

import app.database as database
from app.services import audit, backup_service, company_service
from tests.test_backups_per_company import _backup
from tests.test_company_files import (
    companies as _companies,
    company_template as _template,
)

companies = _companies
company_template = _template
RESTORE = "/api/backups/restore"


@pytest.fixture
def snapshot(companies, client, monkeypatch, tmp_path):
    company = companies.open(companies.a)
    backups = tmp_path / "backups"
    backups.mkdir()
    monkeypatch.setattr(
        backup_service, "DATABASE_URL", "sqlite:///" + company.path.as_posix()
    )
    monkeypatch.setattr(backup_service, "BACKUP_DIR", backups)
    monkeypatch.setattr(database, "engine", company.engine)
    monkeypatch.setattr(company_service, "sync_manifest_name", lambda name: None)
    original = _backup(client)
    assert (
        client.put("/api/settings", json={"invoice_prefix": "LATER"}).status_code == 200
    )
    return company.path, backups, original


def _read(path):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        assert db.execute("PRAGMA quick_check").fetchall() == [("ok",)]
        rows = db.execute(
            "SELECT source, username, new_values, timestamp FROM audit_log "
            "WHERE action='RESTORE' AND table_name='backups' ORDER BY id"
        ).fetchall()
        later_edit = db.execute(
            "SELECT 1 FROM settings WHERE key='invoice_prefix' AND value='LATER'"
        ).fetchone()
    return [
        (source, actor, json.loads(data), stamp) for source, actor, data, stamp in rows
    ], bool(later_edit)


def test_restore_records_intent_and_success_in_the_correct_files(snapshot, client):
    served, backups, name = snapshot
    assert _read(served) == ([], True)
    result = client.post(RESTORE, json={"filename": name})
    assert result.status_code == 200 and "audit_warning" not in result.json()
    safety = result.json()["safety_backup"]
    (intent,), later = _read(backups / safety)
    (completed,), reverted = _read(served)
    assert later and not reverted
    assert intent[0] == "admin" and intent[2] == {"filename": name}
    assert completed[0] == "restore"
    assert completed[1] == intent[1] and completed[1] not in ("system", None)
    assert completed[2] == {"filename": name, "safety_backup": safety}
    assert completed[3] and intent[3]
    assert _read(backups / name) == ([], False)
    assert not client.get("/api/auth/status").json()["authenticated"]


def test_failed_restore_rolls_back_to_intent_only(snapshot, client, monkeypatch):
    served, _, name = snapshot
    monkeypatch.setattr(
        backup_service,
        "bring_restored_books_up_to_date",
        lambda: {"success": False, "error": "Synthetic upgrade failure"},
    )
    response = client.post(RESTORE, json={"filename": name})
    assert response.status_code == 500
    (intent,), later = _read(served)
    assert later and intent[0] == "admin"
    assert intent[2] == {"filename": name}


def test_completed_restore_survives_audit_write_failure(
    snapshot, client, monkeypatch, caplog
):
    served, backups, name = snapshot
    original = audit.log_event
    private = secrets.token_urlsafe(24)

    def fail_completion(db, *args, **kwargs):
        if kwargs.get("source") == "restore":
            raise sqlite3.OperationalError(private)
        return original(db, *args, **kwargs)

    monkeypatch.setattr(audit, "log_event", fail_completion)
    response = client.post(RESTORE, json={"filename": name})
    assert response.status_code == 200 and response.json()["success"] is True
    assert response.json()["audit_warning"] and "OperationalError" in caplog.text
    assert private not in response.text and private not in caplog.text
    assert _read(served) == ([], False)
    (intent,), later = _read(backups / response.json()["safety_backup"])
    assert later and intent[0] == "admin"
