"""Review counts, evidence packets and one-tab exports from one book snapshot."""

from collections import Counter, defaultdict
from datetime import date, datetime, timezone
from functools import cache
from itertools import groupby, islice
import json
from operator import itemgetter
from sqlalchemy import bindparam, case, func, or_, select
from sqlalchemy.orm import aliased
from app.models.accounts import Account
from app.models.transactions import Transaction, TransactionLine
from app.portfolio import models as m
from app.portfolio.agent_exports import book_digest
from app.portfolio.ledger_snapshot import LedgerSnapshot
from app.portfolio.observation_state import observation_packets
from app.portfolio.reports import read_snapshot
from app.portfolio.schemas import MAX_ID
from app.portfolio.service import fail, get, values
from app.portfolio.review_workspace import Record, current_records


def inventory(db, codes=None, status="open", expected=None):
    read_snapshot(db)
    stamp = book_digest(db)
    if expected and expected != stamp:
        fail("stale_export", "Restart the register at the current book revision")
    q = db.query(m.ReviewItem.id, m.ReviewItem.observation_id, m.ReviewItem.code)
    if codes:
        q = q.filter(m.ReviewItem.code.in_(codes))
    if status:
        q = q.filter(m.ReviewItem.status == status)
    groups = defaultdict(list)
    counts = Counter()
    for rid, oid, code in q.order_by(m.ReviewItem.id):
        counts[code] += 1
        groups[oid].append((rid, code))
    unlinked = groups.pop(None, [])
    return groups, dict(
        book_digest=stamp,
        snapshot_utc=datetime.now(timezone.utc).isoformat(),
        flags=sum(counts.values()),
        distinct_transactions=len(groups),
        flags_without_observation=len(unlinked),
        by_type=dict(counts),
        multiple_selected_types=sum(
            len({code for _, code in rows}) > 1 for rows in groups.values()
        ),
        multiple_selected_flags=sum(len(rows) > 1 for rows in groups.values()),
    )


def _selected_reviews(selected, status, after_id, limit, counts_only):
    review = m.ReviewItem
    oid = review.observation_id
    ids = []
    if status != "open" and selected.session.get_bind().dialect.name == "sqlite":
        # SQLite pins one read snapshot across these narrow index scans.
        # Full history may include tens of thousands of resolved flags. Count
        # them in SQL and fetch only the requested page of observation IDs.
        by_type = dict(
            selected.with_entities(review.code, func.count())
            .group_by(review.code)
            .all()
        )
        totals = (
            selected.with_entities(
                oid.label("oid"),
                func.count().label("flags"),
                func.count(review.code.distinct()).label("types"),
            )
            .group_by(oid)
            .subquery()
        )
        c = totals.c
        # COUNT(oid) excludes the unlinked group, including when it has
        # more than one flag or type. Report its flag count separately.
        distinct, unlinked, multiple_types, multiple_flags = selected.session.query(
            func.count(c.oid),
            func.max(case((c.oid.is_(None), c.flags), else_=0)),
            func.count(case((c.types > 1, c.oid))),
            func.count(case((c.flags > 1, c.oid))),
        ).one()
        if not counts_only and distinct:
            ids = [
                ident
                for (ident,) in selected.with_entities(oid)
                .filter(oid > after_id)
                .distinct()
                .order_by(oid)
                .limit(limit + 1)
            ]
        return by_type, distinct, unlinked or 0, multiple_types, multiple_flags, ids

    # Open flags are sparse. Stream the grouped counts once in cursor order.
    by_type = Counter()
    unlinked = distinct = multiple_types = multiple_flags = 0
    counts = (
        selected.with_entities(oid, review.code, func.count())
        .group_by(oid, review.code)
        .order_by(oid, review.code)
        .yield_per(256)
    )
    for ident, matches in groupby(counts, itemgetter(0)):
        types = flags = 0
        for _, code, count in matches:
            by_type[code] += count
            types += 1
            flags += count
        if ident is None:
            unlinked = flags
            continue
        distinct += 1
        multiple_types += types > 1
        multiple_flags += flags > 1
        if not counts_only and ident > after_id and len(ids) <= limit:
            ids.append(ident)
    return by_type, distinct, unlinked, multiple_types, multiple_flags, ids


_SOURCE_FIELDS = ("source", "source_key", "fingerprint")


def _observations(db, ids, compact):
    obs = m.BankObservation
    query = db.query(obs).filter(obs.id.in_(ids)).order_by(obs.id)
    if compact:
        # The original bank evidence can be larger than all the visible
        # fields together. Leave it in SQLite or PostgreSQL until requested.
        columns = [c for c in obs.__table__.c if c.name not in _SOURCE_FIELDS]
        for row in query.with_entities(*columns):
            yield {**row._mapping, "date": row.date.isoformat()}
    else:
        for row in query:
            yield values(row)


def register_page(
    db,
    codes,
    status,
    after_id,
    limit,
    expected,
    entity_ids=None,
    account_ids=None,
    counts_only=False,
    *,
    projection="full",
):
    if projection not in ("full", "compact"):
        fail("invalid_projection", "Choose a full or compact register")
    compact = projection == "compact"
    if compact and any(items == [] for items in (entity_ids, account_ids, codes)):
        fail("invalid_scope", "Supply a nonempty filter or omit it")
    if any(
        type(ident) is not int or not 1 <= ident <= MAX_ID
        for scope in (entity_ids, account_ids)
        for ident in scope or ()
    ):
        fail("invalid_id", "Choose positive scope IDs within the database range")
    if after_id and not expected:
        fail("stale_export", "Supply the first page's book digest")
    read_snapshot(db)
    stamp = book_digest(db)
    if expected and expected != stamp:
        fail("stale_export", "Restart the register at the current book revision")

    review = m.ReviewItem
    oid = review.observation_id
    selected = db.query(review)
    if status:
        selected = selected.filter(review.status == status)
    if codes:
        selected = selected.filter(review.code.in_(codes))
    if entity_ids is not None:
        selected = selected.filter(review.entity_id.in_(entity_ids))
    page_flags = selected
    if account_ids is not None:
        observed = db.query(m.BankObservation.id).filter(
            m.BankObservation.account_id.in_(account_ids)
        )
        # The open index is sparse. Probe just its linked observations, not
        # every row ever posted to the requested bank accounts.
        selected = selected.filter(
            observed.filter(m.BankObservation.id == oid).exists()
            if status == "open"
            else oid.in_(observed)
        )
    by_type, distinct, unlinked, multiple_types, multiple_flags, ids = (
        _selected_reviews(selected, status, after_id, limit, counts_only)
    )
    summary = dict(
        book_digest=stamp,
        snapshot_utc=datetime.now(timezone.utc).isoformat(),
        flags=sum(by_type.values()),
        distinct_transactions=distinct,
        flags_without_observation=unlinked,
        by_type=dict(sorted(by_type.items())),
        multiple_selected_types=multiple_types,
        multiple_selected_flags=multiple_flags,
    )
    if counts_only:
        return summary
    if compact:
        from app.portfolio.runtime import compact_page

        compact_page(
            summary,
            "transaction-register",
            [f"transactions/*/observation/{field}" for field in _SOURCE_FIELDS],
            after_id,
            limit,
            codes=codes,
            status=status or "",
            entity_ids=entity_ids,
            account_ids=account_ids,
        )
    if not ids:
        return {**summary, "transactions": [], "next_after_id": None}
    groups = defaultdict(list)
    for rid, ident, code in (
        page_flags.with_entities(review.id, oid, review.code)
        .filter(oid.in_(ids[:limit]))
        .order_by(review.id)
    ):
        groups[ident].append(dict(review_id=rid, code=code))
    open_flags = defaultdict(list)
    # An account filter selects whole observations. Code and entity filters
    # can select just some of the open reviews on each observation.
    if status == "open" and not codes and entity_ids is None:
        for ident, flags in groups.items():
            open_flags[ident] = [dict(flag) for flag in flags]
    else:
        for rid, ident, code in (
            db.query(review.id, oid, review.code)
            .filter(oid.in_(ids[:limit]), review.status == "open")
            .order_by(review.id)
        ):
            open_flags[ident].append(dict(review_id=rid, code=code))
    from app.portfolio.payees import slots

    payees = slots(db, ids[:limit])
    page = []
    for obs in _observations(db, ids[:limit], compact):
        ident = obs["id"]
        page.append(
            {
                "observation": obs,
                "payee": payees.get(ident),
                "selected_flags": groups[ident],
                "all_open_flags": open_flags[ident],
            }
        )
    return {
        **summary,
        "transactions": page,
        "next_after_id": ids[limit - 1] if len(ids) > limit else None,
    }


def mappings(db, account_id=None, property_id=None, alias=None, as_of=None):
    q = current_records(db).filter(Record.kind == "identity")
    if account_id:
        q = q.filter(
            or_(
                Record.account_id == account_id,
                Record.payload["replacement_account_id"].as_integer() == account_id,
            )
        )
    if property_id:
        q = q.filter(
            or_(
                Record.property_id == property_id,
                Record.payload["site_property_id"].as_integer() == property_id,
            )
        )
    if alias:
        q = q.filter(Record.payload["alias"].as_string() == alias)
    return [
        values(r)
        for r in q.order_by(Record.id)
        if not as_of
        or r.payload["start"]
        <= as_of.isoformat()
        <= (r.payload["end"] or date.max.isoformat())
    ]


def _account_details(db, account_id):
    account = get(db, Account, account_id)
    scope = get(db, m.AccountScope, account.id)
    return {
        "account_id": account.id,
        "account_name": account.name,
        "entity_id": scope.entity_id,
        "entity_name": get(db, m.Entity, scope.entity_id).name,
    }


@cache
def _workpaper_statement():
    """Reuse the self-join across families, binding the observation per call."""
    revision = aliased(Record)
    oid = bindparam("oid")
    return (
        select(Record, revision.id)
        .outerjoin(revision, revision.supersedes_id == Record.id)
        .where(or_(Record.observation_id == oid, Record.related_observation_id == oid))
        .order_by(Record.id)
    )


def family_rows(db, state, projections=None, *, account=None):
    obs = state["observation"]
    oid = obs["id"]
    ids = state["event_ids"]
    yield "Account", None, account or _account_details(db, obs["account_id"])
    for review in state["reviews"]:
        yield "Review", review["event_id"], review
    from app.models.audit import AuditLog
    from app.services.audit_redaction import redact_row

    review_ids = [r["id"] for r in state["reviews"]]
    if review_ids:
        table = AuditLog.table_name == "re_review_items"
        if db.get_bind().dialect.name == "sqlite":
            # With several IDs, SQLite otherwise prefers scanning every
            # review audit in ID order over probing the record_id index.
            table = func.likely(table)
        for audit in (
            db.query(AuditLog)
            .filter(table, AuditLog.record_id.in_(review_ids))
            .order_by(AuditLog.id)
            .yield_per(8)
        ):
            yield "Review history", None, redact_row(audit)
    for e in db.query(m.Event).filter(m.Event.id.in_(ids)).order_by(m.Event.id):
        yield "Event", e.id, values(e)
    jids = db.query(m.JournalScope.transaction_id).filter(
        m.JournalScope.event_id.in_(ids)
    )
    for js, txn in (
        db.query(m.JournalScope, Transaction)
        .join(Transaction, Transaction.id == m.JournalScope.transaction_id)
        .filter(m.JournalScope.event_id.in_(ids))
        .order_by(Transaction.id)
    ):
        yield "Journal", js.event_id, values(txn)
    for line, dim, js in (
        db.query(TransactionLine, m.LineScope, m.JournalScope)
        .join(m.LineScope, m.LineScope.line_id == TransactionLine.id)
        .join(
            m.JournalScope,
            m.JournalScope.transaction_id == TransactionLine.transaction_id,
        )
        .filter(m.JournalScope.event_id.in_(ids))
        .order_by(TransactionLine.id)
    ):
        yield "Original journal line", js.event_id, {**values(line), **values(dim)}
    for alloc in (
        db.query(m.LineAllocation)
        .filter(
            m.LineAllocation.line_id.in_(
                db.query(TransactionLine.id).filter(
                    TransactionLine.transaction_id.in_(jids)
                )
            )
        )
        .order_by(m.LineAllocation.id)
    ):
        yield "Allocation revision", alloc.event_id, values(alloc)
    for adj in (
        db.query(m.BasisAdjustment)
        .filter(m.BasisAdjustment.event_id.in_(ids))
        .order_by(m.BasisAdjustment.id)
    ):
        yield "Basis adjustment", adj.event_id, values(adj)
    if projections is None:
        projections = LedgerSnapshot(db, date.max, event_ids=ids).project_bases(
            date.max, event_ids=ids
        )
    for basis, lines in projections.items():
        for line in lines:
            yield "Effective " + basis, line["event_id"], line
    links = (
        db.query(m.DocumentLink, m.Document)
        .join(m.Document, m.Document.id == m.DocumentLink.document_id)
        .filter(m.DocumentLink.event_id.in_(ids))
        .order_by(m.DocumentLink.id)
        .all()
    )
    locations = defaultdict(list)
    if links:
        for row in (
            db.query(m.DocumentLocation)
            .filter(m.DocumentLocation.document_id.in_({doc.id for _, doc in links}))
            .order_by(m.DocumentLocation.id)
        ):
            locations[row.document_id].append(row)
    for link, doc in links:
        yield "Linked document", link.event_id, {
            "link": values(link),
            "document": values(doc),
            "locations": [values(r) for r in locations[doc.id]],
        }
    for record, successor in db.execute(_workpaper_statement(), {"oid": oid}):
        yield "Workpaper revision", None, {
            **values(record),
            "superseded_by": successor,
            "current": successor is None,
        }
    for mapping in mappings(
        db, account_id=obs["account_id"], as_of=date.fromisoformat(obs["date"])
    ):
        yield "Account mapping", None, mapping
    for assoc in state.get("transfer_associations", []):
        yield "Transfer component", None, assoc
    residuals = state["suspense_residuals"]
    for basis, items in residuals.items():
        amount = abs(sum(item["amount_cents"] for item in items))
        if obs["status"] == "posted":
            yield "Classification coverage", None, {
                "basis": basis,
                "net_suspense_cents": amount,
                "scoped_residuals": items,
                "classified_cents": (
                    abs(obs["amount_cents"]) - amount
                    if amount <= abs(obs["amount_cents"])
                    and len(state["source_observations"]) == 1
                    and all(x["amount_cents"] * obs["amount_cents"] < 0 for x in items)
                    else None
                ),
            }
    yield "Effective state", None, {
        k: v for k, v in state.items() if k not in ("observation", "reviews")
    }


def family_page(db, oid, offset, limit, expected):
    if not 0 <= offset <= MAX_ID - limit - 1 or not 1 <= limit <= 200:
        fail("export_bounds", "Choose a valid offset and 1 to 200 family rows")
    read_snapshot(db)
    stamp = book_digest(db)
    if (offset or expected) and expected != stamp:
        fail("stale_export", "Refresh the transaction family")
    from app.portfolio.payees import slots

    state, projections = next(observation_packets(db, [oid]))
    rows = list(islice(family_rows(db, state, projections), offset, offset + limit + 1))
    return {
        "observation": state["observation"],
        "payee": slots(db, [oid]).get(oid),
        "book_digest": stamp,
        "rows": [{"kind": k, "event_id": e, "data": d} for k, e, d in rows[:limit]],
        "next_offset": offset + limit if len(rows) > limit else None,
    }


def write_register(db, target, codes=None, status="open", expected=None):
    from openpyxl import Workbook
    from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
    from openpyxl.cell import WriteOnlyCell
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter

    groups, summary = inventory(db, codes, status, expected)
    wb = Workbook(write_only=True)
    ws = wb.create_sheet("Transaction register")
    ws.freeze_panes = "D2"
    columns = [
        "Row type",
        "Observation ID",
        "Event ID",
        "Date",
        "Account",
        "Legal entity",
        "Signed cents",
        "Memo",
        "Check / reference",
        "Selected reviews",
        "All open flags",
        "Proposed treatment (research)",
        "Confidence (research)",
        "Part",
        "Full source or proof (JSON)",
        "Payee",
        "Payee ID",
        "Payee status",
        "Statement name (unconfirmed)",
    ]
    for i, width in enumerate(
        (29, 17, 14, 14, 32, 30, 18, 55, 24, 34, 36, 45, 25, 8, 90, 36, 14, 20, 42), 1
    ):
        ws.column_dimensions[get_column_letter(i)].width = width

    row_count = 0

    def append(row, header=False):
        nonlocal row_count
        row_count += 1
        if row_count > 1048576:
            fail(
                "worksheet_capacity",
                "This selection exceeds the Excel worksheet row limit. Export smaller review selections.",
            )
        cells = []
        for val in row:
            # Leave sparse proof columns empty and let the write-only
            # worksheet emit numbers directly. Text must remain literal.
            if not header and not isinstance(val, str):
                cells.append(val)
                continue
            if isinstance(val, str):
                val = ILLEGAL_CHARACTERS_RE.sub(lambda m: ascii(m[0])[1:-1], val)
            cell = WriteOnlyCell(ws, value=val)
            if isinstance(val, str):
                cell.data_type = "s"
            if header:
                cell.font = Font(bold=True, color="FFFFFF")
                cell.fill = PatternFill("solid", fgColor="254962")
            cells.append(cell)
        ws.append(cells)

    append(columns, True)
    append(["Snapshot"] + [None] * 13 + [json.dumps(summary)])
    ids = sorted(groups)
    from app.portfolio.payees import slots

    for i in range(0, len(ids), 50):
        payees = slots(db, ids[i : i + 50])
        accounts = {}
        for state, projections in observation_packets(db, ids[i : i + 50]):
            obs = state["observation"]
            oid = obs["id"]
            payee = payees.get(oid, {})
            account_id = obs["account_id"]
            if account_id not in accounts:
                accounts[account_id] = _account_details(db, account_id)
            account = accounts[account_id]
            flags = ", ".join(f"{c} #{r}" for r, c in groups[oid])
            opened = ", ".join(
                f"{r['code']} #{r['id']}"
                for r in state["reviews"]
                if r["status"] == "open"
            )
            append(
                [
                    "Transaction",
                    oid,
                    obs["event_id"],
                    obs["date"],
                    account["account_name"],
                    account["entity_name"],
                    obs["amount_cents"],
                    obs["description"][:12000],
                    obs["reference"],
                    flags[:12000],
                    opened[:12000],
                    None,
                    None,
                    None,
                    None,
                    payee.get("legal_name") or payee.get("display_name"),
                    payee.get("payee_id"),
                    payee.get("status"),
                    payee.get("statement_name"),
                ]
            )

            def proof(kind, event_id, record):
                raw = json.dumps(record, ensure_ascii=True, default=str, sort_keys=True)
                for j in range(0, len(raw), 30000):
                    append(
                        [kind if j == 0 else kind + " (continued)", oid, event_id]
                        + [None] * 10
                        + [j // 30000 + 1, raw[j : j + 30000]]
                    )

            proof("Observation", obs["event_id"], obs)
            for kind, event_id, record in family_rows(
                db, state, projections, account=account
            ):
                proof(kind, event_id, record)
    standalone = db.query(m.ReviewItem).filter(m.ReviewItem.observation_id.is_(None))
    if status:
        standalone = standalone.filter(m.ReviewItem.status == status)
    if codes:
        standalone = standalone.filter(m.ReviewItem.code.in_(codes))
    for review in standalone.order_by(m.ReviewItem.id):
        raw = json.dumps(values(review), ensure_ascii=True, default=str, sort_keys=True)
        for i in range(0, len(raw), 30000):
            append(
                [
                    "Standalone review" if not i else "Standalone review (continued)",
                    None,
                    review.event_id,
                ]
                + [None] * 10
                + [i // 30000 + 1, raw[i : i + 30000]]
            )
    wb.save(target)
    return summary


def save_register(db, folder, codes=None, status="open", expected=None):
    from hashlib import file_digest
    from pathlib import Path
    import os
    import tempfile
    import uuid

    folder = Path(folder)
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    if folder.is_symlink() or not folder.is_dir():
        fail(
            "export_location",
            "Choose a local Exports directory without a symbolic link",
        )
    fd, tmp = tempfile.mkstemp(prefix=".review-", dir=folder)
    path = folder / ("Review-register-" + uuid.uuid4().hex + ".xlsx")
    try:
        with os.fdopen(fd, "w+b") as stream:
            summary = write_register(db, stream, codes, status, expected)
            stream.flush()
            os.fsync(stream.fileno())
            size = os.fstat(stream.fileno()).st_size
            stream.seek(0)
            checksum = file_digest(stream, "sha256").hexdigest()
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)
    return {**summary, "path": str(path), "bytes": size, "sha256": checksum}


def receipt_candidates(
    db,
    account_id,
    start,
    end,
    amount_cents,
    provider_id=None,
    order_id=None,
    alias=None,
    limit=50,
    after_id=0,
    expected_book_digest=None,
):
    if start and end and end < start:
        fail("candidate_dates", "Choose an ordered search interval")
    if not 1 <= account_id <= MAX_ID or not -MAX_ID - 1 <= amount_cents <= MAX_ID:
        fail("candidate_bounds", "Choose a valid account ID and signed cents")
    if not 1 <= limit <= 200 or not 0 <= after_id <= MAX_ID:
        fail("export_bounds", "Choose a nonnegative cursor and 1 to 200 candidates")
    read_snapshot(db)
    stamp = book_digest(db)
    if (after_id or expected_book_digest is not None) and stamp != expected_book_digest:
        fail("stale_export", "Restart the receipt search at the current book revision")
    query = db.query(m.BankObservation).filter(
        m.BankObservation.account_id == account_id,
        m.BankObservation.amount_cents == amount_cents,
        m.BankObservation.status != "duplicate",
    )
    if start:
        query = query.filter(m.BankObservation.date >= start)
    if end:
        query = query.filter(m.BankObservation.date <= end)
    if after_id:
        cursor = query.filter(m.BankObservation.id == after_id).one_or_none()
        if not cursor:
            fail(
                "candidate_cursor",
                "Choose a continuation from this account, amount and interval",
            )
        query = query.filter(
            or_(
                m.BankObservation.date > cursor.date,
                (m.BankObservation.date == cursor.date)
                & (m.BankObservation.id > cursor.id),
            )
        )
    rows = (
        query.order_by(m.BankObservation.date, m.BankObservation.id)
        .limit(limit + 1)
        .all()
    )
    page = rows[:limit]
    notes_by_id = defaultdict(list)
    if page:
        for record in (
            current_records(db)
            .filter(
                Record.kind == "research",
                Record.observation_id.in_([row.id for row in page]),
            )
            .order_by(Record.id)
        ):
            notes_by_id[record.observation_id].append(record.payload)
    alias_ids = {(row.source or {}).get("card_alias_id") for row in page} - {None}
    aliases = (
        {
            row.id: row
            for row in db.query(m.CardAlias).filter(m.CardAlias.id.in_(alias_ids))
        }
        if alias_ids
        else {}
    )
    results = []
    for obs in page:
        notes = notes_by_id[obs.id]
        src = obs.source or {}
        issuer_alias = aliases.get(src.get("card_alias_id"))
        facts = {
            "provider_id": (
                {src["provider_transaction_id"]}
                if src.get("provider_transaction_id")
                else set()
            ),
            "order_id": {
                n["order_id"]
                for n in notes
                if n.get("order_id") and n["kind"] == "confirmed_fact"
            },
            "alias": {issuer_alias.alias} if issuer_alias else set(),
        }
        supplied = {"provider_id": provider_id, "order_id": order_id, "alias": alias}
        matches = []
        conflicts = []
        unknown = []
        for key, v in supplied.items():
            if not v:
                continue
            options = {str(i).casefold() if key == "alias" else i for i in facts[key]}
            needle = v.casefold() if key == "alias" else v
            if not options:
                unknown.append(key)
            elif needle in options:
                matches.append(key)
            else:
                conflicts.append(key)
        results.append(
            {
                "observation": values(obs),
                "matching_fields": matches,
                "contradictory_fields": conflicts,
                "unverified_fields": unknown,
                "assessment": (
                    "conflicting"
                    if conflicts
                    else (
                        "identifier_supported"
                        if set(matches) & {"order_id", "provider_id"}
                        else "needs_more_evidence"
                    )
                ),
                "research": notes,
            }
        )
    return {
        "candidates": results,
        "truncated": len(rows) > limit,
        "next_after_id": page[-1].id if len(rows) > limit else None,
        "basis": "Account, signed amount and any supplied dates select candidates. Confirm the source before creating a relationship.",
        "book_digest": stamp,
    }


def _physical_movements(db, account_id, start, end):
    """Yield one signed nonzero movement per event, date and account."""
    from app.portfolio.service import cents

    # Use line-level scalars, not an Event ORM result. Otherwise two real
    # lines with the same event, date and amounts can collapse into one row.
    physical = (
        db.query(
            m.Event.id,
            m.Event.kind,
            m.Event.source,
            m.Event.corrects_id,
            Transaction.date,
            TransactionLine.id,
            TransactionLine.debit,
            TransactionLine.credit,
        )
        .select_from(TransactionLine)
        .join(Transaction, Transaction.id == TransactionLine.transaction_id)
        .join(m.JournalScope, m.JournalScope.transaction_id == Transaction.id)
        .join(m.Event, m.Event.id == m.JournalScope.event_id)
        .filter(
            TransactionLine.account_id == account_id,
            Transaction.date.between(start, end),
        )
        .order_by(m.Event.id, TransactionLine.id)
        .yield_per(256)
    )
    for eid, lines in groupby(physical, itemgetter(0)):
        totals = defaultdict(int)
        for _, kind, source, corrects_id, day, _, debit, credit in lines:
            totals[day] += cents(debit) - cents(credit)
        for day, amount in totals.items():
            if amount:
                yield eid, day, amount, kind, source, corrects_id


_EXPLAINED = ("verified_opening", "declared_opening", "verified_card_correction")
_EXCEPTIONS = (
    "observation",
    "unassigned_journal",
    "unverified_opening",
    "provisional_settlement",
)


def _journal_classification(eid, kind, starts, pairs, provisional):
    if eid in starts:
        detail = starts[eid]
        if detail.get("declared_only"):
            return "declared_opening", detail
        return "verified_opening", detail
    if kind in ("opening", "opening_balance"):
        return "unverified_opening", {
            "follow_up": "Check the initial journal, statement balance, document link and earlier activity."
        }
    if eid in pairs:
        detail = pairs[eid]
        if detail["bank_date"][:7] != detail["issuer_date"][:7]:
            detail = {
                **detail,
                "crosses_month": True,
                "follow_up": "Check the issuer effective date against the statement. Bank and issuer months differ.",
            }
        return "verified_card_correction", detail
    if eid in provisional:
        return "provisional_settlement", provisional[eid]
    return "unassigned_journal", {}


def movement_check(
    db, account_id, start, end, after_id, limit, expected, view="discrepancies"
):
    """Tie posted bank or issuer observations to identified physical movements."""
    from app.portfolio.movement_cards import verified_card_pairs
    from app.portfolio.movement_openings import verified_openings
    from app.portfolio.movement_settlements import provisional_settlements

    if view not in ("discrepancies", "explained"):
        fail("movement_view", "Choose discrepancies or explained")
    read_snapshot(db)
    if start > end:
        fail("date_range", "The end must follow the start")
    stamp = book_digest(db)
    if (after_id or expected) and stamp != expected:
        fail("stale_export", "Refresh the dated movement check")
    account = get(db, m.AccountScope, account_id)
    if account.role not in {"bank", "credit_card"}:
        fail("movement_account", "Choose a bank or issuer account")
    observations = {}
    by_event = defaultdict(list)
    observed = unlinked = 0
    for oid, event_id, day, amount, status in (
        db.query(
            m.BankObservation.id,
            m.BankObservation.event_id,
            m.BankObservation.date,
            m.BankObservation.amount_cents,
            m.BankObservation.status,
        )
        .filter(
            m.BankObservation.account_id == account_id,
            m.BankObservation.date.between(start, end),
            m.BankObservation.status != "duplicate",
        )
        .order_by(m.BankObservation.id)
        .yield_per(256)
    ):
        observations[oid] = (day, amount, status, event_id)
        observed += amount
        unlinked += status != "posted" or not event_id
        if event_id:
            by_event[event_id].append(oid)
    actual = defaultdict(int)
    pending = []
    openings, corrections, settlements = [], [], []
    counts = dict.fromkeys((*_EXCEPTIONS, *_EXPLAINED), 0)
    movement = ordinary = 0
    for candidate in _physical_movements(db, account_id, start, end):
        eid, day, amount, kind, source, _ = candidate
        movement += amount
        if not isinstance(source, dict):
            fail("movement_source", f"Check source on event {eid}")
        linked = source.get("observation_ids", [])
        if not isinstance(linked, list):
            fail("movement_source", f"Check observation references on event {eid}")
        pointers = {
            v
            for v in (source.get("observation_id"), *linked, *by_event.get(eid, ()))
            if type(v) is int and v in observations and observations[v][0] == day
        }
        if kind in ("opening", "opening_balance"):
            openings.append(candidate)
        elif account.role == "credit_card" and kind == "card_settlement_provisional":
            # Never use a provisional adjustment to satisfy a payment observation.
            if not pointers and not linked and "observation_id" not in source:
                settlements.append(candidate)
        elif len(pointers) == 1:
            actual[pointers.pop()] += amount
            continue
        elif account.role == "credit_card" and kind in (
            "correction",
            "card_legacy_bank_link",
        ):
            corrections.append(candidate)
        else:
            # Even before filtering the candidates, an ordinary exception
            # beyond the requested range cannot enter the page.
            ordinary += 1
            if view == "explained" or ordinary > after_id + limit:
                counts["unassigned_journal"] += 1
                continue
        pending.append((eid, day, amount, kind))

    # Fetch corroboration only for candidates, after closing the streaming
    # cursor. Counterparts and first statements may lie outside this window.
    starts = verified_openings(db, account_id, openings) if openings else {}
    pairs = verified_card_pairs(db, account_id, corrections) if corrections else {}
    provisional = provisional_settlements(db, account_id, settlements)
    rows = []
    for oid, (day, amount, status, event_id) in observations.items():
        identified = actual.get(oid, 0)
        if status == "posted" and event_id and identified == amount:
            continue
        if (
            view == "discrepancies"
            and after_id <= counts["observation"] < after_id + limit
        ):
            rows.append(
                {
                    "type": "observation",
                    "observation_id": oid,
                    "date": day.isoformat(),
                    "status": status,
                    "observed_cents": amount,
                    "identified_ledger_cents": identified,
                }
            )
        counts["observation"] += 1

    position = counts["observation"] if view == "discrepancies" else 0
    opening = provisional_cents = 0
    suspense_openings = cross_month_pairs = 0
    for eid, day, amount, kind in pending:
        category, detail = _journal_classification(
            eid, kind, starts, pairs, provisional
        )
        counts[category] += 1
        if category in ("verified_opening", "declared_opening"):
            opening += amount
            movement -= amount
            suspense_openings += bool(detail.get("offset_in_suspense"))
        elif category == "verified_card_correction" and detail.get("crosses_month"):
            cross_month_pairs += amount > 0
        elif category == "provisional_settlement":
            provisional_cents += amount
        explained = category in _EXPLAINED
        if explained != (view == "explained"):
            continue
        if after_id <= position < after_id + limit:
            rows.append(
                {
                    **detail,
                    "type": category,
                    "event_id": eid,
                    "date": day.isoformat(),
                    "amount_cents": amount,
                }
            )
        position += 1

    discrepancies = sum(counts[k] for k in _EXCEPTIONS)
    explained_count = sum(counts[k] for k in _EXPLAINED)
    total = discrepancies if view == "discrepancies" else explained_count
    return {
        "account_id": account_id,
        "start": start.isoformat(),
        "end": end.isoformat(),
        "book_digest": stamp,
        "observations": len(observations),
        "observed_cents": observed,
        "ledger_movement_cents": movement,
        "opening_journal_cents": opening,
        "provisional_settlement_cents": provisional_cents,
        "unposted_or_unlinked": unlinked,
        "discrepancies": discrepancies,
        "explained": explained_count,
        "classification_counts": counts,
        "follow_up_counts": {
            "openings_with_suspense_offset": suspense_openings,
            "card_pairs_crossing_months": cross_month_pairs,
        },
        "view": view,
        "rows": rows,
        "next_offset": after_id + limit if total > after_id + limit else None,
        "scope": "Signed physical activity excludes openings and includes provisional adjustments. Check dates, statement coverage and offset classifications separately.",
    }
