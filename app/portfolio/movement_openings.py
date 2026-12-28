"""Identify first bank and issuer balances from existing journals and statement evidence."""

from collections import defaultdict
import re

from sqlalchemy import and_, or_

from app.models.transactions import Transaction, TransactionLine
from app.portfolio import models as m
from app.portfolio.reconciliation_evidence import _statement_window
from app.portfolio.reports import read_snapshot
from app.portfolio.service import cents


def _initial_entry(db, account, candidate):
    eid, day, amount, kind, source, parent = candidate
    if (
        parent is not None
        or not isinstance(source, dict)
        or "observation_id" in source
        or "observation_ids" in source
        or type(amount) is not int
        or not amount
        or db.query(m.Event.id).filter(m.Event.corrects_id == eid).first()
    ):
        return False
    obs = m.BankObservation
    if (
        db.query(obs.id)
        .filter(
            or_(
                obs.event_id == eid,
                and_(
                    obs.account_id == account.account_id,
                    obs.date < account.coverage_start,
                    obs.status != "duplicate",
                ),
            )
        )
        .first()
    ):
        return False

    # Check beyond the report's date range. Even earlier offsetting movements
    # would mean this is not the account's initial journal. Ordinary transactions
    # on the first statement day are allowed.
    line, scope, event = TransactionLine, m.JournalScope, m.Event
    rows = (
        db.query(
            event.id,
            event.kind,
            event.date,
            event.source,
            event.corrects_id,
            scope.entity_id,
            Transaction.date,
            line.debit,
            line.credit,
        )
        .select_from(line)
        .join(Transaction, Transaction.id == line.transaction_id)
        .outerjoin(scope, scope.transaction_id == Transaction.id)
        .outerjoin(event, event.id == scope.event_id)
        .filter(
            line.account_id == account.account_id,
            or_(
                Transaction.date < account.coverage_start,
                and_(
                    Transaction.date == account.coverage_start,
                    event.kind.in_(("opening", "opening_balance")),
                ),
                scope.event_id == eid,
            ),
        )
    )
    entries = rows.limit(2).all()
    if len(entries) != 1:
        return False
    entry = entries[0]
    return (
        entry[:7] == (eid, kind, day, source, None, account.entity_id, day)
        and cents(entry.debit) - cents(entry.credit) == amount
    )


def _offset_roles(db, account, eid):
    """Require balanced physical journals and only the initial bank or card leg."""
    line, scope = TransactionLine, m.AccountScope
    lines = (
        db.query(
            line.transaction_id,
            line.account_id,
            scope.entity_id,
            scope.role,
            line.debit,
            line.credit,
        )
        .select_from(line)
        .join(m.JournalScope, m.JournalScope.transaction_id == line.transaction_id)
        .outerjoin(scope, scope.account_id == line.account_id)
        .filter(m.JournalScope.event_id == eid)
    )
    balances, roles = defaultdict(int), set()
    for transaction, line_account_id, owner, role, debit, credit in lines:
        if owner != account.entity_id or not role:
            return set()
        balances[transaction] += cents(debit) - cents(credit)
        if line_account_id != account.account_id:
            if role in {"bank", "credit_card"}:
                return set()
            roles.add(role)
    return set() if any(balances.values()) else roles


def _statements(db, bank, amount, documents, sha):
    """Return [] for no statement and None for inconsistent evidence."""
    rec, revision = m.Reconciliation, m.ReconciliationRevision
    first = db.query(rec).filter(
        rec.account_id == bank.account_id, rec.start <= bank.coverage_start
    )
    rows = {r.id: r for r in first.order_by(rec.end, rec.id)}
    if not rows:
        return []
    # Check both endpoints of any revision touching this account and cutoff.
    # A replacement must be for the same bank and the same statement dates.
    ids = first.with_entities(rec.id)
    retired, reviewed = set(), {}
    for link in db.query(
        revision.supersedes_id, revision.replacement_id, revision.source_documents
    ).filter(or_(revision.supersedes_id.in_(ids), revision.replacement_id.in_(ids))):
        old, new = link.supersedes_id, link.replacement_id
        if (
            old not in rows
            or new not in rows
            or rows[old].start != rows[new].start
            or rows[old].end != rows[new].end
        ):
            return None
        retired.add(old)
        reviewed[new] = link
    active = [r for r in rows.values() if r.id not in retired]
    if not active or any(
        r.start != bank.coverage_start or r.end < r.start or r.opening_cents != amount
        for r in active
    ):
        return None

    # Equivalent repeated statements can support the same balance once. A
    # conflicting active version cannot be ignored in favor of a matching one.
    closing, activity = _statement_window(db, bank.account_id, active[-1].end)
    for row in active:
        link = reviewed.get(row.id)
        if link and row.document_id in documents:
            # A revised statement may reuse a document ID with a new file.
            # Its current reviewed hash must still support this opening.
            proofs = link.source_documents
            if not isinstance(proofs, list) or not any(
                isinstance(proof, dict)
                and proof.get("document_id") == row.document_id
                and proof.get("sha256") == sha
                for proof in proofs
            ):
                return None
        result = row.result
        observed = activity(row.start, row.end)
        supplied = result.get("observation_ids") if isinstance(result, dict) else None
        if (
            not isinstance(supplied, list)
            or len(supplied) != len(observed)
            or any(type(i) is not int for i in supplied)
            or set(supplied) != {o.id for o in observed}
            or any(o.status != "posted" or not o.event_id for o in observed)
            or result.get("supersedes_id") != (link.supersedes_id if link else None)
            or type(result.get("difference_cents")) is not int
            or result["difference_cents"] != 0
            or type(result.get("book_cents")) is not int
            or result.get("book_cents") != row.ending_cents
            or closing(row.end) != row.ending_cents
            or amount + sum(o.amount_cents for o in observed) != row.ending_cents
        ):
            return None
    return active


def _documents(db, account, candidate):
    eid, _, amount, kind, source, _ = candidate
    sha = source.get("sha256")
    field = "opening_cents" if kind == "opening" else "opening_balance_cents"
    if (
        field not in source
        or any(
            type(source[key]) is not int or source[key] != amount
            for key in ("opening_cents", "opening_balance_cents")
            if key in source
        )
        or any(
            type(source[key]) is not int
            for key in ("account_id", "document_id")
            if key in source
        )
        or source.get("account_id", account.account_id) != account.account_id
        or (
            (kind == "opening_balance" or "statement_start" in source)
            and source.get("statement_start") != account.coverage_start.isoformat()
        )
        or not isinstance(sha, str)
        or not re.fullmatch("[a-f0-9]{64}", sha)
    ):
        return set()
    link, location = m.DocumentLink, m.DocumentLocation
    matches = (
        db.query(link.document_id)
        .join(m.Document, m.Document.id == link.document_id)
        .join(location, location.document_id == link.document_id)
        .filter(link.event_id == eid, location.sha256 == sha)
    )
    if "page" in source:
        if not isinstance(source["page"], str) or not source["page"].strip():
            return set()
        matches = matches.filter(link.page == source["page"])
    return {
        ident
        for (ident,) in matches.distinct()
        if source.get("document_id", ident) == ident
    }


def _issuer_statements(db, account, amount, documents, source):
    """Use current issuer coverage and a liability-positive statement value."""
    from app.portfolio.card_workflows import _coverage_valid

    card = (
        db.query(m.CardIdentity).filter_by(account_id=account.account_id).one_or_none()
    )
    if not card:
        return None
    if card.entity_id != account.entity_id or any(
        key in source and (type(source[key]) is not int or source[key] != expected)
        for key, expected in (
            ("card_id", card.id),
            ("opening_liability_cents", -amount),
        )
    ):
        return None
    coverage = m.CardCoverage
    rows = (
        db.query(coverage)
        .filter(coverage.card_id == card.id, coverage.start <= account.coverage_start)
        .all()
    )
    if not rows:
        return []
    retired = {row.supersedes_id for row in rows}
    active = [row for row in rows if row.id not in retired]
    if len(active) != 1:
        return None
    row = active[0]
    if (
        row.start != account.coverage_start
        or row.end < row.start
        or row.opening_liability_cents != -amount
        or (
            documents
            and (row.document_id not in documents or row.sha256 != source["sha256"])
        )
        or not db.query(m.DocumentLocation.id)
        .filter_by(document_id=row.document_id, sha256=row.sha256)
        .first()
        or not _coverage_valid(db, card, row)
    ):
        return None
    return active


def verified_openings(db, account_id, candidates):
    """Return evidence for a unique physical opening, or leave it in movements.

    The separate declared_only marker preserves a conventional equity opening
    without claiming document verification. Issuer balances use the card
    coverage workflow and its liability sign convention.
    """
    if not candidates:
        return {}
    with db.no_autoflush:
        read_snapshot(db)
        account = db.get(m.AccountScope, account_id)
        if (
            not account
            or account.role not in {"bank", "credit_card"}
            or not account.coverage_start
        ):
            return {}
        start = account.coverage_start
        eligible = [
            row
            for row in candidates
            if (row[3] == "opening" and row[1] == start)
            or (row[3] == "opening_balance" and (start - row[1]).days == 1)
        ]
        if len(eligible) != 1 or not _initial_entry(db, account, eligible[0]):
            return {}
        eid, day, amount, kind, source, _ = eligible[0]
        roles = _offset_roles(db, account, eid)
        if not roles:
            return {}
        declared = kind == "opening" and not source and roles == {"equity"}
        documents = set() if declared else _documents(db, account, eligible[0])
        if not declared and not documents:
            return {}
        issuer = account.role == "credit_card"
        if issuer:
            statements = _issuer_statements(db, account, amount, documents, source)
        else:
            statements = _statements(
                db, account, amount, documents, source.get("sha256")
            )
        if statements is None:
            return {}
        if declared and not (issuer and statements):
            return {eid: {"declared_only": True}}

        for row in statements:
            if issuer or row.document_id in documents:
                return {
                    eid: {
                        "event_id": eid,
                        "date": day.isoformat(),
                        "kind": kind,
                        "amount_cents": amount,
                        ("card_coverage_id" if issuer else "reconciliation_id"): row.id,
                        "statement_start": start.isoformat(),
                        "statement_end": row.end.isoformat(),
                        "document_id": row.document_id,
                        "offset_in_suspense": bool(
                            roles & {"suspense_debit", "suspense_credit"}
                        ),
                    }
                }
        return {}
