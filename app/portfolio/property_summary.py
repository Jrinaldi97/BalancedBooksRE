"""A single pass over property activity, including lines with no property.

The separate tenant system remains responsible for leases, billing, occupancy
and rent due. These are property dimensions of the posted books.
"""

from collections import Counter, defaultdict

from app.models.accounts import Account
from app.portfolio import models as m, reports
from app.portfolio.ledger_snapshot import iter_ledger
from app.portfolio.periods import Columns, PropertyMetric
from typing import get_args
from app.portfolio.statement_pack import report_snapshot
from app.portfolio.service import fail, get

_FIELDS = get_args(PropertyMetric)


def summary(
    db,
    start,
    end,
    *,
    basis="accrual",
    entity_id=None,
    property_id=None,
    view="properties",
    unassigned_only=False,
    offset=0,
    limit=50,
    expected_book_digest=None,
    period=None,
    metric=None,
    for_export=False,
):
    """Reconcile the same scope by property or by property and entity."""
    if start > end:
        fail("date_range", "Report end precedes start")
    if basis not in ("accrual", "modified_cash_bank_posting") or view not in (
        "properties",
        "property_entity",
    ):
        fail("report_scope", "Choose a statement basis and a property view")
    if property_id is not None and unassigned_only:
        fail("report_scope", "Choose a property or unassigned lines alone")
    if metric is not None and period is None:
        fail("period", "Choose a period for the selected measure")
    columns = (
        Columns(
            start,
            end,
            period,
            metric if metric is not None else "net_income_cents",
            _FIELDS,
        )
        if period is not None
        else None
    )
    stamp = report_snapshot(db, offset, limit, expected_book_digest)
    if entity_id is not None:
        get(db, m.Entity, entity_id)
    if property_id is not None:
        get(db, m.Property, property_id)
    first = start.isoformat()
    entities = [entity_id] if entity_id is not None else None
    totals = Counter()
    buckets = defaultdict(Counter)
    participants = defaultdict(set)

    def record(pid, eid, day, field, amount):
        key = (pid, eid if view == "property_entity" else None)
        participants[key].add(eid)
        buckets[key][field] += amount
        if columns:
            columns.add(key, day, field, amount)

    # The ledger already projects dated allocations and basis adjustments.
    # Automatic reciprocal eliminations never affect these selected roles.
    for line in iter_ledger(
        db,
        end,
        entity_ids=entities,
        property_id=property_id,
        basis=basis,
        property_start=start,
    ):
        pid = line.get("property_id")
        if unassigned_only and pid is not None:
            continue
        amount = line["debit_cents"] - line["credit_cents"]
        role = line["role"]
        current = not reports.before_period(line, first)
        eid, day = line["entity_id"], line["date"]
        if role in ("deposit", "last_month_rent"):
            field = role + ("_change_cents" if current else "_opening_cents")
            record(pid, eid, day, field, -amount)
            record(pid, eid, day, role + "_ending_cents", -amount)
        elif current and line["type"] in reports.PL:
            if line["type"] == "income":
                record(pid, eid, day, "income_cents", -amount)
            elif line["type"] == "cogs":
                record(pid, eid, day, "cost_of_goods_sold_cents", amount)
            else:
                record(pid, eid, day, "expense_cents", amount)
            record(pid, eid, day, "net_income_cents", -amount)
        elif current and role == "bank" and not line["virtual"]:
            record(pid, eid, day, "bank_movement_cents", amount)

    # Keep management activity separate. A designated settlement may be on
    # a different date from the recognized expense or accrued income.
    allocation = m.ManagementAllocation
    q = (
        db.query(
            allocation.property_id,
            allocation.entity_id,
            allocation.amount_cents,
            allocation.date,
            Account.account_type,
        )
        .join(Account, Account.id == allocation.account_id)
        .filter(allocation.date.between(start, end))
    )
    if entity_id is not None:
        q = q.filter(allocation.entity_id == entity_id)
    if property_id is not None:
        q = q.filter(allocation.property_id == property_id)
    if unassigned_only:
        q = q.filter(allocation.property_id.is_(None))
    for pid, eid, amount, posted, kind in q.yield_per(512):
        day = posted.isoformat() if columns else None
        if kind.value == "income":
            record(pid, eid, day, "bank_management_income_cents", amount)
        elif kind.value in ("expense", "cogs"):
            record(pid, eid, day, "bank_management_expense_cents", -amount)
        else:
            record(pid, eid, day, "bank_management_other_cents", amount)
        record(pid, eid, day, "bank_management_net_cents", amount)

    properties = reports._lookup(
        db, m.Property, (pid for pid, _ in buckets if pid is not None), m.Property.name
    )
    keys = sorted(buckets, key=lambda k: (k[0] is None, k[0] or 0, k[1] or 0))
    for values in buckets.values():
        totals.update(values)
    if columns:
        limit = columns.page_size(limit)
    if for_export:
        if not columns or offset or len(keys) * len(columns.ends) > 250000:
            fail("export_bounds", "Choose a period and at most 250,000 property cells")
        limit = len(keys)
    rows = []
    for pid, eid in keys[offset : offset + limit]:
        key = (pid, eid)
        rows.append(
            dict(
                property_id=pid,
                property_name=properties[pid].name if pid else None,
                unassigned=pid is None,
                entity_id=eid,
                entity_ids=sorted(participants[key]),
                **{k: buckets[key][k] for k in _FIELDS},
                **(
                    {"period_values": columns.values(buckets[key], key)}
                    if columns
                    else {}
                ),
            )
        )
    return dict(
        start=start.isoformat(),
        end=end.isoformat(),
        basis=basis,
        view=view,
        filters=dict(
            entity_id=entity_id,
            property_id=property_id,
            unassigned_only=unassigned_only,
        ),
        book_digest=stamp,
        readiness="provisional",
        property_count=len(properties),
        row_count=len(keys),
        rows=rows,
        next_offset=offset + limit if offset + limit < len(keys) else None,
        totals={k: totals[k] for k in _FIELDS},
        **(columns.metadata(totals) if columns else {}),
        notes=[
            "Totals cover every filtered row once, in USD cents. The two views regroup the same lines. A null property means no property was assigned, including general company activity.",
            "Rows require a period income, expense, bank movement or management allocation, or a deposit or last-month rent entry through the cutoff. Omitted properties may lack coverage.",
            "Net income follows the chosen statement basis. Bank management follows recorded allocations. Bank movement is the change in posted bank lines, excluding virtual adjustments and cash equivalents. A property reallocation can change two property balances without an external bank transaction.",
            "Deposit and last-month rent amounts are credit-normal posted liabilities. Reconcile supporting records separately. They cannot establish available cash, occupancy, amounts owed by tenants or funds held in trust.",
        ],
    )
