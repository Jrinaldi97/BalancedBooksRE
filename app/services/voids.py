"""Resolve a reversal to the ledger entry it cancelled (SlowBooks #448).

Bank entries and other bare postings use the journal ID. A payment, bill
or other document uses its own ID, which can coincide with an unrelated
journal ID. The document in that case supplies the posting ID.
"""

from sqlalchemy import select, union_all
from sqlalchemy.orm import Session

from app.models.bills import Bill, BillPayment
from app.models.credit_memos import CreditMemo
from app.models.in_kind import InKindGift
from app.models.invoices import Invoice
from app.models.job_costing import JobCost
from app.models.nonprofit import FunctionalAllocation, RestrictionRelease
from app.models.payments import Payment
from app.models.transactions import Transaction
from app.models.vendor_credits import VendorCredit

TRANSACTION_KEYED_VOIDS = frozenset(
    {
        "expense_void",
        "manual_void",
        "bank_entry_void",
        "deposit_void",
        "cc_charge_void",
        "transfer_void",
        "qbo_ledger_void",
        "qbo_journal_void",
        "payment_apply_void",
        "qbo_cogs_void",
    }
)
DOCUMENT_KEYED_VOIDS = {
    "payment_void": Payment,
    "bill_payment_void": BillPayment,
    "invoice_void": Invoice,
    "bill_void": Bill,
    "credit_memo_void": CreditMemo,
    "vendor_credit_void": VendorCredit,
    "job_cost_void": JobCost,
    "in_kind_gift_void": InKindGift,
    "restriction_release_void": RestrictionRelease,
    "functional_allocation_void": FunctionalAllocation,
}


def _reversed_postings():
    # Read the reversals together. Resolve each document by primary key
    # and restrict the result to the requested postings in the database.
    reversals = (
        select(Transaction.source_type, Transaction.source_id)
        .where(
            Transaction.source_type.in_(
                TRANSACTION_KEYED_VOIDS | DOCUMENT_KEYED_VOIDS.keys()
            ),
            Transaction.source_id.is_not(None),
        )
        .cte("reversals")
    )
    kind, key = reversals.c.source_type, reversals.c.source_id
    return union_all(
        select(key.label("posting_id")).where(kind.in_(TRANSACTION_KEYED_VOIDS)),
        *(
            select(model.transaction_id)
            .join(reversals, model.id == key)
            .where(kind == source_type)
            for source_type, model in DOCUMENT_KEYED_VOIDS.items()
        ),
    ).subquery()


_REVERSED = _reversed_postings()


def not_voided(posting_id):
    """SQL predicate for a posting without a reversal.

    A document imported without a local journal has no posting ID. A NULL
    in NOT IN would hide every unrelated live posting.
    """
    posting = _REVERSED.c.posting_id
    return ~posting_id.in_(select(posting).where(posting.is_not(None)))


def voided_transaction_ids(db: Session, txn_ids) -> set[int]:
    """Return only requested postings with a recorded reversal."""
    ids = {int(i) for i in txn_ids}
    if not ids:
        return set()
    posting = _REVERSED.c.posting_id
    # A whole register can exceed SQLite's statement parameter limit.
    # Reversals are usually a small subset, so intersect those IDs once.
    if len(ids) > 500:
        return ids.intersection(db.scalars(select(posting)))
    return set(db.scalars(select(posting).where(posting.in_(ids))))


def payment_reversed(db: Session, payment: Payment | BillPayment) -> bool:
    """An older journal void could reverse the posting alone (#661)."""
    return bool(
        payment.is_voided
        or (
            payment.transaction_id
            and voided_transaction_ids(db, [payment.transaction_id])
        )
    )
