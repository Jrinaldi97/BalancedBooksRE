"""Check legacy BIFF counts without guessing a row position from an import ordinal.

Successive statement exports often overlap. A count can be consistent with an
earlier import without identifying a particular transaction or its posting.
No workbook value, source path or provider identifier leaves this comparison.
"""

from collections import Counter, defaultdict

from app.portfolio.legacy_xls import xls_rows
from app.portfolio.imports import bank_text
from app.portfolio.models import BankObservation
from app.portfolio.service import Problem, fail


def compare(
    db,
    content,
    *,
    account_id,
    source_sha256,
    source_sheet,
    header_row,
    labels,
    extra,
    stored,
    view,
    offset,
    limit
):
    from app.portfolio.workbook_check import _day, _amount

    _, rows = xls_rows(bytes(content), source_sheet)
    names = rows[header_row - 1] if header_row <= len(rows) else []
    if any(names.count(label) != 1 for label in [*labels, *extra.values()]):
        fail("missing_column", "Select unique literal headers on the specified row")
    positions = [names.index(label) for label in labels]
    text_columns = [names.index(label) for label in extra.values()]

    observed = defaultdict(list)
    worksheet = defaultdict(list)
    others = defaultdict(list)
    results = []
    counts = Counter()

    def key(entry):
        return (
            entry.date,
            entry.amount_cents,
            *(getattr(entry, k) or "" for k in extra),
        )

    for position, entries in stored.items():
        for entry in entries:
            observed[key(entry)].append((entry.id, position))
    for number, row in enumerate(rows[header_row:], header_row + 1):
        if not any(v not in (None, "") for v in row):
            continue
        counts["worksheet_data_rows"] += 1
        when = _day(row[positions[0]])
        try:
            amount = _amount([row[i] for i in positions[1:]], number)
        except Problem:
            amount = None
        fields = tuple(bank_text(row[i]) for i in text_columns)
        if when is None or amount is None or any(v.startswith("=") for v in fields):
            kind = "invalid_values"
            counts["invalid_worksheet_rows"] += 1
        elif not amount:
            kind = "no_movement"
            counts["zero_movement_rows"] += 1
        else:
            worksheet[(when, amount, *fields)].append(number)
            continue
        results.append(dict(physical_row=number, classification=kind))
    # Other imports are clues only. Restrict this optional comparison to
    # non-duplicate rows in this account and require both narrative fields.
    overlap_check = len(extra) == 2
    if overlap_check and worksheet:
        o = BankObservation
        for entry in (
            db.query(o.id, o.date, o.amount_cents, o.description, o.reference)
            .filter(
                o.account_id == account_id,
                o.source["sha256"].as_string() != source_sha256,
                o.status.in_(("imported", "posted")),
            )
            .order_by(o.id)
            .yield_per(500)
        ):
            value = key(entry)
            if value in worksheet and len(worksheet[value]) > len(
                observed.get(value, ())
            ):
                others[value].append(entry.id)
    for value in dict.fromkeys([*worksheet, *observed]):
        physical = worksheet.get(value, [])
        retained = sorted(observed.get(value, []))
        candidates = others.get(value, [])
        n, m = len(physical), len(retained)
        common = min(n, m)
        repeated = max(n, m) > 1
        position_set = set(physical)
        positioned = [i for _, i in retained if i is not None]
        verified = sum(i in position_set and len(stored[i]) == 1 for i in positioned)
        counts["stored_rows"] += m
        counts["count_covered"] += common
        counts["repeated_count_covered"] += common if repeated else 0
        counts["positioned_rows"] += len(positioned)
        counts["positions_matched"] += verified
        counts["stored_excess"] += m - common
        counts["worksheet_excess"] += n - common
        counts["possible_other_source_overlap"] += min(n - common, len(candidates))
        if len(positioned) != verified:
            category = "position_conflict"
        elif n != m:
            category = "different_count"
        elif repeated:
            category = "repeated_values"
        else:
            category = "same_count"
        results.append(
            dict(
                classification=category,
                worksheet_count=n,
                stored_count=m,
                positions_checked=len(positioned),
                positions_matched=verified,
                worksheet_rows=physical[:10],
                observation_ids=[i for i, _ in retained[:10]],
                other_source_count=len(candidates) if overlap_check and n > m else None,
                other_observation_ids=candidates[:10],
                samples_truncated=max(n, m, len(candidates)) > 10,
            )
        )
    classes = Counter(r["classification"] for r in results)
    if view == "exceptions":
        results = [r for r in results if r["classification"] != "same_count"]
    totals = {
        k: counts[k]
        for k in (
            "worksheet_data_rows",
            "invalid_worksheet_rows",
            "zero_movement_rows",
            "stored_rows",
            "count_covered",
            "repeated_count_covered",
            "positioned_rows",
            "positions_matched",
            "stored_excess",
            "worksheet_excess",
        )
    }
    return dict(
        **totals,
        method="xls_value_counts",
        compared_fields=["date", "amount_cents", *extra],
        possible_other_source_overlap=(
            counts["possible_other_source_overlap"] if overlap_check else None
        ),
        classification_counts=dict(classes),
        row_count=len(results),
        rows=results[offset : offset + limit],
        next_offset=offset + limit if offset + limit < len(results) else None,
        scope="Counts compare the selected fields with multiplicity for this account, source and sheet, including retained holds and duplicates. Each result is a value group or a single invalid or zero row. Up to ten sample IDs per list. A missing physical position is never inferred. Other-source overlap is a possible count from imported or posted rows on the same account when both extra fields are mapped. Repeated exports may reuse the same candidate. No pairing, posting or completeness is established. Check original statements before any action."
    )
