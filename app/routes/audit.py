# ============================================================================
# Audit Log Routes — read-only viewer for audit trail
# ============================================================================

from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy.orm import Session
from sqlalchemy import func as sqlfunc, literal_column

from app.database import get_db
from app.models.audit import AuditLog
from app.routes._roles import is_admin
from app.schemas.audit import AuditLogResponse
from app.services.audit_redaction import without_hr_rows

router = APIRouter(prefix="/api/audit", tags=["audit"])


_ACTION_KEY = (
    "CASE audit_log.action WHEN 'INSERT' THEN 0 WHEN 'UPDATE' THEN 1 "
    "ELSE audit_log.action END"
)
_ACTION_INDEX = (
    "CREATE INDEX ix_audit_log_action_code ON audit_log("
    + _ACTION_KEY.replace("audit_log.", "")
    + ", record_id)"
)


def _filter_action(db, query, action, record_id=None):
    """Keep ordinary equality, or stop if even the unfiltered key is absent."""
    query = query.filter(AuditLog.action == action)
    if db.get_bind().dialect.name != "sqlite" or db.new or db.dirty or db.deleted:
        return query

    # CASE does not inherit a custom collation or affinity. Keep ordinary
    # equality on older or customized tables, including a namesake index.
    conn = db.connection()
    compatible = conn.exec_driver_sql(
        "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='audit_log' "
        "AND instr(upper(sql),'COLLATE')=0 "
        "AND EXISTS (SELECT 1 FROM pragma_table_info('audit_log') "
        "WHERE name='action' AND upper(type) IN ('TEXT','VARCHAR(10)')) "
        "AND EXISTS (SELECT 1 FROM sqlite_schema WHERE type='index' "
        "AND name='ix_audit_log_action_code' AND sql=?)",
        (_ACTION_INDEX,),
    ).scalar()
    if not compatible:
        return query

    # With a specific record, use both columns of the index. The single-column
    # record index still serves review history in row ID order.
    code = {"INSERT": 0, "UPDATE": 1}.get(action, action)
    if record_id is None:
        # For a frequent action, timestamp order avoids sorting millions of
        # matches. Look for 1,024 matches overall and 8 in the last 512 IDs.
        # The sample only chooses a plan. It never bounds the returned rows.
        frequency = conn.exec_driver_sql(
            "SELECT CASE WHEN NOT EXISTS (SELECT 1 FROM audit_log "
            f"WHERE {_ACTION_KEY}=?) THEN -1 "
            f"WHEN NOT EXISTS (SELECT 1 FROM audit_log WHERE {_ACTION_KEY}=? "
            "LIMIT 1 OFFSET 1023) THEN 0 "
            "ELSE EXISTS (SELECT 1 FROM audit_log "
            "WHERE id>(SELECT max(id)-512 FROM audit_log) AND action=? "
            "LIMIT 1 OFFSET 7) END",
            (code, code, action),
        ).scalar_one()
        if frequency < 0:
            return None
        if frequency:
            return query
    return query.filter(literal_column(_ACTION_KEY) == code)


@router.get("", response_model=list[AuditLogResponse])
def list_audit_logs(
    request: Request,
    table_name: str = None,
    action: str = None,
    record_id: Annotated[int | None, Query(ge=-(2**63), le=2**63 - 1)] = None,
    start_date: date = None,
    end_date: date = None,
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0, le=2**63 - 1),
    db: Session = Depends(get_db),
):
    q = db.query(AuditLog)
    if action:
        q = _filter_action(db, q, action, record_id)
        if q is None:
            return []
    # an employee's or a pay run's snapshot is an administrator's to read,
    # as the record itself is
    if not is_admin(request):
        q = without_hr_rows(q, AuditLog.table_name)
    if table_name:
        q = q.filter(AuditLog.table_name == table_name)
    if record_id is not None:
        q = q.filter(AuditLog.record_id == record_id)
    if start_date:
        q = q.filter(sqlfunc.date(AuditLog.timestamp) >= start_date)
    if end_date:
        q = q.filter(sqlfunc.date(AuditLog.timestamp) <= end_date)
    # rows written before 2.24.0 carry hashes and secret settings in their
    # snapshots: redacted on the way out (NEW-148)
    from app.services.audit_redaction import redact_row

    return [
        redact_row(row)
        for row in q.order_by(AuditLog.timestamp.desc(), AuditLog.id.desc())
        .offset(offset)
        .limit(limit)
    ]


@router.get("/tables")
def list_audited_tables(request: Request, db: Session = Depends(get_db)):
    """Get list of tables that have audit entries."""
    q = db.query(AuditLog.table_name)
    if not is_admin(request):
        q = without_hr_rows(q, AuditLog.table_name)
    tables = q.distinct().order_by(AuditLog.table_name).all()
    return [t[0] for t in tables]
