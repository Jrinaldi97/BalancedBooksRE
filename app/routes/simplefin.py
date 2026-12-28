# ============================================================================
# SimpleFIN bank feed routes — connect (claim), map accounts, sync.
#
# The user signs up for a SimpleFIN bridge themselves and pastes a setup
# token; we never hold a developer credential. All endpoints are
# session-authenticated (nothing here is webhook/public). Error messages
# are fixed strings from SimpleFINError — raw exception text never
# reaches a response.
# ============================================================================

import json
from datetime import date, datetime, timedelta, timezone

from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import Field
from app.schemas.common import StrictModel
from sqlalchemy.orm import Session

from app.database import get_db
from app.models.banking import BankAccount
from app.services import simplefin_service
from app.services.ofx_import import ConflictingBankIdentity
from app.services.settings_service import get_setting_raw, set_setting
from app.services.simplefin_service import SimpleFINError

router = APIRouter(prefix="/api/simplefin", tags=["simplefin"])


class ClaimRequest(StrictModel):
    setup_token: str


class MapRequest(StrictModel):
    mapping: dict[str, int]


class SyncRequest(StrictModel):
    # Reach back this many months rather than from the last sync: brings in
    # the older history a SimpleFIN server keeps. Transactions already
    # imported are skipped as on any sync.
    history_months: Optional[int] = Field(
        default=None, ge=1, le=simplefin_service.MAX_HISTORY_MONTHS
    )


def _connected(db: Session) -> str:
    access_url = get_setting_raw(db, "simplefin_access_url") or ""
    if not access_url:
        raise HTTPException(status_code=400, detail="SimpleFIN is not connected")
    return access_url


@router.get("/status")
def status(db: Session = Depends(get_db)):
    access_url = get_setting_raw(db, "simplefin_access_url") or ""
    try:
        cache = json.loads(get_setting_raw(db, "simplefin_accounts_cache") or "[]")
    except ValueError:
        cache = []
    return {
        "connected": bool(access_url),
        "last_sync": get_setting_raw(db, "simplefin_last_sync") or "",
        "account_map": simplefin_service.parse_account_map(
            get_setting_raw(db, "simplefin_account_map") or "{}"
        ),
        # Old caches predate label masking. Refresh their display on read
        # without writing or changing any bridge-to-bank account mappings.
        "accounts": (
            [
                simplefin_service.display_account(account)
                for account in cache
                if isinstance(account, dict)
            ]
            if isinstance(cache, list)
            else []
        ),
    }


@router.post("/claim")
def claim(payload: ClaimRequest, db: Session = Depends(get_db)):
    """Exchange a one-time setup token for the permanent access URL."""
    try:
        access_url = simplefin_service.claim_access_url(payload.setup_token)
        data = simplefin_service.fetch_accounts(access_url)
    except SimpleFINError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    accounts = simplefin_service.account_summaries(data)
    set_setting(db, "simplefin_access_url", access_url)
    set_setting(db, "simplefin_accounts_cache", json.dumps(accounts))
    set_setting(db, "simplefin_account_map", "{}")
    set_setting(db, "simplefin_last_sync", "")
    db.commit()
    return {"connected": True, "accounts": accounts}


@router.post("/map")
def save_mapping(payload: MapRequest, db: Session = Depends(get_db)):
    """Store which bridge account feeds which SlowBooks bank account."""
    _connected(db)
    clean: dict[str, int] = {}
    for sf_id, bank_account_id in payload.mapping.items():
        if not bank_account_id:
            continue  # unmapped rows are simply omitted
        ba = db.query(BankAccount).filter(BankAccount.id == bank_account_id).first()
        if not ba:
            raise HTTPException(
                status_code=404, detail=f"Bank account {bank_account_id} not found"
            )
        clean[str(sf_id)] = int(bank_account_id)
    set_setting(db, "simplefin_account_map", json.dumps(clean))
    db.commit()
    return {"account_map": clean}


@router.post("/sync")
def sync(payload: Optional[SyncRequest] = None, db: Session = Depends(get_db)):
    """Pull transactions for every mapped account through dedup + rules.
    With history_months, from that many months back to today, fetched in
    slices the SimpleFIN Bridge accepts."""
    access_url = _connected(db)
    account_map = simplefin_service.parse_account_map(
        get_setting_raw(db, "simplefin_account_map") or "{}"
    )
    if not account_map:
        raise HTTPException(
            status_code=400,
            detail="Map at least one SimpleFIN account to a bank account first",
        )

    history = payload.history_months if payload else None
    last_sync_raw = get_setting_raw(db, "simplefin_last_sync") or ""
    if history:
        start = simplefin_service.months_before(date.today(), history)
    elif last_sync_raw:
        try:
            last = date.fromisoformat(last_sync_raw[:10])
            start = last - timedelta(days=simplefin_service.RESYNC_OVERLAP_DAYS)
        except ValueError:
            start = date.today() - timedelta(days=simplefin_service.FIRST_SYNC_DAYS)
    else:
        start = date.today() - timedelta(days=simplefin_service.FIRST_SYNC_DAYS)

    try:
        if history:
            # through today: the protocol's end-date is exclusive
            data = simplefin_service.fetch_history(
                access_url, start, date.today() + timedelta(days=1)
            )
        else:
            data = simplefin_service.fetch_accounts(access_url, start_date=start)
    except SimpleFINError as exc:
        raise HTTPException(status_code=502, detail=str(exc))

    try:
        result = simplefin_service.sync_accounts(db, data, account_map)
    except ConflictingBankIdentity as problem:
        db.rollback()
        raise HTTPException(status_code=409, detail=problem.user_text) from None
    result["since"] = start.isoformat()
    set_setting(
        db,
        "simplefin_accounts_cache",
        json.dumps(simplefin_service.account_summaries(data)),
    )
    set_setting(
        db,
        "simplefin_last_sync",
        datetime.now(timezone.utc).isoformat(timespec="seconds"),
    )
    db.commit()
    return result


@router.post("/disconnect")
def disconnect(db: Session = Depends(get_db)):
    """Forget the access URL, mapping, and cache. Imported rows stay."""
    set_setting(db, "simplefin_access_url", "")
    set_setting(db, "simplefin_account_map", "{}")
    set_setting(db, "simplefin_accounts_cache", "[]")
    set_setting(db, "simplefin_last_sync", "")
    db.commit()
    return {"connected": False}
