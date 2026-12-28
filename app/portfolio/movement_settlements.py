"""Identify provisional noncash adjustments without certifying their accounting."""

from collections import defaultdict

from sqlalchemy import func, select
from sqlalchemy.orm import aliased

from app.models.transactions import Transaction, TransactionLine
from app.portfolio import models as m
from app.portfolio.schemas import MAX_ID
from app.portfolio.service import cents


def _record_id(value):
    return type(value) is int and 0 < value <= MAX_ID


def _repayments(db, account_id, issuer_ids):
    issuer = aliased(m.BankObservation)
    bank = aliased(m.BankObservation)
    activity = m.CardActivity
    reversal = aliased(m.CardActivity)
    returned = (
        select(func.sum(reversal.amount_cents))
        .where(reversal.parent_id == activity.id, reversal.kind == "repayment_return")
        .correlate(activity)
        .scalar_subquery()
    )
    return (
        db.query(
            activity.observation_id,
            activity.bank_observation_id,
            activity.card_id,
            activity.amount_cents,
            activity.id,
            returned.label("returned_cents"),
        )
        .join(m.CardIdentity, m.CardIdentity.id == activity.card_id)
        .join(issuer, issuer.id == activity.observation_id)
        .join(bank, bank.id == activity.bank_observation_id)
        .join(m.AccountScope, m.AccountScope.account_id == bank.account_id)
        .filter(
            activity.kind == "repayment",
            activity.observation_id.in_(issuer_ids),
            m.CardIdentity.account_id == account_id,
            issuer.account_id == account_id,
            m.AccountScope.role == "bank",
            issuer.status == "posted",
            bank.status == "posted",
            issuer.event_id.isnot(None),
            bank.event_id.isnot(None),
            issuer.amount_cents == activity.amount_cents,
            bank.amount_cents == -activity.amount_cents,
            activity.amount_cents > 0,
        )
    )


def provisional_settlements(db, account_id, candidates):
    """A label alone cannot turn a cash movement into a noncash adjustment.

    Require an explicit non-issuer source and inspect every leg of the event.
    Keep the net amount in the physical ledger and the discrepancy list. A
    linked repayment is a separate record, never applied a second time.
    """
    results = {}
    for start in range(0, len(candidates), 400):
        batch = candidates[start : start + 400]
        events = {
            eid: (day, amount, src)
            for eid, day, amount, _, src, _ in batch
            if src.get("observed_issuer_activity") is False
        }
        if not events:
            continue
        lines = defaultdict(list)
        for eid, day, aid, role, _, debit, credit in (
            db.query(
                m.JournalScope.event_id,
                Transaction.date,
                TransactionLine.account_id,
                m.AccountScope.role,
                TransactionLine.id,
                TransactionLine.debit,
                TransactionLine.credit,
            )
            .select_from(m.JournalScope)
            .join(Transaction, Transaction.id == m.JournalScope.transaction_id)
            .join(TransactionLine, TransactionLine.transaction_id == Transaction.id)
            .outerjoin(
                m.AccountScope, m.AccountScope.account_id == TransactionLine.account_id
            )
            .filter(m.JournalScope.event_id.in_(events))
        ):
            lines[eid].append((day, aid, role, cents(debit), cents(credit)))

        issuer_ids = {
            src.get("settlement_payment_observation_id")
            for _, _, src in events.values()
            if _record_id(src.get("settlement_payment_observation_id"))
        }
        payments = (
            {r.observation_id: r for r in _repayments(db, account_id, issuer_ids)}
            if issuer_ids
            else {}
        )
        for eid, (day, amount, src) in events.items():
            if any(
                d != day
                or not role
                or role == "bank"
                or (role == "credit_card" and aid != account_id)
                for d, aid, role, _, _ in lines[eid]
            ):
                continue
            debit = sum(dr for _, aid, _, dr, _ in lines[eid] if aid == account_id)
            credit = sum(cr for _, aid, _, _, cr in lines[eid] if aid == account_id)
            if debit - credit != amount or sum(dr - cr for *_, dr, cr in lines[eid]):
                continue
            detail = {
                "card_debit_cents": debit,
                "card_credit_cents": credit,
                "requires_accounting_review": True,
                "follow_up": "Check the issuer history, settlement terms and offset classifications. This adjustment is not a payment.",
            }
            docs = src.get("document_ids")
            if (
                isinstance(docs, list)
                and 0 < len(docs) <= 100
                and all(map(_record_id, docs))
            ):
                detail["source_document_ids"] = docs
            issuer_id = src.get("settlement_payment_observation_id")
            bank_id = src.get("bank_payment_observation_id")
            card_id = src.get("card_id")
            if all(map(_record_id, (issuer_id, bank_id, card_id))):
                payment = payments.get(issuer_id)
                if (
                    payment
                    and payment.bank_observation_id == bank_id
                    and payment.card_id == card_id
                ):
                    detail["separate_repayment"] = {
                        "card_activity_id": payment.id,
                        "issuer_observation_id": issuer_id,
                        "bank_observation_id": bank_id,
                        "amount_cents": payment.amount_cents,
                        "returned_cents": payment.returned_cents or 0,
                    }
            results[eid] = detail
    return results
