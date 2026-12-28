# ============================================================================
# Manual Journal Entries — CRUD for hand-entered journal entries
# Feature: Allow users to create/view/void manual journal entries
# ============================================================================

from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import or_
from sqlalchemy.exc import StatementError
from sqlalchemy.orm import Session

from app.database import get_db
from app.models.transactions import Transaction
from app.models.accounts import Account
from app.models.qbo_mapping import QBOMapping
from app.schemas.journal import JournalEntryCreate, JournalEntryResponse
from app.services.accounting import create_journal_entry, reversing_lines
from app.services.bank_posting import assert_not_reconciled, release_statement_links
from app.services.closing_date import check_closing_date
from app.services.safe_errors import safe_message
from app.services.voids import voided_transaction_ids

router = APIRouter(prefix="/api/journal", tags=["journal"])

# The document's own void also updates allocations, status, deposit links
# and other source records. Reversing only its journal bypasses those checks
# and can reverse the same document twice (SlowBooks #661).
_VOID_AT_SOURCE = {
    "invoice": "invoice",
    "invoice_edit": "invoice",
    "payment": "payment",
    "payment_apply": "payment",
    "bill": "bill",
    "bill_edit": "bill",
    "bill_payment": "bill payment",
    "expense": "expense",
    "credit_memo": "credit memo",
    "vendor_credit": "vendor credit",
    "deposit": "deposit",
    "bank_entry": "bank entry",
    "transfer": "transfer",
    "cc_charge": "credit card charge",
    "in_kind_gift": "in-kind gift",
    "job_cost": "job cost",
    "functional_allocation": "functional allocation",
    "restriction_release": "restriction release",
}


def _line_dict(line, acct) -> dict:
    """One posted line with its account and every dimension, for the
    list and single-entry responses alike."""
    return {
        "id": line.id,
        "account_id": line.account_id,
        "account_name": acct.name if acct else "",
        "account_number": (acct.account_number or "") if acct else "",
        "debit": float(line.debit),
        "credit": float(line.credit),
        "description": line.description or "",
        "job_id": line.job_id,
        "class_id": line.class_id,
        "cost_code_id": line.cost_code_id,
        "function": line.function,
        "is_billable": bool(line.is_billable),
    }


@router.get("", response_model=list[JournalEntryResponse])
def list_journal_entries(source_type: str = None, db: Session = Depends(get_db)):
    q = db.query(Transaction)
    if source_type:
        q = q.filter(Transaction.source_type == source_type)
    else:
        # Older report imports stored journals as qbo_ledger. Show those
        # immediately, even before the direct JournalEntry import is rerun.
        report_journals = db.query(QBOMapping.slowbooks_id).filter(
            QBOMapping.entity_type == "ledger",
            or_(
                QBOMapping.qbo_id.like("Journal Entry:%"),
                QBOMapping.qbo_id.like("General Journal:%"),
                QBOMapping.qbo_id.like("JournalEntry:%"),
                QBOMapping.qbo_id.like("Journal:%"),
            ),
        )
        q = q.filter(
            or_(
                Transaction.source_type.in_(["manual", "qbo_journal"]),
                (Transaction.source_type == "qbo_ledger")
                & Transaction.id.in_(report_journals),
            )
        )
    entries = q.order_by(Transaction.date.desc()).all()
    accounts = {a.id: a for a in db.query(Account).all()}
    voided = voided_transaction_ids(db, (txn.id for txn in entries))
    results = []
    for txn in entries:
        lines_data = []
        for line in txn.lines:
            lines_data.append(_line_dict(line, accounts.get(line.account_id)))
        results.append(
            JournalEntryResponse(
                id=txn.id,
                date=txn.date,
                description=txn.description or "",
                reference=txn.reference or "",
                source_type=txn.source_type or "",
                lines=lines_data,
                total_debit=float(sum(line.debit for line in txn.lines)),
                total_credit=float(sum(line.credit for line in txn.lines)),
                voided=txn.id in voided,
            )
        )
    return results


@router.get("/{entry_id}", response_model=JournalEntryResponse)
def get_journal_entry(entry_id: int, db: Session = Depends(get_db)):
    txn = db.query(Transaction).filter(Transaction.id == entry_id).first()
    if not txn:
        raise HTTPException(status_code=404, detail="Journal entry not found")
    accounts = {a.id: a for a in db.query(Account).all()}
    lines_data = []
    for line in txn.lines:
        lines_data.append(_line_dict(line, accounts.get(line.account_id)))
    return JournalEntryResponse(
        id=txn.id,
        date=txn.date,
        description=txn.description or "",
        reference=txn.reference or "",
        source_type=txn.source_type or "",
        lines=lines_data,
        total_debit=float(sum(line.debit for line in txn.lines)),
        total_credit=float(sum(line.credit for line in txn.lines)),
        voided=txn.id in voided_transaction_ids(db, [txn.id]),
    )


@router.post("", response_model=JournalEntryResponse, status_code=201)
def create_manual_journal_entry(
    data: JournalEntryCreate, db: Session = Depends(get_db)
):
    check_closing_date(db, data.date)
    lines = []
    for line in data.lines:
        if line.debit == 0 and line.credit == 0:
            continue
        acct = db.query(Account).filter(Account.id == line.account_id).first()
        if not acct:
            raise HTTPException(
                status_code=404, detail=f"Account {line.account_id} not found"
            )
        lines.append(
            {
                "account_id": line.account_id,
                "debit": Decimal(str(line.debit)),
                "credit": Decimal(str(line.credit)),
                "description": line.description or "",
                "job_id": line.job_id,
                "class_id": line.class_id,
                "cost_code_id": line.cost_code_id,
                "is_billable": line.is_billable,
                **(
                    {"function": line.function}
                    if "function" in line.model_fields_set
                    else {}
                ),
            }
        )

    if not lines:
        raise HTTPException(status_code=400, detail="No valid lines")

    try:
        txn = create_journal_entry(
            db,
            data.date,
            data.description,
            lines,
            source_type="manual",
            reference=data.reference or "",
            class_id=data.class_id,
            job_id=data.job_id,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    db.commit()
    db.refresh(txn)
    return get_journal_entry(txn.id, db)


@router.post("/{entry_id}/void", response_model=JournalEntryResponse)
def void_journal_entry(entry_id: int, db: Session = Depends(get_db)):
    txn = db.query(Transaction).filter(Transaction.id == entry_id).first()
    if not txn:
        raise HTTPException(status_code=404, detail="Journal entry not found")
    if txn.source_type and txn.source_type.endswith("_void"):
        raise HTTPException(status_code=400, detail="Cannot void a reversal entry")
    from app.models.qbo_mapping import QBOMapping
    from app.services import qbo_documents

    if txn.id in voided_transaction_ids(db, [txn.id]):
        raise HTTPException(
            status_code=400, detail="This journal entry has already been voided."
        )
    if label := _VOID_AT_SOURCE.get(txn.source_type):
        raise HTTPException(
            status_code=400,
            detail=f"Void the {label} itself to reverse this posting with it.",
        )
    from_qbo = txn.source_type in {"qbo_ledger", "qbo_journal"}
    if from_qbo:
        # The QuickBooks Online import's posting of an invoice, sales receipt
        # or payment: voiding it voids the document, as voiding the document
        # would (its posting is reversed with it), so the two stay together.
        found = qbo_documents.document_of_posting(db, txn)
        if found is not None:
            from app.models.invoices import InvoiceStatus
            from app.routes.invoices.lifecycle import void_invoice
            from app.routes.payments import void_payment

            kind, document = found
            if kind == "payment":
                void_payment(document.id, db)
            else:
                if kind == "sales_receipt":
                    # Its payment's void voids the receipt too.
                    for alloc in list(document.payment_allocations):
                        if alloc.payment is not None and not alloc.payment.is_voided:
                            void_payment(alloc.payment_id, db)
                    db.refresh(document)
                if document.status != InvoiceStatus.VOID:
                    void_invoice(document.id, db)
            reversal = (
                db.query(Transaction)
                .filter(
                    Transaction.source_type == f"{txn.source_type}_void",
                    Transaction.source_id == txn.id,
                )
                .first()
            )
            return get_journal_entry(reversal.id if reversal else txn.id, db)

    assert_not_reconciled(txn)
    check_closing_date(db, txn.date)

    reverse_lines = reversing_lines(txn.lines)
    if reverse_lines:
        try:
            void_txn = create_journal_entry(
                db,
                txn.date,
                f"VOID: {txn.description or ''}",
                reverse_lines,
                # A QuickBooks Online import posting is reversed under its own
                # name, so a later import knows it was voided here.
                source_type=f"{txn.source_type}_void" if from_qbo else "manual_void",
                source_id=txn.id,
                reference=txn.reference,
                class_id=txn.class_id,
                job_id=txn.job_id,
            )
            release_statement_links(db, txn)
            if from_qbo:
                qbo_documents.mark_changed_here(
                    db,
                    *db.query(QBOMapping).filter(
                        QBOMapping.entity_type.in_(("ledger", "journal_entry")),
                        QBOMapping.slowbooks_id == txn.id,
                    ),
                )
            db.commit()
        except (ValueError, StatementError) as e:
            # A reversal that cannot be posted is a problem with the data
            # (out of balance, a closed period, a value the database
            # refuses), never a server fault: roll back so the entry is
            # left exactly as it was and answer 4xx with a sentence
            # instead of a bare 500.
            db.rollback()
            status = 400 if isinstance(e, ValueError) else 422
            raise HTTPException(
                status_code=status,
                detail="This journal entry could not be voided: "
                + safe_message(e, "void journal entry"),
            ) from e
        db.refresh(void_txn)
        return get_journal_entry(void_txn.id, db)

    raise HTTPException(status_code=400, detail="No lines to reverse")
