"""Compare native file previews to the original movements retained in BBRE.

No filenames, descriptions, statement account numbers or external IDs need to
cross the adapter. The amount controls count *stored source rows*, even copies
since marked duplicate. This is deliberately separate from ledger reporting.
"""

from collections import Counter, defaultdict
from pathlib import Path

from app.portfolio import models as m
from app.portfolio.service import digest, fail, get
from app.portfolio.statement_pack import report_snapshot


def row_digest(row):
    # Rail assignments, statuses and posting links can change after import.
    # A physical index is stable across page boundaries. An ordinal in a
    # legacy chunk is not, so preserve multiplicity without assuming order.
    return digest(
        [
            row.get("source_sheet"),
            row.get("physical_row"),
            row["date"],
            row["amount_cents"],
            row.get("description") or "",
            row.get("reference") or "",
            row.get("external_id") or None,
            row.get("external_id_kind") or None,
        ]
    )


def movement_digest(hashes):
    return digest(["bbre-source-v1", sorted(hashes)])


def amount_controls(amounts):
    return dict(
        positive_rows=sum(n > 0 for n in amounts),
        negative_rows=sum(n < 0 for n in amounts),
        positive_cents=sum(n for n in amounts if n > 0),
        negative_cents=sum(n for n in amounts if n < 0),
        net_cents=sum(amounts),
    )


def audit(
    db,
    *,
    account_id=None,
    source_sha256=None,
    source_sheet=None,
    unsheeted_only=False,
    expected_movement_digest=None,
    view="sources",
    offset=0,
    limit=50,
    expected_book_digest=None,
):
    """Group each account/hash/sheet independently and expose a bounded trace."""
    stamp = report_snapshot(db, offset, limit, expected_book_digest)
    if unsheeted_only and source_sheet is not None:
        fail("source_scope", "Choose either unsheeted_only or an exact source_sheet")
    specific = account_id is not None and source_sha256 is not None
    if (
        view not in ("sources", "rows")
        or (view == "rows" or expected_movement_digest is not None)
        and not specific
    ):
        fail(
            "source_scope",
            "For rows or comparison specify the account and source SHA-256",
        )
    if account_id is not None:
        scope = get(db, m.AccountScope, account_id)
        if scope.role not in ("bank", "credit_card"):
            fail("source_scope", "Choose a bank or issuer account")
    obs = m.BankObservation
    query = db.query(
        obs.id,
        obs.account_id,
        obs.date,
        obs.amount_cents,
        obs.status,
        obs.description,
        obs.reference,
        obs.source,
        obs.event_id,
    )
    if account_id is not None:
        query = query.filter(obs.account_id == account_id)
    if source_sha256 is not None:
        query = query.filter(obs.source["sha256"].as_string() == source_sha256)
    groups = defaultdict(list)
    traces = []
    for row in query.order_by(obs.id).yield_per(500):
        src = row.source
        sheet = src.get("sheet")
        if unsheeted_only and sheet is not None:
            continue
        if source_sheet is not None and sheet != source_sheet:
            continue
        key = (row.account_id, src.get("sha256"), sheet)
        fingerprint = row_digest(
            dict(
                source_sheet=sheet,
                physical_row=src.get("physical_row"),
                date=row.date.isoformat(),
                amount_cents=row.amount_cents,
                description=row.description,
                reference=row.reference,
                external_id=src.get("provider_transaction_id"),
                external_id_kind=src.get("external_id_kind"),
            )
        )
        ext = Path(src.get("file") or "").suffix.lower()
        kind = (
            ext[1:]
            if ext in (".csv", ".tsv", ".xls", ".xlsx", ".ofx", ".qfx", ".qbo")
            else "other"
        )
        groups[key].append(
            (
                row.date.isoformat(),
                row.amount_cents,
                row.status,
                src.get("physical_row"),
                fingerprint,
                kind,
            )
        )
        if view == "rows":
            traces.append(
                dict(
                    observation_id=row.id,
                    event_id=row.event_id,
                    physical_row=src.get("physical_row"),
                    source_row=src.get("row"),
                    date=row.date.isoformat(),
                    amount_cents=row.amount_cents,
                    status=row.status,
                    row_digest=fingerprint,
                )
            )
    if len(groups) > 1 and (view == "rows" or expected_movement_digest is not None):
        fail(
            "source_scope",
            "Several worksheets match. Select one exact source_sheet or use unsheeted_only",
        )
    locations = defaultdict(list)
    for loc in (
        db.query(
            m.DocumentLocation.sha256,
            m.DocumentLocation.id,
            m.DocumentLocation.document_id,
        )
        .filter(m.DocumentLocation.sha256.isnot(None))
        .order_by(m.DocumentLocation.id)
    ):
        locations[loc.sha256].append(
            dict(location_id=loc.id, document_id=loc.document_id)
        )
    sources = []
    for (aid, sha, sheet), records in groups.items():
        days, amounts, statuses, positions, hashes, formats = zip(*records)
        sources.append(
            dict(
                account_id=aid,
                source_sha256=sha,
                source_sheet=sheet,
                formats=sorted(set(formats)),
                registered_locations=locations[sha][:10],
                location_count=len(locations[sha]),
                row_count=len(records),
                first_date=min(days),
                last_date=max(days),
                rows_with_physical_position=sum(i is not None for i in positions),
                by_status=dict(Counter(statuses)),
                totals=amount_controls(amounts),
                movement_digest=movement_digest(hashes),
            )
        )
    # Stable source grouping uses the first retained observation ID.
    if view == "rows":
        traces.sort(
            key=lambda r: (
                r["physical_row"] is None,
                r["physical_row"] or 0,
                r["observation_id"],
            )
        )
    rows = traces if view == "rows" else sources
    comparison = None
    if expected_movement_digest is not None:
        comparison = (
            "no_stored_source"
            if not sources
            else (
                "match"
                if sources[0]["movement_digest"] == expected_movement_digest
                else "difference"
            )
        )
    return dict(
        book_digest=stamp,
        view=view,
        source_count=len(sources),
        stored_rows=sum(s["row_count"] for s in sources),
        comparison=comparison,
        source=sources[0] if view == "rows" and sources else None,
        rows=rows[offset : offset + limit],
        next_offset=offset + limit if offset + limit < len(rows) else None,
        scope="One source per account, file SHA-256 and sheet. Counts include held and duplicate observations, excluding skipped imports. Compare with the complete local preview. The movement digest checks physical positions, dates, signed cents, descriptions, references and external IDs, regardless of order or later rail changes.",
        limitations="A difference can reflect another source retaining an ID, legacy positions, a different mapping or missing rows. A match establishes neither statement coverage nor posting. Inspect the original before any action.",
    )
