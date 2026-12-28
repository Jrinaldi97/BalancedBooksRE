"""Account-level operational summary inspired by SlowBooks #1322."""

from sqlalchemy import func, select, Integer, cast
from app.models.accounts import Account
from app.models.transactions import Transaction, TransactionLine
from app.portfolio import models as m
from app.portfolio.agent_exports import book_digest
from app.portfolio.reports import read_snapshot
from app.portfolio.service import fail, get


def bank_accounts(db, entity_id, after_id, limit, expected, as_of=None):
    read_snapshot(db)
    stamp = book_digest(db)
    if (after_id or expected is not None) and expected != stamp:
        fail("stale_export", "Restart the account overview")
    if entity_id is not None:
        get(db, m.Entity, entity_id)
    sc = m.AccountScope
    q = (
        db.query(
            sc.account_id,
            sc.role,
            sc.entity_id,
            m.Entity.name,
            Account.name,
            Account.is_active,
        )
        .select_from(sc)
        .join(m.Entity, m.Entity.id == sc.entity_id)
        .join(Account, Account.id == sc.account_id)
        .filter(sc.role.in_(["bank", "credit_card"]), sc.account_id > after_id)
    )
    if entity_id:
        q = q.filter(sc.entity_id == entity_id)
    page = q.order_by(sc.account_id).limit(limit + 1).all()
    ids = [r.account_id for r in page[:limit]]
    line = TransactionLine
    totals = dict(
        db.query(
            line.account_id,
            func.sum(
                cast(func.round(line.debit * 100), Integer)
                - cast(func.round(line.credit * 100), Integer)
            ),
        )
        .join(m.JournalScope, m.JournalScope.transaction_id == line.transaction_id)
        .join(Transaction, Transaction.id == line.transaction_id)
        .filter(line.account_id.in_(ids), Transaction.date <= as_of if as_of else True)
        .group_by(line.account_id)
        .all()
    )
    rec = m.Reconciliation
    reconciled = {
        row.account_id: row
        for row in db.query(
            rec.account_id, rec.id, rec.end, rec.ending_cents, rec.document_id
        )
        .filter(
            rec.account_id.in_(ids),
            rec.end <= as_of if as_of else True,
            ~rec.id.in_(select(m.ReconciliationRevision.supersedes_id)),
        )
        .order_by(rec.end, rec.id)
    }
    card = m.CardIdentity
    coverage = m.CardCoverage
    covered = {
        row.account_id: row
        for row in db.query(
            card.account_id,
            card.id.label("card_id"),
            coverage.id,
            coverage.end,
            coverage.ending_liability_cents.label("ending_cents"),
            coverage.document_id,
        )
        .join(coverage, coverage.card_id == card.id)
        .filter(
            card.account_id.in_(ids),
            coverage.end <= as_of if as_of else True,
            ~coverage.id.in_(
                select(coverage.supersedes_id).where(
                    coverage.supersedes_id.is_not(None)
                )
            ),
        )
        .order_by(coverage.end, coverage.id)
    }
    obs = m.BankObservation
    review = m.ReviewItem
    flags = {
        aid: (n, distinct)
        for aid, n, distinct in db.query(
            obs.account_id, func.count(review.id), func.count(func.distinct(obs.id))
        )
        .join(review, review.observation_id == obs.id)
        .filter(
            obs.account_id.in_(ids),
            review.status == "open",
            obs.date <= as_of if as_of else True,
        )
        .group_by(obs.account_id)
    }
    rows = []
    for aid, role, eid, owner, name, active in page[:limit]:
        count, distinct = flags.get(aid, (0, 0))
        reconciliation = reconciled.get(aid)
        period = covered.get(aid)
        # Older cards may also have a generic signed reconciliation.
        # Only issuer coverage establishes a card statement and its liability.
        statement = reconciliation if role == "bank" else period
        rows.append(
            dict(
                account_id=aid,
                role=role,
                entity_id=eid,
                entity_name=owner,
                name=name,
                active=active,
                balance_cents=totals.get(aid, 0) * (1 if role == "bank" else -1),
                last_reconciliation_end=(
                    reconciliation.end.isoformat() if reconciliation else None
                ),
                last_reconciliation_id=reconciliation.id if reconciliation else None,
                card_coverage_end=period.end.isoformat() if period else None,
                card_coverage_id=period.id if period else None,
                last_statement_end=statement.end.isoformat() if statement else None,
                last_statement_ending_cents=(
                    statement.ending_cents if statement else None
                ),
                last_statement_document_id=statement.document_id if statement else None,
                open_linked_flags=count,
                flagged_observations=distinct,
            )
        )
    return dict(
        book_digest=stamp,
        as_of=as_of.isoformat() if as_of else None,
        accounts=rows,
        next_after_id=ids[-1] if len(page) > limit else None,
        scope=(
            "Ledger, observations and completed intervals through the inclusive cutoff. "
            if as_of
            else "All posted ledger dates. "
        )
        + "Bank cash and card liabilities are positive in their normal direction. "
        "Card statements use issuer coverage only. Linked flags use current open status. "
        "The most recent statement can predate the balance. Its end date does not certify coverage or agreement.",
    )
