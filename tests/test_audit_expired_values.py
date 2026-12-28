"""A second flush must preserve stored, expired and private before values."""

from datetime import datetime
from sqlalchemy import inspect
from app.models.saved_reports import SavedReport
from app.models.users import User
from app.models.audit import AuditLog
from app.services import audit


def test_nested_orm_json_is_masked_before_serializing_every_snapshot(db_session):
    db = db_session
    saved = SavedReport(
        name="Balance",
        report_type="balance_sheet",
        parameters={"filters": [{"token": "first-secret", "account_id": 7}]},
    )
    db.add(saved)
    db.flush()
    key = saved.id
    assert saved.parameters["filters"][0]["token"] == "first-secret"
    db.expire(saved)
    saved.parameters = [{"fields": {"api_key": "second-secret", "account_id": 8}}]
    db.flush()
    db.refresh(saved)
    assert saved.parameters[0]["fields"]["api_key"] == "second-secret"
    db.delete(saved)
    db.flush()
    db.flush()
    inserted, changed, deleted = (
        db.query(AuditLog)
        .filter_by(table_name="saved_reports", record_id=key)
        .order_by(AuditLog.id)
        .all()
    )
    initial = str({"filters": [{"token": "***", "account_id": 7}]})
    edited = str([{"fields": {"api_key": "***", "account_id": 8}}])
    assert (
        inserted.new_values["parameters"] == changed.old_values["parameters"] == initial
    )
    assert (
        changed.new_values["parameters"] == deleted.old_values["parameters"] == edited
    )


def _user(db):
    user = User(
        username="expired",
        display_name="Before",
        password_hash="old-value",
        role="readonly",
    )
    db.add(user)
    db.flush()
    db.flush()
    key = user.id
    db.expire(user)
    return key, user


def _updates(db, key):
    db.flush()
    db.flush()
    return (
        db.query(AuditLog)
        .filter_by(table_name="users", record_id=key, action="UPDATE")
        .order_by(AuditLog.id)
        .all()
    )


def test_expired_updates_keep_real_values_without_disclosing_secrets(db_session):
    db = db_session
    key, user = _user(db)
    assert "display_name" in inspect(user).expired_attributes
    user.display_name = "After"
    user.password_hash = "new-value"
    user.role = "readonly"
    user.last_login_at = datetime(2026, 1, 5)
    (row,) = _updates(db, key)
    assert (
        row.old_values["display_name"] == "Before"
        and row.new_values["display_name"] == "After"
    )
    assert row.old_values["password_hash"] == row.new_values["password_hash"] == "***"
    assert row.old_values["last_login_at"] is None
    assert "role" not in row.changed_fields
    db.expire(user)
    user.display_name = "After"
    user.last_login_at = datetime(2026, 1, 5)
    assert len(_updates(db, key)) == 1
    db.expire(user)
    user.display_name = "Third"
    assert _updates(db, key)[-1].old_values["display_name"] == "After"


def test_loaded_and_null_values_need_no_extra_select(db_session, monkeypatch):
    db = db_session
    key, user = _user(db)
    db.refresh(user)
    reads = []
    monkeypatch.setattr(audit, "_read_stored", lambda *args: reads.append("read"))
    user.display_name = "New"
    user.last_login_at = datetime(2026, 1, 1)
    (row,) = _updates(db, key)
    assert row.old_values == {"display_name": "Before", "last_login_at": None}
    assert not reads


def test_unavailable_before_value_never_prevents_save_or_leaks_secret(
    db_session, monkeypatch
):
    db = db_session
    key, user = _user(db)

    def unavailable(*args):
        raise RuntimeError("before value unavailable")

    monkeypatch.setattr(audit, "_read_stored", unavailable)
    user.display_name = "After"
    user.password_hash = "new-value"
    (row,) = _updates(db, key)
    assert row.old_values["display_name"] is None
    assert row.new_values["display_name"] == "After"
    assert row.new_values["password_hash"] == "***"
    db.refresh(user)
    assert user.display_name == "After"
