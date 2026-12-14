"""Account-level operational summary inspired by SlowBooks #1322."""

from sqlalchemy import func, select, Integer, cast
from app.models.accounts import Account
from app.models.transactions import TransactionLine
from app.portfolio import models as m
from app.portfolio.agent_exports import book_digest
from app.portfolio.reports import read_snapshot
from app.portfolio.service import fail


def bank_accounts(db, entity_id, after_id, limit, expected):
    read_snapshot(db)
    stamp = book_digest(db)
    if (after_id or expected is not None) and expected != stamp:
        fail("stale_export", "Restart the account overview")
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
        .filter(line.account_id.in_(ids))
        .group_by(line.account_id)
        .all()
    )
    rec = m.Reconciliation
    reconciled = dict(
        db.query(rec.account_id, func.max(rec.end))
        .filter(
            rec.account_id.in_(ids),
            ~rec.id.in_(select(m.ReconciliationRevision.supersedes_id)),
        )
        .group_by(rec.account_id)
        .all()
    )
    card = m.CardIdentity
    coverage = m.CardCoverage
    covered = dict(
        db.query(card.account_id, func.max(coverage.end))
        .join(coverage, coverage.card_id == card.id)
        .filter(
            card.account_id.in_(ids),
            ~coverage.id.in_(
                select(coverage.supersedes_id).where(
                    coverage.supersedes_id.is_not(None)
                )
            ),
        )
        .group_by(card.account_id)
        .all()
    )
    obs = m.BankObservation
    review = m.ReviewItem
    flags = {
        aid: (n, distinct)
        for aid, n, distinct in db.query(
            obs.account_id, func.count(review.id), func.count(func.distinct(obs.id))
        )
        .join(review, review.observation_id == obs.id)
        .filter(obs.account_id.in_(ids), review.status == "open")
        .group_by(obs.account_id)
    }
    rows = []
    for aid, role, eid, owner, name, active in page[:limit]:
        count, distinct = flags.get(aid, (0, 0))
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
                    reconciled[aid].isoformat() if aid in reconciled else None
                ),
                card_coverage_end=covered[aid].isoformat() if aid in covered else None,
                open_linked_flags=count,
                flagged_observations=distinct,
            )
        )
    return dict(
        book_digest=stamp,
        accounts=rows,
        next_after_id=ids[-1] if len(page) > limit else None,
        scope="All posted ledger dates. Bank cash and card liabilities are positive in their normal direction. Only reviews linked to observations are counted. Coverage dates do not certify completeness or agreement.",
    )
