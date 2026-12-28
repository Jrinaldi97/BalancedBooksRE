"""Read-only inspection of posted portfolio journal controls."""

from sqlalchemy import case, cast, func, Integer, or_
from app.models.transactions import TransactionLine
from app.portfolio import models as m
from app.portfolio.agent_exports import book_digest
from app.portfolio.reports import read_snapshot
from app.portfolio.service import fail, get


def books_check(db, entity_id, after_id, limit, expected, check="journals"):
    read_snapshot(db)
    stamp = book_digest(db)
    if (after_id or expected is not None) and stamp != expected:
        fail("stale_export", "Restart Books Check at the current book revision")
    if entity_id is not None:
        get(db, m.Entity, entity_id)
    if check == "bank_statements":
        return statement_check(db, entity_id, after_id, limit, stamp)
    if check == "card_statements":
        return card_check(db, entity_id, after_id, limit, stamp)
    if check != "journals":
        fail("books_check", "Select journals, bank_statements or card_statements")
    journal = m.JournalScope
    line = TransactionLine
    account = m.AccountScope
    net = func.coalesce(
        func.sum(
            cast(func.round(line.debit * 100), Integer)
            - cast(func.round(line.credit * 100), Integer)
        ),
        0,
    )
    bad_scope = func.sum(
        case(
            (
                or_(
                    account.account_id.is_(None),
                    account.entity_id != journal.entity_id,
                    m.LineScope.line_id.is_(None),
                ),
                1,
            ),
            else_=0,
        )
    )
    query = (
        db.query(
            journal.transaction_id,
            journal.entity_id,
            journal.event_id,
            func.count(line.id).label("line_count"),
            net.label("net_cents"),
            bad_scope.label("scope_errors"),
        )
        .outerjoin(line, line.transaction_id == journal.transaction_id)
        .outerjoin(account, account.account_id == line.account_id)
        .outerjoin(m.LineScope, m.LineScope.line_id == line.id)
    )
    scope = db.query(journal)
    if entity_id is not None:
        query = query.filter(journal.entity_id == entity_id)
        scope = scope.filter(journal.entity_id == entity_id)
    issues = query.group_by(
        journal.transaction_id, journal.entity_id, journal.event_id
    ).having(or_(func.count(line.id) < 2, net != 0, bad_scope > 0))
    page = (
        issues.filter(journal.transaction_id > after_id)
        .order_by(journal.transaction_id)
        .limit(limit + 1)
        .all()
    )
    return {
        "book_digest": stamp,
        "entity_id": entity_id,
        "journals_checked": scope.count(),
        "exceptions": [dict(row._mapping) for row in page[:limit]],
        # Count the part outside the cursor, even if a damaged database
        # has nonpositive IDs. An exhausted page already establishes the
        # exact number after the cursor, avoiding a second full scan.
        "exception_count": (
            issues.count()
            if len(page) > limit
            else len(page) + issues.filter(journal.transaction_id <= after_id).count()
        ),
        "next_after_id": page[limit - 1].transaction_id if len(page) > limit else None,
        "checks": [
            "At least two lines per posted portfolio journal",
            "Debits equal credits in cents",
            "Each line has portfolio dimensions and an account owned by the posting entity",
        ],
        "scope": "Posted portfolio journals. Source completeness, recognition, custody ownership and reconciliation require evidence.",
    }


def statement_check(db, entity_id, after_id, limit, stamp):
    """Compare each active statement with physical portfolio journal cash at its own cutoff."""
    from collections import defaultdict
    from bisect import bisect_right
    from sqlalchemy import select
    from app.models.transactions import Transaction

    rec = m.Reconciliation
    statements = (
        db.query(rec.id, rec.account_id, rec.end, rec.ending_cents, rec.document_id)
        .join(m.AccountScope, m.AccountScope.account_id == rec.account_id)
        .filter(
            m.AccountScope.role == "bank",
            ~rec.id.in_(select(m.ReconciliationRevision.supersedes_id)),
        )
    )
    if entity_id is not None:
        statements = statements.filter(m.AccountScope.entity_id == entity_id)
    statements = statements.order_by(rec.id).all()
    accounts = {r.account_id for r in statements}
    line = TransactionLine
    changes = (
        db.query(
            line.account_id,
            Transaction.date,
            func.sum(
                cast(func.round(line.debit * 100), Integer)
                - cast(func.round(line.credit * 100), Integer)
            ),
        )
        .join(Transaction, Transaction.id == line.transaction_id)
        .join(m.JournalScope, m.JournalScope.transaction_id == Transaction.id)
        .filter(line.account_id.in_(accounts))
        .group_by(line.account_id, Transaction.date)
        .order_by(line.account_id, Transaction.date)
    )
    dates = defaultdict(list)
    closes = defaultdict(lambda: [0])
    for account, day, delta in changes:
        dates[account].append(day)
        closes[account].append(closes[account][-1] + delta)
    issues = []
    for r in statements:
        recorded = closes[r.account_id][bisect_right(dates[r.account_id], r.end)]
        if recorded != r.ending_cents:
            issues.append(
                {
                    "reconciliation_id": r.id,
                    "account_id": r.account_id,
                    "end": r.end.isoformat(),
                    "document_id": r.document_id,
                    "statement_cents": r.ending_cents,
                    "ledger_cents": recorded,
                    "difference_cents": recorded - r.ending_cents,
                }
            )
    remaining = [r for r in issues if r["reconciliation_id"] > after_id]
    return {
        "book_digest": stamp,
        "entity_id": entity_id,
        "statements_checked": len(statements),
        "exception_count": len(issues),
        "exceptions": remaining[:limit],
        "next_after_id": (
            remaining[limit - 1]["reconciliation_id"]
            if len(remaining) > limit
            else None
        ),
        "scope": "Ending balances of active bank statements against dated physical journal cash. Coverage, source authenticity and within-period matches require separate review.",
    }


def card_check(db, entity_id, after_id, limit, stamp):
    """Reuse the issuer evidence rules. Never count a superseded interval twice."""
    from sqlalchemy import select
    from app.portfolio.card_workflows import _coverage_valid

    card, period = m.CardIdentity, m.CardCoverage
    active = (
        db.query(period, card)
        .join(card, card.id == period.card_id)
        .filter(
            ~period.id.in_(
                select(period.supersedes_id).where(period.supersedes_id.is_not(None))
            )
        )
    )
    if entity_id is not None:
        active = active.filter(card.entity_id == entity_id)
    issues = []
    checked = 0
    for row, identity in active.order_by(period.id):
        checked += 1
        if not _coverage_valid(db, identity, row):
            issues.append(
                dict(
                    coverage_id=row.id,
                    card_id=row.card_id,
                    account_id=identity.account_id,
                    document_id=row.document_id,
                    start=row.start.isoformat(),
                    end=row.end.isoformat(),
                    reason="Recorded card interval disagrees with activity or the ledger. Inspect card_state.",
                )
            )
    remaining = [r for r in issues if r["coverage_id"] > after_id]
    return dict(
        book_digest=stamp,
        entity_id=entity_id,
        statements_checked=checked,
        exception_count=len(issues),
        exceptions=remaining[:limit],
        next_after_id=(
            remaining[limit - 1]["coverage_id"] if len(remaining) > limit else None
        ),
        scope="Active recorded card intervals. Checks observation inventory, liability roll-forward and both ledger bases. Missing periods and document authenticity require separate review.",
    )
