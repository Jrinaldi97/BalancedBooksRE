"""An employee's or a pay run's snapshot in the audit log is an
administrator's to read, as the record itself is: a bookkeeper or an
read-only user reading the log or its table list
gets the books' rows and none of HR's or payroll's."""

import secrets

import pytest

from app.models.audit import AuditLog
from app.models.users import ROLE_READONLY, ROLE_ADMIN, ROLE_BOOKKEEPER
from app.services.audit_redaction import HR_TABLES
from tests.test_rbac_users import _login_as, _mk_user

EMPLOYEE = {
    "first_name": "Pat",
    "last_name": "Doe",
    "ssn_last_four": "4321",
    "pay_type": "salary",
    "pay_rate": "98765.00",
    "address1": "1 Home St",
}


def _books(client, db_session):
    """An employee and a customer, each with its audit row; a row for every
    other HR table, as a company with payroll has."""
    assert client.post("/api/employees", json=EMPLOYEE).status_code in (200, 201)
    assert client.post("/api/customers", json={"name": "Acme"}).status_code in (
        200,
        201,
    )
    for table in sorted(HR_TABLES - {"employees"}):
        db_session.add(
            AuditLog(
                table_name=table,
                record_id=1,
                action="INSERT",
                new_values={"id": 1, "amount": "98765.00"},
            )
        )
    db_session.commit()


def _sign_in(client, db_session, role):
    word = secrets.token_urlsafe(16)
    _mk_user(db_session, f"u-{role}", word, role)
    _login_as(client, f"u-{role}", word)


@pytest.mark.parametrize("role", [ROLE_BOOKKEEPER])
def test_another_role_reads_no_hr_row(client, db_session, role):
    _books(client, db_session)
    _sign_in(client, db_session, role)
    for table in sorted(HR_TABLES):
        assert client.get("/api/audit", params={"table_name": table}).json() == []
    rows = client.get("/api/audit", params={"limit": 500}).json()
    assert rows and not [r for r in rows if r["table_name"] in HR_TABLES]
    assert "customers" in {r["table_name"] for r in rows}
    # by its record number alone, the employee's row is not given either
    by_id = client.get("/api/audit", params={"record_id": 1, "limit": 500}).json()
    assert not [r for r in by_id if r["table_name"] in HR_TABLES]
    assert "98765" not in client.get("/api/audit", params={"limit": 500}).text
    tables = client.get("/api/audit/tables").json()
    assert "customers" in tables and not set(tables) & HR_TABLES


def test_an_administrator_reads_them_as_before(client, db_session):
    _books(client, db_session)
    rows = client.get("/api/audit", params={"table_name": "employees"}).json()
    assert rows and rows[0]["new_values"]["first_name"] == "Pat"
    assert HR_TABLES <= set(client.get("/api/audit/tables").json())
    _sign_in(client, db_session, ROLE_ADMIN)
    assert client.get("/api/audit", params={"table_name": "pay_stubs"}).json()


@pytest.mark.parametrize("role", [ROLE_BOOKKEEPER])
def test_an_employees_documents_are_left_out_too(client, db_session, role):
    """An employee's W-4 and a customer's attachment share two tables: the
    employee's rows are an administrator's, the other's are the books',
    whether the document is still on file, was renamed, or is gone."""
    from app.models.attachments import Attachment
    from app.services import file_store

    _books(client, db_session)
    kept = file_store.add_attachment(
        db_session,
        entity_type="employee",
        entity_id=1,
        filename="w4-pat-doe.pdf",
        content_type="application/pdf",
        data=b"%PDF-1.4 w4",
        employee_id=1,
        doc_category="w4",
    )
    gone = file_store.add_attachment(
        db_session,
        entity_type="employee",
        entity_id=1,
        filename="i9-pat-doe.pdf",
        content_type="application/pdf",
        data=b"%PDF-1.4 i9",
        employee_id=1,
        doc_category="i9",
    )
    file_store.add_attachment(
        db_session,
        entity_type="customer",
        entity_id=1,
        filename="acme-contract.pdf",
        content_type="application/pdf",
        data=b"%PDF-1.4 contract",
    )
    db_session.commit()
    kept.filename = "w4-renamed-doe.pdf"  # a change's snapshot holds one field
    db_session.commit()
    db_session.delete(db_session.get(Attachment, gone.id))
    db_session.commit()

    whole = client.get("/api/audit", params={"limit": 500}).text
    for name in ("w4-pat-doe", "w4-renamed-doe", "i9-pat-doe", "acme-contract"):
        assert name in whole
    _sign_in(client, db_session, role)
    theirs = client.get("/api/audit", params={"limit": 500}).text
    assert "acme-contract" in theirs
    for name in ("w4-pat-doe", "w4-renamed-doe", "i9-pat-doe", "employee_document"):
        assert name not in theirs
    for table in ("attachments", "stored_files"):
        rows = client.get("/api/audit", params={"table_name": table}).text
        assert "doe" not in rows and "acme-contract" in rows


def test_readonly_still_has_no_audit_access(client, db_session):
    _sign_in(client, db_session, ROLE_READONLY)
    for path in ("/api/audit", "/api/audit/tables"):
        assert client.get(path).status_code == 403
