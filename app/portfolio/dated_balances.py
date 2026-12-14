"""Dated liability headroom, including effective allocation boundaries."""

from collections import defaultdict
from datetime import date, timedelta
from app.models.transactions import TransactionLine
from app.portfolio import models as m
from app.portfolio.ledger_snapshot import LedgerSnapshot


def liability_capacity(db, account_id, start, matches):
    """Minimum exact-scope liability after start, on each reporting basis.

    A future allocation cannot retrospectively supply a missing opening.
    Reuse one account snapshot but project every interval under its own map.
    """
    from app.portfolio.service import digest

    line_ids = db.query(TransactionLine.id).filter_by(account_id=account_id)
    starts = [start] + sorted(
        {
            day
            for (day,) in db.query(m.LineAllocation.date)
            .filter(
                m.LineAllocation.line_id.in_(line_ids), m.LineAllocation.date > start
            )
            .distinct()
        }
    )
    ends = [day - timedelta(days=1) for day in starts[1:]] + [date.max]
    packet = LedgerSnapshot(db, date.max, account_id=account_id)
    current, minimum, history, events = {}, {}, [], set()
    for basis in ("accrual", "modified_cash_bank_posting"):
        original = [row for row in packet.project(start, basis=basis) if matches(row)]
        current[basis] = sum(
            row["credit_cents"] - row["debit_cents"] for row in original
        )
        minimum[basis] = current[basis]
        for lo, hi in zip(starts, ends):
            rows = [row for row in packet.project(hi, basis=basis) if matches(row)]
            history.append(
                {
                    "start": str(lo),
                    "end": str(hi),
                    "basis": basis,
                    "rows_digest": digest(rows),
                }
            )
            events.update(row["event_id"] for row in rows)
            changes = defaultdict(int)
            running = 0
            for row in rows:
                amount = row["credit_cents"] - row["debit_cents"]
                if row["date"] < lo.isoformat():
                    running += amount
                else:
                    changes[row["date"]] += amount
            changes[lo.isoformat()] += 0
            for day, amount in sorted(changes.items()):
                running += amount
                minimum[basis] = min(minimum[basis], running)
    return {
        "current": current,
        "minimum": minimum,
        "history_digest": digest(history),
        "source_event_ids": sorted(events),
    }


def fund_movements(packet, funds):
    """Yield dated deltas, including the effective day of each allocation revision."""
    for line in packet.rows:
        posted = line["date"]
        amounts = {line["fund_id"]: line["debit_cents"] - line["credit_cents"]}
        by_day = {posted: (line["event_id"], amounts)}
        for day, revision_id, components in packet.allocations.get(line["line_id"], ()):
            amounts = defaultdict(int)
            for component in components:
                amounts[component.get("fund_id")] += component["amount_cents"]
            by_day[max(posted, day.isoformat())] = (revision_id, amounts)
        previous = {}
        for day, (effective_event, amounts) in sorted(by_day.items()):
            for fund in funds & (amounts.keys() | previous.keys()):
                delta = amounts.get(fund, 0) - previous.get(fund, 0)
                if delta:
                    yield day, fund, delta, line, effective_event
            previous = amounts


def outgoing_fund_availability(packet, withdrawal_days):
    """Check historical closes and a withdrawal-day floor independent of bank ordering.

    Each physical line enters on its posting date. Later replacements contribute
    only the change in that line's fund balance on their effective date. A day's
    negative changes bound the cash needed if every debit precedes every credit.
    """
    from app.portfolio.service import fail

    if packet.adjustments:
        fail(
            "funding_basis",
            "Review bank basis adjustments before certifying source cash",
        )
    changes = {fund: defaultdict(list) for fund in withdrawal_days}
    for day, fund, delta, _, _ in fund_movements(packet, withdrawal_days.keys()):
        changes[fund][day].append(delta)

    proofs = []
    for fund, days in sorted(withdrawal_days.items()):
        start = min(days)
        floor_by_day = {}
        closing_minimum = None
        balance = 0
        for day in sorted(changes[fund].keys() | days):
            movements = changes[fund][day]
            floor = balance + sum(value for value in movements if value < 0)
            balance += sum(movements)
            if day < start:
                continue
            if day in days:
                floor_by_day[day] = floor
            if balance < 0 or (day in days and floor < 0):
                fail(
                    "funding_availability",
                    "The identified fund lacks supported cash at a historical boundary",
                    {
                        "fund_id": fund,
                        "date": day,
                        "closing_cents": balance,
                        "withdrawal_day_floor_cents": floor if day in days else None,
                    },
                )
            closing_minimum = (
                balance if closing_minimum is None else min(closing_minimum, balance)
            )
        proofs.append(
            {
                "fund_id": fund,
                "minimum_closing_cents": closing_minimum,
                "withdrawal_day_floor_cents": floor_by_day,
            }
        )
    return proofs


def fund_rollforward(db, account_id, fund_id, start, end, offset, limit, expected):
    from app.portfolio.service import scope, get, fail
    from app.portfolio.reports import read_snapshot
    from app.portfolio.agent_exports import book_digest

    read_snapshot(db)
    stamp = book_digest(db)
    if (offset or expected is not None) and stamp != expected:
        fail("stale_export", "Restart the report at the current book revision")
    bank = scope(db, account_id)
    fund = get(db, m.Fund, fund_id)
    if bank.role != "bank" or fund.holder_entity_id != bank.entity_id or start > end:
        fail(
            "fund_scope",
            "Select one bank and its holder's fund, with an ordered date range",
        )
    packet = LedgerSnapshot(db, end, account_id=account_id)
    if packet.adjustments:
        fail(
            "funding_basis", "Review bank basis adjustments before tracing source cash"
        )
    movements = sorted(
        fund_movements(packet, {fund_id}), key=lambda row: (row[0], row[3]["line_id"])
    )
    opening = sum(delta for day, _, delta, _, _ in movements if day < start.isoformat())
    closing = opening
    daily = {}
    rows = []
    for day, _, delta, line, effective_event in movements:
        if day < start.isoformat():
            continue
        if day not in daily:
            daily[day] = {"date": day, "opening_cents": closing, "floor_cents": closing}
        closing += delta
        daily[day]["floor_cents"] += min(0, delta)
        daily[day]["closing_cents"] = closing
        rows.append(
            {
                "date": day,
                "line_id": line["line_id"],
                "source_event_id": line["event_id"],
                "effective_event_id": effective_event,
                "delta_cents": delta,
            }
        )
    page = rows[offset : offset + limit]
    if page:
        details = (
            db.query(
                TransactionLine.id,
                TransactionLine.description,
                m.Event.description,
                m.Event.source,
            )
            .join(
                m.JournalScope,
                m.JournalScope.transaction_id == TransactionLine.transaction_id,
            )
            .join(m.Event, m.Event.id == m.JournalScope.event_id)
            .filter(TransactionLine.id.in_({r["line_id"] for r in page}))
        )
        by_line = {
            line_id: (line_memo or event_memo, source.get("observation_id"))
            for line_id, line_memo, event_memo, source in details
        }
        for row in page:
            memo, observation_id = by_line[row["line_id"]]
            row.update(
                memo=memo, observation_id=observation_id, day_balance=daily[row["date"]]
            )
    return {
        "account_id": account_id,
        "fund_id": fund_id,
        "start": start.isoformat(),
        "end": end.isoformat(),
        "book_digest": stamp,
        "opening_cents": opening,
        "net_change_cents": closing - opening,
        "closing_cents": closing,
        "movement_count": len(rows),
        "rows": page,
        "next_offset": offset + limit if offset + limit < len(rows) else None,
        "scope": "Recorded cash attribution. Daily floors charge debits before credits. Physical order within a day and sufficiency of source evidence require separate review.",
    }
