"""Inspect literal dates and cents at registered worksheet coordinates.

Never evaluate a formula, read a cached result, return a worksheet value or
construct import data here. Legacy XLS counts compare with multiplicity.
"""

from collections import Counter, defaultdict
from datetime import date, datetime, time
from functools import partial

from app.portfolio import bank_workbook, models as m
from app.portfolio.evidence_plans import _local_source
from app.portfolio.imports import _money
from app.portfolio.service import Problem, fail, get
from app.portfolio.statement_pack import report_snapshot


def _day(value):
    if isinstance(value, datetime):
        return value.date() if value.time() == time.min else None
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            day = date.fromisoformat(value)
            if day.isoformat() == value:
                return day
        except ValueError:
            pass
    return None


def _amount(values, number):
    if all(v is None or isinstance(v, str) and not v.strip() for v in values):
        return None
    amounts = [_money(v, number) for v in values]
    if len(amounts) == 1:
        return amounts[0]
    debit, credit = amounts
    if min(debit, credit) < 0 or debit and credit:
        return None
    return credit - debit


def _inspect(sheet, *, header_row, labels, stored):
    sheet.reset_dimensions()
    cells = chars = nonempty = 0
    indexes = None
    results = []
    for number, row in enumerate(sheet.iter_rows(), 1):
        cells += len(row)
        if cells > bank_workbook.MAX_CELLS:
            fail("file_size", "Too many XLSX cells for inspection")
        populated = False
        for cell in row:
            if cell.value is not None:
                populated = True
            if isinstance(cell.value, str):
                chars += len(cell.value)
        if chars > bank_workbook.MAX_TEXT_CHARS:
            fail("file_size", "Too much XLSX text for inspection")
        if number < header_row:
            continue
        if number == header_row:
            names = [cell.value if cell.data_type == "s" else None for cell in row]
            if any(names.count(label) != 1 for label in labels):
                fail(
                    "missing_column",
                    "Select unique literal headers on the specified row",
                )
            indexes = [names.index(label) for label in labels]
            continue
        if not populated:
            continue
        nonempty += 1
        entries = stored.pop(number, [])
        if not entries:
            results.append(
                dict(
                    physical_row=number,
                    observation_id=None,
                    classification="worksheet_only",
                )
            )
            continue
        selected = [row[i] if i < len(row) else None for i in indexes]

        def literal(cell):
            return cell is None or (
                cell.data_type in ("d", "s", "n", "inlineStr")
                and not (isinstance(cell.value, str) and cell.value.startswith("="))
            )

        when = _day(selected[0].value) if selected[0] and literal(selected[0]) else None
        suspect = any(not literal(cell) for cell in selected[1:])
        amount = None
        if not suspect:
            try:
                amount = _amount([c.value if c else None for c in selected[1:]], number)
            except Problem:
                pass
        for entry in entries:
            reasons = []
            if len(entries) > 1:
                reasons.append("repeated_position")
            if when is None:
                reasons.append("date_unverified")
            elif when != entry.date:
                reasons.append("date_difference")
            if suspect:
                reasons.append("amount_formula_or_nonliteral")
            elif amount is None:
                reasons.append("amount_unverified")
            elif amount != entry.amount_cents:
                reasons.append("amount_difference")
            results.append(
                dict(
                    physical_row=number,
                    observation_id=entry.id,
                    classification="review" if reasons else "date_and_amount_match",
                    date_matches=when == entry.date,
                    amount_matches=amount == entry.amount_cents,
                    reasons=reasons,
                )
            )
    if indexes is None:
        fail("missing_column", "Header row not found")
    for position, entries in stored.items():
        for entry in entries:
            results.append(
                dict(
                    physical_row=position,
                    observation_id=entry.id,
                    classification="no_position" if position is None else "no_data_row",
                )
            )
    results.sort(
        key=lambda r: (
            r["physical_row"] is None,
            r["physical_row"] or 0,
            r["observation_id"] or 0,
        )
    )
    return nonempty, results


def check(
    db,
    *,
    account_id,
    location_id,
    source_sha256,
    date_column,
    expected_book_digest,
    source_sheet=None,
    description_column=None,
    reference_column=None,
    amount_column=None,
    debit_column=None,
    credit_column=None,
    header_row=1,
    view="exceptions",
    offset=0,
    limit=50
):
    if (
        not expected_book_digest
        or view not in ("exceptions", "all")
        or not 1 <= header_row <= 20000
    ):
        fail(
            "source_scope",
            "Supply the reviewed book digest, a valid view and header row",
        )
    stamp = report_snapshot(db, offset, limit, expected_book_digest)
    if amount_column is not None and debit_column is None and credit_column is None:
        labels = [date_column, amount_column]
    elif amount_column is None and debit_column and credit_column:
        labels = [date_column, debit_column, credit_column]
    else:
        fail(
            "invalid_mapping",
            "Choose one signed amount or both debit and credit headers",
        )
    extra = {
        key: label
        for key, label in (
            ("description", description_column),
            ("reference", reference_column),
        )
        if label is not None
    }
    mapped = [*labels, *extra.values()]
    if not all(
        isinstance(v, str) and v.strip() and len(v) <= 255 for v in mapped
    ) or len(set(mapped)) != len(mapped):
        fail("invalid_mapping", "Choose distinct literal headers")
    loc = get(db, m.DocumentLocation, location_id)
    legacy = loc.locator.lower().endswith(".xls")
    if (
        not source_sha256
        or loc.sha256 != source_sha256
        or not (legacy or loc.locator.lower().endswith(".xlsx"))
    ):
        fail(
            "source_scope",
            "Choose a registered XLS or XLSX location matching the source hash",
        )
    if source_sheet == "" or not legacy and (not source_sheet or extra):
        fail(
            "source_scope",
            "Give the exact XLSX sheet. Optional description and reference comparisons are for XLS only",
        )
    obs = m.BankObservation
    stored = defaultdict(list)
    for entry in (
        db.query(
            obs.id,
            obs.amount_cents,
            obs.date,
            obs.source,
            obs.description,
            obs.reference,
        )
        .filter(
            obs.account_id == account_id,
            obs.source["sha256"].as_string() == source_sha256,
            obs.source["sheet"].as_string() == source_sheet,
        )
        .order_by(obs.id)
    ):
        position = entry.source.get("physical_row")
        stored[position if type(position) is int and position > 0 else None].append(
            entry
        )
    if not stored:
        fail("source_scope", "No retained rows match that account, hash and worksheet")
    content = bytearray()
    info = _local_source(loc.locator, True, capture=content, limit=25 * 1024 * 1024)
    if not info["bytes_verified"] or info["sha256"] != source_sha256:
        fail(
            "source_changed",
            "The local workbook is unavailable, too large or different from its registered bytes",
        )
    metadata = dict(
        book_digest=stamp,
        account_id=account_id,
        document_id=loc.document_id,
        location_id=location_id,
        source_sha256=source_sha256,
        source_sheet=source_sheet,
        header_row=header_row,
        view=view,
    )
    if legacy:
        from app.portfolio.xls_check import compare

        return dict(
            **metadata,
            **compare(
                db,
                content,
                account_id=account_id,
                source_sha256=source_sha256,
                source_sheet=source_sheet,
                header_row=header_row,
                labels=labels,
                extra=extra,
                stored=stored,
                view=view,
                offset=offset,
                limit=limit,
            ),
        )
    count, results = bank_workbook.read_selected(
        content,
        source_sheet,
        partial(_inspect, header_row=header_row, labels=labels, stored=stored),
        inspect=True,
    )
    classes = Counter(r["classification"] for r in results)
    reasons = Counter(reason for r in results for reason in r.get("reasons", []))
    rows = (
        results
        if view == "all"
        else [r for r in results if r["classification"] != "date_and_amount_match"]
    )
    return dict(
        **metadata,
        method="xlsx_physical_rows",
        worksheet_data_rows=count,
        stored_rows=len(results) - classes["worksheet_only"],
        classification_counts=dict(classes),
        reason_counts=dict(reasons),
        dates_matched=sum(bool(r.get("date_matches")) for r in results),
        amounts_matched=sum(bool(r.get("amount_matches")) for r in results),
        row_count=len(rows),
        rows=rows[offset : offset + limit],
        next_offset=offset + limit if offset + limit < len(rows) else None,
        scope="Original file bytes matched. Nonempty rows below the header are compared by physical position for this account only. Dates and signed cents do not establish identity, posting or completeness. Worksheet-only rows can include totals, other accounts or noncash adjustments. Verify formulas independently. Never import from this check.",
    )
