# ============================================================================
# Backup/Restore Routes — accessible from settings page
# Feature 11: Create, list, download, restore backups
# ============================================================================


import logging
from contextlib import nullcontext

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session
from app.schemas.common import StrictModel
from typing import Optional

from app.database import get_db
from app.routes._roles import require_admin
from app.services import backup_service
from app.services.restore_guard import desktop_gate
from app.services.backup_service import (
    PRE_RESTORE_TAG,
    create_backup,
    restore_backup,
)

router = APIRouter(prefix="/api/backups", tags=["backups"])
logger = logging.getLogger(__name__)


class BackupCreate(StrictModel):
    notes: Optional[str] = None


class RestoreRequest(StrictModel):
    filename: str
    # A backup that belongs to another company is refused (409, code
    # "other_company") unless the person has confirmed it a second time.
    allow_other_company: bool = False


@router.get("")
def list_backups(db: Session = Depends(get_db)):
    """This company's backups whose files still exist on disk. The folder is
    shared by every company on the machine; another company's backups are
    not listed (explore 2.17.3, macbase1 F25)."""
    return backup_service.list_company_backups(db)


@router.post("")
def make_backup(data: BackupCreate = BackupCreate(), db: Session = Depends(get_db)):
    result = create_backup(db, notes=data.notes)
    if not result.get("success"):
        raise HTTPException(
            status_code=500, detail=result.get("error", "Backup failed")
        )
    return result


def _company_backup_path(db: Session, filename: str):
    """A path for one of THIS company's listed backups, else a 404. The
    listing is the system of record for what may be served;
    backup_path() (basename + allow-list + normpath containment) is the
    sanitizer static analyzers recognise (CodeQL py/path-injection)."""
    filepath = backup_service.backup_path(filename)
    if filepath is None:
        raise HTTPException(status_code=400, detail="Invalid filename")
    listed = {b["filename"] for b in backup_service.list_company_backups(db)}
    if filepath.name not in listed or not filepath.exists():
        raise HTTPException(status_code=404, detail="Backup file not found")
    return filepath


@router.get("/download/{filename}")
def download_backup(filename: str, request: Request, db: Session = Depends(get_db)):
    # A backup is the whole company: every record, the sign-ins' password
    # hashes, the encrypted keys, and the payroll and HR records only an
    # administrator may read. Any role could download it (2.18.0 gate: a
    # read-only sign-in took the whole database).
    require_admin(request)
    filepath = _company_backup_path(db, filename)
    return FileResponse(
        str(filepath), filename=filepath.name, media_type="application/octet-stream"
    )


@router.post("/restore")
def restore(data: RestoreRequest, request: Request, db: Session = Depends(get_db)):
    """Replace this company's books with a backup.

    Refused, with nothing changed: a name that is not a backup file (400),
    a file that is not there (404), another company's backup unless
    confirmed again (409 "other_company" — every company's backups share
    one folder, and this used to copy any of them over the open company),
    and a copy made by a newer version this one cannot open (409
    "newer_version"). Otherwise a safety backup of the books as they are is
    taken first, and named in the answer, so a restore can be undone."""
    filepath = backup_service.backup_path(data.filename)
    if filepath is None:
        raise HTTPException(status_code=400, detail="Invalid filename")
    if not filepath.exists():
        raise HTTPException(
            status_code=404, detail=f"Backup file not found: {filepath.name}"
        )

    # A QuickBooks Online import runs in the background and goes on writing,
    # with the accounts and mappings it has read, into whatever books are
    # there: replacing them under it would mix its writes into the backup.
    from app.services import qbo_import_runs

    importing = qbo_import_runs.store_for(db).latest()["run"]
    if importing and importing["status"] in qbo_import_runs.ACTIVE:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "qbo_import_running",
                "message": (
                    "A QuickBooks Online import is still running for this "
                    "company. Restore when it has finished; the QuickBooks "
                    "Online page shows its progress."
                ),
            },
        )

    try:
        local = backup_service._is_sqlite()
        with desktop_gate.replace() if local else nullcontext():
            if local:
                from app.portfolio.operation_models import AgentOperation

                if (
                    db.query(AgentOperation.key)
                    .filter(AgentOperation.status.in_(("accepted", "running")))
                    .first()
                ):
                    raise HTTPException(
                        409,
                        detail={
                            "code": "operation_pending",
                            "message": "Recover or finish pending portfolio operations before restoring.",
                        },
                    )
            with backup_service.checked_restore(filepath):
                result = _restore_checked(db, data, filepath)
            if local:
                request.session.clear()
            return result
    except backup_service.InvalidBackup as exc:
        raise HTTPException(
            409,
            detail={
                "code": "not_a_backup",
                "message": "Select a complete, readable company backup. Nothing was restored.",
            },
        ) from exc


def _restore_checked(db, data, filepath):
    other = backup_service.other_company(db, filepath.name)
    if other and not data.allow_other_company:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "other_company",
                "message": (
                    f"This backup holds the books of {other['backup_company']}, "
                    f"not {other['current_company']}. Restoring it would replace "
                    f"{other['current_company']}'s books with it. (If you renamed "
                    "this company since the backup was made, it is yours.)"
                ),
                **other,
            },
        )
    newer = backup_service.backup_revision_problem(filepath.name)
    if newer:
        raise HTTPException(
            status_code=409, detail={"code": "newer_version", "message": newer}
        )

    # Restore overwrites the entire database — leave a breadcrumb BEFORE the
    # operation. The audit_log itself may be replaced by the restore, so this
    # row records intent in the CURRENT (pre-restore) DB; pair it with the
    # backup-file's own contents for the full picture. Committed immediately
    # so it survives even if the restore process aborts mid-way — and so the
    # safety backup below carries it. After the restore succeeds the restored
    # company receives its own completion record in a fresh session.
    from app.services.audit import log_event

    log_event(
        db,
        table_name="backups",
        record_id=0,
        action="RESTORE",
        new_values={"filename": filepath.name},
        source="admin",
    )
    db.commit()

    safety = create_backup(
        db,
        notes=f"Taken automatically just before restoring {filepath.name}",
        backup_type="pre-restore",
        tag=PRE_RESTORE_TAG,
    )
    if not safety.get("success"):
        raise HTTPException(
            status_code=500,
            detail=(
                "Nothing was restored: a safety backup of the books as they are "
                "could not be made first. " + str(safety.get("error") or "")
            ).strip(),
        )

    # Pin and verify the recovery copy while the original schema is
    # still available. A failed upgrade can leave incompatible tables
    # or triggers in the destination, which must not block rollback.
    recovery = backup_service.backup_path(safety["filename"])
    if recovery is None:
        raise HTTPException(
            500, detail="Could not open the safety backup. Nothing was restored."
        )
    try:
        with backup_service.checked_restore(recovery):
            return _replace_from_snapshot(db, filepath, safety)
    except backup_service.InvalidBackup as exc:
        raise HTTPException(
            500, detail="Could not verify the safety backup. Nothing was restored."
        ) from exc


def _replace_from_snapshot(db, filepath, safety):
    result = restore_backup(db, filepath.name)
    if not result.get("success"):
        # Map the service's error string to the right HTTP code so a missing
        # backup file is a 404 (operator can fix it) and a bad name is a 400,
        # rather than every failure looking like an unhelpful 500.
        err = result.get("error", "Restore failed")
        if "Invalid filename" in err:
            status_code = 400
        elif "not found" in err.lower():
            status_code = 404
        else:
            status_code = 500
            # A copy that failed part-way must not be left in place: put the
            # books back from the safety copy, and say where it is either way.
            rollback = restore_backup(db, safety["filename"])
            if not rollback.get("success"):
                err += " Automatic recovery failed. Stop using this company."
            err = (
                f"{err} Your books as they were are in the safety backup "
                f"{safety['filename']}."
            )
        raise HTTPException(status_code=status_code, detail=err)

    upgraded = backup_service.bring_restored_books_up_to_date()
    if upgraded.get("success") and backup_service._is_sqlite():
        from app.services.auth import end_sign_ins_after_restore

        try:
            end_sign_ins_after_restore()
        except Exception:
            logger.exception("Failed to rotate the restored company identity")
            upgraded = {"success": False, "error": "Could not reset sign-ins."}
    if not upgraded.get("success"):
        rollback = restore_backup(db, safety["filename"])
        state = (
            "Your books are as they were before the restore"
            if rollback.get("success")
            else "Automatic recovery failed. Stop using this company and recover the safety backup"
        )
        raise HTTPException(
            status_code=500,
            detail=f"{upgraded.get('error')} {state} (safety backup {safety['filename']}).",
        )
    # The books now carry the backup's company name. The company list (the
    # picker) kept the name from before the restore, so a backup made before
    # a rename left the two disagreeing until the next start (2.18.0 gate,
    # skytech N4). Same rule as a rename in Settings: the books' name wins.
    restored_name = backup_service.read_backup_facts(filepath.name).get("company_name")
    if restored_name:
        from app.services.company_service import sync_manifest_name

        try:
            sync_manifest_name(restored_name)
        except OSError:
            # the books are restored; the list catches up at the next start
            logger.exception("Could not rename the company list entry")
    if not _record_completed_restore(db, filepath.name, safety["filename"]):
        result["audit_warning"] = (
            "Restore succeeded, but the completion entry could not be saved "
            "to the restored audit log. Keep the safety backup."
        )
    return {**result, "safety_backup": safety["filename"]}


def _record_completed_restore(db, filename, safety_backup):
    """Write into the replaced database only after all recovery checks pass."""
    import app.database as database
    from app.services.audit import _actor, log_event

    try:
        with database.SessionLocal() as restored:
            restored.info["acting_username"] = _actor(db)
            log_event(
                restored,
                table_name="backups",
                record_id=0,
                action="RESTORE",
                new_values={"filename": filename, "safety_backup": safety_backup},
                source="restore",
            )
            restored.commit()
        return True
    except Exception as exc:
        # Do not invite a second replacement by failing a completed restore.
        logger.warning(
            "Could not write the completed restore to the audit log (%s)",
            type(exc).__name__,
        )
        return False
