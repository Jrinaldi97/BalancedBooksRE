"""Comparative, paged views of the native statements, pinned to one book revision."""

from collections import Counter
from typing import Literal

from app.models.accounts import Account
from app.portfolio import models as m, reports
from app.portfolio.agent_exports import book_digest
from app.portfolio.service import fail, get

Section = Literal[
    "summary",
    "balance_sheet",
    "income_statement",
    "noncash",
    "mixed_financing",
    "basis_adjustments",
    "group_adjustments",
    "limitations",
]
Basis = Literal["accrual", "modified_cash_bank_posting"]
ORDER = ("asset", "liability", "equity", "income", "cogs", "expense")


def report_snapshot(db, offset, limit, expected):
    reports.read_snapshot(db)
    stamp = book_digest(db)
    if (offset or expected is not None) and expected != stamp:
        fail("stale_export", "Restart the report at the current book revision")
    if offset < 0 or not 1 <= limit <= 200:
        fail("export_bounds", "Choose a nonnegative offset and a page of 1 to 200")
    return stamp


def _totals(report):
    earnings = Counter()
    for line in report["income_statement"]["lines"]:
        earnings[line["type"]] += line["amount_cents"]
    flow = report["cash_flows"]
    return {
        "balance_sheet": {
            k: v for k, v in report["balance_sheet"].items() if k.endswith("_cents")
        },
        "income_statement": {
            "income_cents": earnings["income"],
            "cost_of_goods_sold_cents": earnings["cogs"],
            "expense_cents": earnings["expense"],
            "net_income_cents": report["income_statement"]["net_income_cents"],
        },
        "changes_in_equity": report["changes_in_equity"],
        "cash_flows": {
            "beginning_cents": flow["beginning_cents"],
            **{
                key + "_cents": flow["sections_cents"].get(key, 0)
                for key in (
                    "operating",
                    "investing",
                    "financing",
                    "internal_transit",
                    "unclassified",
                )
            },
            "net_change_cents": flow["net_change_cents"],
            "ending_cents": flow["ending_cents"],
        },
        "basis_reconciliation": {
            k: v
            for k, v in report["basis_reconciliation"].items()
            if k.endswith("_cents")
        },
        "checks": report["checks"],
    }


def _period(report):
    # Preserve individual event IDs in the limitations section without
    # letting thousands of similar warnings obscure the other controls.
    notes = report["limitations"]
    unclassified = sum(
        t.startswith("Cash flow classification missing on event ") for t in notes
    )
    coverage = sum(t.startswith("Bank account ") for t in notes)
    summary = [
        t
        for t in notes
        if not t.startswith(
            ("Bank account ", "Cash flow classification missing on event ")
        )
    ]
    if coverage:
        summary.append(
            f"{coverage} bank accounts have a missing or late coverage start."
        )
    if unclassified:
        summary.append(
            f"Cash flow classification is incomplete for {unclassified} events."
        )
    return dict(
        start=report["start"],
        end=report["end"],
        totals=_totals(report),
        source_events=len(report["source_event_ids"]),
        noncash_events=len(report["cash_flows"]["noncash_events"]),
        mixed_financing_events=len(report["cash_flows"]["mixed_financing_events"]),
        elimination_lines=len(report["eliminations"]),
        group_adjustments=len(report["group_adjustments"]),
        basis_adjustments=len(report["basis_reconciliation"]["adjustments"]),
        limitation_count=len(report["limitations"]),
        limitations=summary[:8],
        limitations_truncated=len(summary) > 8,
        limitations_grouped=bool(coverage or unclassified),
    )


def _accounts(primary, prior, section):
    lines = {r["account_id"]: r for r in primary[section]["lines"]}
    old = {r["account_id"]: r for r in prior[section]["lines"]} if prior else {}
    result = []
    for key in lines.keys() | old.keys():
        # Only zero-fill an absent *account line* within the same approved
        # perimeter. An omitted comparison is never a zero comparison.
        info = lines.get(key) or old[key]
        now = lines[key]["amount_cents"] if key in lines else 0
        previous = old[key]["amount_cents"] if key in old else 0
        result.append(
            dict(
                **{k: info[k] for k in ("account_id", "entity_id", "type", "name")},
                current_cents=now,
                comparison_cents=previous if prior else None,
                change_cents=now - previous if prior else None,
            )
        )
    return sorted(
        result,
        key=lambda r: (
            ORDER.index(r["type"]),
            r["entity_id"],
            r["name"].casefold(),
            r["account_id"],
        ),
    )


def _notes(label, report):
    for text in report["limitations"]:
        yield dict(period=label, text=text)


def _financing(label, report, section):
    for event in report["cash_flows"][section + "_events"]:
        for line in event["lines"]:
            yield dict(
                period=label,
                event_id=event["event_id"],
                **{
                    k: line.get(k)
                    for k in (
                        "date",
                        "entity_id",
                        "property_id",
                        "account_id",
                        "name",
                        "role",
                        "line_id",
                        "debit_cents",
                        "credit_cents",
                        "allocation_event_id",
                    )
                },
            )


def _group_lines(db, label, report):
    """Workpapers through the cutoff, including entries with no effect on income."""
    groups = report["group_adjustments"]
    ids = {ln["account_id"] for group in groups for ln in group["lines"]}
    accounts = reports._lookup(db, Account, ids, Account.name)
    holders = {}
    # The account scope uses account_id instead of id as its primary key.
    ordered = sorted(ids)
    for i in range(0, len(ordered), 500):
        holders.update(
            dict(
                db.query(m.AccountScope.account_id, m.AccountScope.entity_id)
                .filter(m.AccountScope.account_id.in_(ordered[i : i + 500]))
                .all()
            )
        )
    for group in groups:
        for number, line in enumerate(group["lines"], 1):
            ident = line["account_id"]
            yield dict(
                period=label,
                date=group["date"],
                group_adjustment_id=group["id"],
                adjustment_basis=group["basis"],
                adjustment_line_number=number,
                entity_id=holders[ident],
                property_id=line.get("property_id"),
                account_id=ident,
                name=accounts[ident].name,
                debit_cents=line["debit_cents"],
                credit_cents=line["credit_cents"],
                reason=group["reason"][:320],
                reason_truncated=len(group["reason"]) > 320,
            )
        # Identify which source events the workpaper removes from group cash
        # flows without treating the reference as another monetary line.
        for event_id in sorted(set(group.get("cash_flow_event_ids") or [])):
            yield dict(
                period=label,
                date=group["date"],
                group_adjustment_id=group["id"],
                adjustment_basis=group["basis"],
                event_id=event_id,
                reason="Cash flow event referenced by this group adjustment",
                reason_truncated=False,
            )


def _adjustments(label, report):
    for item in report["basis_reconciliation"]["adjustments"]:
        yield dict(
            period=label,
            event_id=item.get("event_id"),
            group_adjustment_id=item.get("group_adjustment_id"),
            net_income_difference_cents=item["net_income_difference_cents"],
            reason=(item["reason"] or "")[:320],
            reason_truncated=len(item["reason"] or "") > 320,
        )


def compile_pack(
    db,
    start,
    end,
    *,
    basis="accrual",
    entity_ids=None,
    property_id=None,
    group_id=None,
    compare_start=None,
    compare_end=None,
    expected_book_digest=None,
    offset=0,
    limit=50,
    section="summary",
    for_export=False,
):
    stamp = report_snapshot(db, offset, limit, expected_book_digest)
    if (compare_start is None) != (compare_end is None):
        fail("comparison_period", "Provide both dates for the comparison period")
    if compare_start and compare_start > compare_end:
        fail("date_range", "Comparison end precedes start")
    args = (entity_ids, property_id, basis, group_id)
    primary = reports.statements(db, start, end, *args)
    prior = (
        reports.statements(db, compare_start, compare_end, *args)
        if compare_start
        else None
    )
    current = _period(primary)
    comparison = _period(prior) if prior else None
    selected = primary["entity_ids"]
    changes = None
    if prior:
        if set(prior["entity_ids"]) != set(selected):
            fail("group_scope", "The two reporting periods must have the same members")
        changes = {
            group: {k: v - comparison["totals"][group][k] for k, v in totals.items()}
            for group, totals in current["totals"].items()
        }
    names = reports._lookup(db, m.Entity, selected, m.Entity.name)
    info = dict(
        book_digest=stamp,
        readiness="provisional",
        basis=basis,
        basis_label=primary["basis_label"],
        scope_label=primary["scope_label"],
        entity_ids=selected,
        entities=[dict(entity_id=i, name=names[i].name) for i in selected],
        property_id=property_id,
        property_name=get(db, m.Property, property_id).name if property_id else None,
        group_id=group_id,
        current=current,
        comparison=comparison,
        changes=changes,
        notes=[
            "USD cents. Changes are current less comparison. Balance sheets use each end date. Other statements cover each inclusive period.",
            "Zero means no net account line in the selected scope. A missing comparison is null. Check coverage and limitations before interpreting changes.",
            "Use statement_activity with the same dates, scope and basis to inspect each account. The noncash screen shows asset, project and debt entries without a linked cash posting. Review mixed financing separately. Neither screen adds to cash totals.",
        ],
    )

    if group_id is not None:
        info["notes"].append(
            "Group adjustments include workpapers through each period end on the selected basis. They can be carried forward. Cash event references are identifiers only. Income differences between bases are shown separately."
        )

    def rows_for(key):
        if key in ("income_statement", "balance_sheet"):
            return _accounts(primary, prior, key)
        if key == "summary":
            return []
        make = {
            "limitations": _notes,
            "noncash": lambda label, report: _financing(label, report, key),
            "mixed_financing": lambda label, report: _financing(label, report, key),
            "basis_adjustments": _adjustments,
            "group_adjustments": lambda label, report: _group_lines(db, label, report),
        }.get(key)
        if not make:
            fail("report_section", "Unknown statement section")
        rows = list(make("current", primary))
        if prior:
            rows.extend(make("comparison", prior))
        return rows

    if for_export:
        return {
            **info,
            "sections": {
                k: rows_for(k)
                for k in (
                    "balance_sheet",
                    "income_statement",
                    "noncash",
                    "mixed_financing",
                    "basis_adjustments",
                    "group_adjustments",
                    "limitations",
                )
            },
        }
    rows = rows_for(section)
    return {
        **info,
        "section": section,
        "row_count": len(rows),
        "rows": rows[offset : offset + limit],
        "next_offset": offset + limit if offset + limit < len(rows) else None,
    }


def activity(
    db,
    account_id,
    start,
    end,
    *,
    basis="accrual",
    entity_ids=None,
    property_id=None,
    group_id=None,
    offset=0,
    limit=50,
    expected_book_digest=None,
):
    stamp = report_snapshot(db, offset, limit, expected_book_digest)
    projected, selected, _, eliminations, _, _ = reports.statement_rows(
        db, start, end, entity_ids, property_id, basis, group_id, account_id=account_id
    )
    account = get(db, Account, account_id)
    owner = get(db, m.AccountScope, account_id).entity_id
    kind = account.account_type.value
    direction = 1 if kind in ("asset", "expense", "cogs") else -1
    from_zero = kind in reports.PL
    opening = 0
    entries = []
    eliminated = {id(r) for r in eliminations}
    first = start.isoformat()
    for row in projected:
        if reports.before_period(row, first):
            if not from_zero:
                opening += direction * (row["debit_cents"] - row["credit_cents"])
        else:
            entries.append(row)
    # Journal order is already stable within each day. Bring dated virtual
    # rows beside the posted entries they change without inventing a timestamp.
    entries.sort(key=lambda r: r["date"])
    running = opening
    page = []
    for i, row in enumerate(entries):
        delta = direction * (row["debit_cents"] - row["credit_cents"])
        running += delta
        if not offset <= i < offset + limit:
            continue
        event_id = row["event_id"]
        origin = (
            "group_adjustment"
            if event_id < 0
            else (
                "elimination"
                if id(row) in eliminated
                else "basis_adjustment" if row["virtual"] else "journal"
            )
        )
        page.append(
            dict(
                date=row["date"],
                event_id=event_id if event_id > 0 else None,
                group_adjustment_id=-event_id if event_id < 0 else None,
                line_id=row.get("line_id"),
                property_id=row.get("property_id"),
                fund_id=row.get("fund_id"),
                origin=origin,
                allocation_event_id=row.get("allocation_event_id"),
                classification_event_id=row.get("classification_event_id"),
                debit_cents=row["debit_cents"],
                credit_cents=row["credit_cents"],
                amount_cents=delta,
                running_balance_cents=running,
            )
        )
    return dict(
        book_digest=stamp,
        account_id=account_id,
        name=account.name,
        type=kind,
        entity_id=owner,
        entity_ids=selected,
        property_id=property_id,
        group_id=group_id,
        basis=basis,
        start=first,
        end=end.isoformat(),
        from_zero=from_zero,
        natural_balance="debit" if direction == 1 else "credit",
        opening_cents=opening,
        period_change_cents=running - opening,
        ending_cents=running,
        row_count=len(entries),
        rows=page,
        next_offset=offset + limit if offset + limit < len(entries) else None,
        scope="Effective statement lines at the report cutoff. Income and expenses start at zero. Opening balances include explicit opening rows on the start date. Virtual entries change presentation only.",
    )
