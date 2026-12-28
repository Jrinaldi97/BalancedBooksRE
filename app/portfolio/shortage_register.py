"""Page open shortage alerts without loading or changing their resolution proofs."""

from collections import Counter, defaultdict

from app.models.accounts import Account
from app.portfolio import models as m
from app.portfolio.agent_exports import book_digest
from app.portfolio.assessments import alert_scope, classify_shortage
from app.portfolio.dated_balances import fund_movements
from app.portfolio.ledger_snapshot import LedgerSnapshot
from app.portfolio.reports import read_snapshot
from app.portfolio.review_workspace import current_records
from app.portfolio.service import fail, get


def _balances(db, account_id, funds, through, days):
    """Compute every requested close in a single pass over one bank's history.

    A scope of None is the *whole bank*, including attributed lines. A fund
    close changes when a later allocation takes effect, never before then.
    """
    packet = LedgerSnapshot(db, through, account_id=account_id, adjustments=False)
    raw = defaultdict(Counter)
    deltas = defaultdict(Counter)
    first_revision = None
    for row in packet.rows:
        day = row["date"]
        amount = row["debit_cents"] - row["credit_cents"]
        raw[day][None] += amount
        if row["fund_id"] in funds:
            raw[day][row["fund_id"]] += amount
        revisions = packet.allocations.get(row["line_id"])
        if revisions:
            first = max(day, revisions[0][0].isoformat())
            if first_revision is None or first < first_revision:
                first_revision = first
    for day, fund, delta, *_ in fund_movements(packet, funds):
        deltas[day][fund] += delta
    original = Counter()
    effective = Counter()
    result = {}
    for day in sorted(days | raw.keys() | deltas.keys()):
        original.update(raw.get(day, {}))
        effective.update(deltas.get(day, {}))
        effective[None] = original[None]
        if day in days:
            result[day] = (
                original.copy(),
                effective.copy(),
                bool(first_revision and first_revision <= day),
            )
    return result


def register(
    db,
    through,
    *,
    entity_id=None,
    account_id=None,
    fund_id=None,
    scope=None,
    view="groups",
    offset=0,
    limit=50,
    expected_book_digest=None,
):
    read_snapshot(db)
    stamp = book_digest(db)
    if (offset or expected_book_digest is not None) and stamp != expected_book_digest:
        fail("stale_export", "Restart the shortage register at the current revision")
    if view not in ("groups", "alerts") or offset < 0 or not 1 <= limit <= 200:
        fail("export_bounds", "Choose groups or alerts and a page of 1 to 200")
    if (fund_id is not None and scope not in (None, "fund")) or (
        account_id is not None and scope == "unknown"
    ):
        fail("alert_scope", "The scope and bank or fund filters conflict")
    if entity_id is not None:
        get(db, m.Entity, entity_id)
    banks = {
        aid: (holder, name, start)
        for aid, holder, name, start in db.query(
            m.AccountScope.account_id,
            m.AccountScope.entity_id,
            Account.name,
            m.AccountScope.coverage_start,
        )
        .join(Account, Account.id == m.AccountScope.account_id)
        .filter(m.AccountScope.role == "bank")
    }
    funds = {f.id: f for f in db.query(m.Fund.id, m.Fund.holder_entity_id, m.Fund.code)}
    if account_id is not None and (
        account_id not in banks or (entity_id and banks[account_id][0] != entity_id)
    ):
        fail("alert_scope", "Choose a bank belonging to the selected holder")
    if fund_id is not None and (
        fund_id not in funds
        or (entity_id and funds[fund_id].holder_entity_id != entity_id)
        or (account_id and banks[account_id][0] != funds[fund_id].holder_entity_id)
    ):
        fail("alert_scope", "Choose a fund belonging to the selected holder")
    r = m.ReviewItem
    # Match shortage_assessment's treatment of software limitations. Use
    # the current type history, never a keyword in the review narrative.
    history = m.ResearchRecord
    retyped = (
        current_records(db)
        .filter(
            history.kind == "review_type",
            history.payload["original_code"].as_string() == "actual_shortage",
        )
        .with_entities(history.review_id)
    )
    query = (
        db.query(r.id, r.code, r.detail, r.entity_id, r.event_id, m.Event.date)
        .outerjoin(m.Event, m.Event.id == r.event_id)
        .filter(
            r.status == "open",
            (r.code == "actual_shortage")
            | (r.code.in_(("software_limitation", "evidence_gap")) & r.id.in_(retyped)),
        )
    )
    if entity_id is not None:
        query = query.filter(r.entity_id == entity_id)
    by_account = defaultdict(list)
    later = 0
    evidence_gaps = 0
    for record in query.order_by(r.id):
        bank, fund = alert_scope(record.detail) or (None, None)
        if (
            record.date is None
            or bank not in banks
            or banks[bank][0] != record.entity_id
            or (
                fund is not None
                and (
                    fund not in funds
                    or funds[fund].holder_entity_id != record.entity_id
                )
            )
        ):
            # Preserve unparseable and inconsistent cases without guessing a bank.
            bank = fund = None
        kind = "unknown" if bank is None else "bank" if fund is None else "fund"
        if (
            (account_id is not None and bank != account_id)
            or (fund_id is not None and fund != fund_id)
            or (scope is not None and kind != scope)
        ):
            continue
        if record.date and record.date > through:
            later += 1
            continue
        if record.code == "evidence_gap":
            # An evidence gap remains open but cannot be individually assessed.
            evidence_gaps += 1
            continue
        by_account[bank].append((record, fund, kind))

    alerts = []
    grouped = defaultdict(list)
    cutoff = through.isoformat()
    for bank, records in by_account.items():
        if bank is not None:
            closes = _balances(
                db,
                bank,
                {fid for _, fid, _ in records if fid is not None},
                through,
                {r.date.isoformat() for r, *_ in records} | {cutoff},
            )
        for record, fund, kind in records:
            day = record.date.isoformat() if record.date else None
            historical = current = original = None
            classification = "unknown_alert_scope"
            if bank is not None:
                before, after, revised = closes[day]
                historical, current, original = (
                    after[fund],
                    closes[cutoff][1][fund],
                    before[fund],
                )
                classification = classify_shortage(
                    banks[bank][2], record.date, historical, original, current, revised
                )
            alert = dict(
                review_id=record.id,
                review_code=record.code,
                original_event_id=record.event_id,
                entity_id=record.entity_id,
                account_id=bank,
                fund_id=fund,
                scope=kind,
                alert_date=day,
                original_scope_balance_cents=original,
                effective_historical_balance_cents=historical,
                effective_current_balance_cents=current,
                classification=classification,
            )
            alerts.append(alert)
            grouped[(record.entity_id, bank, fund, kind)].append(alert)

    groups = []
    for (holder, bank, fund, kind), items in grouped.items():
        days = {a["alert_date"] for a in items if a["alert_date"]}
        groups.append(
            dict(
                entity_id=holder,
                account_id=bank,
                account_name=banks[bank][1] if bank else None,
                fund_id=fund,
                fund_code=funds[fund].code if fund else None,
                scope=kind,
                first_alert_date=min(days, default=None),
                last_alert_date=max(days, default=None),
                distinct_alert_dates=len(days),
                open_alerts=len(items),
                by_review_code=dict(Counter(a["review_code"] for a in items)),
                example_review_id=items[0]["review_id"],
                effective_current_balance_cents=items[0][
                    "effective_current_balance_cents"
                ],
                by_classification=dict(Counter(a["classification"] for a in items)),
            )
        )
    groups.sort(key=lambda x: (-x["open_alerts"], x["example_review_id"]))
    alerts.sort(key=lambda x: x["review_id"])
    rows = groups if view == "groups" else alerts
    return dict(
        book_digest=stamp,
        through=cutoff,
        view=view,
        open_alerts=len(alerts),
        excluded_after_cutoff=later,
        excluded_evidence_gaps=evidence_gaps,
        group_count=len(groups),
        by_review_code=dict(Counter(a["review_code"] for a in alerts)),
        by_classification=dict(Counter(a["classification"] for a in alerts)),
        rows=rows[offset : offset + limit],
        next_offset=offset + limit if offset + limit < len(rows) else None,
        limitations=[
            "Open actual_shortage reviews through the cutoff include those retyped as software_limitation. Undated or ambiguous scopes stay unknown.",
            "Open shortages retyped as evidence_gap are counted separately in excluded_evidence_gaps because they cannot be individually assessed.",
            "Balances are recorded end-of-day positions, not amounts owed. Repeated alerts and bank/fund scopes overlap. Do not add them.",
            "Later cash does not establish restoration or intraday availability. Review each shortage_assessment and the source documents.",
        ],
    )
