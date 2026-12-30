"""Source-linked portfolio statements in integer cents, never stored balances."""

from collections import defaultdict
import json

from sqlalchemy import ARRAY, BigInteger, cast, func, select

from app.models.accounts import Account
from app.models.transactions import Transaction, TransactionLine
from app.portfolio import models as m
from app.portfolio.schemas import MAX_ID
from app.portfolio.service import cents, values, get, fail

PL = {"income", "expense", "cogs"}


def read_snapshot(db):
    # SQLite's legacy transaction mode does not begin on SELECT alone.
    # Pin all queries contributing to a packet to the same database snapshot.
    if db.bind.dialect.name == "sqlite":
        connection = db.connection()
        if not connection.connection.driver_connection.in_transaction:
            connection.exec_driver_sql("BEGIN")


def ledger(
    db,
    end,
    entity_ids=None,
    property_id=None,
    account_id=None,
    basis="accrual",
    event_ids=None,
):
    from app.portfolio.ledger_snapshot import iter_ledger

    return list(
        iter_ledger(
            db,
            end,
            entity_ids=entity_ids,
            account_id=account_id,
            event_ids=event_ids,
            property_id=property_id,
            basis=basis,
        )
    )


def _bound_ids(db, ids):
    """Bind large ID sets as one array, preserving the indexed side of IN."""
    if len(ids) > 500:
        dialect = db.get_bind().dialect.name
        if dialect == "sqlite":
            values = func.json_each(json.dumps(list(ids))).table_valued("value")
            return select(values.c.value)
        if dialect == "postgresql":
            return select(func.unnest(cast(list(ids), ARRAY(BigInteger))))
    return ids


def _id_batches(db, ids):
    """Bound bind parameters and round trips when tracing a whole portfolio."""
    dialect = db.get_bind().dialect.name
    size = 8192 if dialect in ("sqlite", "postgresql") else 500
    for start in range(0, len(ids), size):
        yield _bound_ids(db, ids[start : start + size])


def _lookup(db, model, ids, *columns):
    """Read requested scalar columns in bounded batches and reject missing IDs."""
    selected = sorted(set(ids))
    result = {}
    for batch in _id_batches(db, selected):
        result.update(
            (row[0], row)
            for row in db.query(model.id, *columns).filter(model.id.in_(batch))
        )
    for ident in selected:
        if ident not in result:
            fail("not_found", f"{model.__name__} {ident} does not exist")
    return result


def _group_accounts(db, ids):
    """Resolve group and basis adjustment accounts with their registered scopes."""
    scope = m.AccountScope
    result = {}
    for batch in _id_batches(db, sorted(ids)):
        result.update(
            (row.id, row)
            for row in db.query(
                Account.id,
                Account.name,
                Account.account_type,
                scope.entity_id,
                scope.role,
            )
            .join(scope, scope.account_id == Account.id)
            .filter(Account.id.in_(batch))
        )
    for ident in ids - result.keys():
        # Preserve the original missing account or holder error.
        get(db, Account, ident)
        get(db, scope, ident)
    return result


def statement_rows(
    db,
    start,
    end,
    entity_ids=None,
    property_id=None,
    basis="accrual",
    group_id=None,
    *,
    account_id=None,
    _comparison=None,
):
    """Shared period projection for statements and account drill-downs.

    Resolve group membership and eliminations before showing the effective
    account balance. A specific account filter also applies to group entries.
    """
    read_snapshot(db)
    if (
        property_id is not None
        and property_id <= 0
        or group_id is not None
        and group_id <= 0
    ):
        fail("report_scope", "Property and reporting group IDs must be positive")
    if entity_ids is not None and not entity_ids:
        fail("report_scope", "Select at least one entity or omit the entity filter")
    if entity_ids and any(
        type(i) is not int or not 1 <= i <= MAX_ID for i in entity_ids
    ):
        fail("report_scope", "Choose valid entity IDs within the database range")
    if entity_ids and len(set(entity_ids)) != len(entity_ids):
        fail("report_scope", "Select each reporting entity only once")
    if basis not in ("accrual", "modified_cash_bank_posting"):
        fail("report_basis", "Unsupported financial statement basis")
    if start > end:
        fail("date_range", "Report end precedes start")
    report_group = get(db, m.ReportingGroup, group_id) if group_id else None
    if report_group:
        if entity_ids or property_id:
            fail(
                "group_scope",
                "Choose the approved group alone; property and entity filters would change its perimeter",
            )
        if start < report_group.start or (report_group.end and end > report_group.end):
            fail(
                "group_dates",
                "Report period must be within the approved dated perimeter",
            )
        entity_ids = [
            x.entity_id
            for x in db.query(m.GroupMember).filter_by(group_id=report_group.id)
        ]
        if not entity_ids:
            fail("group_scope", "The reporting group has no members")
    if entity_ids:
        _lookup(db, m.Entity, entity_ids)
        selected = entity_ids
    else:
        selected = [e.id for e in db.query(m.Entity).order_by(m.Entity.id)]
    members = set(selected)
    if property_id:
        get(db, m.Property, property_id)
    segment = bool(property_id and len(selected) > 1)
    if account_id is not None:
        account = get(db, m.AccountScope, account_id)
        if account.entity_id not in members:
            fail("report_scope", "The selected account is outside the reporting scope")
        # A single-account drill-down needs the other side only when this
        # account can itself participate in automatic reciprocal elimination.
        segment = segment and account.role in (
            "due_from",
            "due_to",
            "custody_asset",
            "custody_liability",
        )
    # A property can hold just one side of a reciprocal advance. Decide
    # which pairs belong to it before narrowing to a single account.
    if _comparison is not None:
        rows = _comparison(end, selected)
    else:
        rows = ledger(
            db,
            end,
            selected,
            property_id,
            account_id=None if segment else account_id,
            basis=basis,
        )
    elimination_rows = []
    if len(selected) > 1:
        custody = _lookup(
            db,
            m.Fund,
            (
                row["fund_id"]
                for row in rows
                if row["role"] in ("custody_asset", "custody_liability")
                and row.get("fund_id")
            ),
            m.Fund.beneficiary_id,
            m.Fund.holder_entity_id,
        )
        parties = _lookup(
            db,
            m.Party,
            (fund.beneficiary_id for fund in custody.values()),
            m.Party.entity_id,
        )
        candidates = defaultdict(list)
        for row in rows:
            eliminate = (
                row["role"] in ("due_from", "due_to")
                and row.get("counterparty_id") in members
            )
            if row["role"] in ("custody_asset", "custody_liability") and row.get(
                "fund_id"
            ):
                fund = custody[row["fund_id"]]
                party = parties[fund.beneficiary_id]
                eliminate = (
                    fund.holder_entity_id in members and party.entity_id in members
                )
            if not eliminate:
                continue
            if segment:
                if row["role"] in ("due_from", "due_to"):
                    pair = (row["entity_id"], row["counterparty_id"])
                    if row["role"] == "due_to":
                        pair = pair[::-1]
                    key = ("intercompany", *pair, row.get("item"))
                else:
                    key = ("custody", row["fund_id"])
                candidates[(row["event_id"], row["date"], *key)].append(row)
            else:
                candidates[None].append(row)
        for pair_rows in candidates.values():
            if segment and (
                len({r["role"] for r in pair_rows}) != 2
                or sum(r["debit_cents"] - r["credit_cents"] for r in pair_rows)
            ):
                continue
            for row in pair_rows:
                eliminated = {
                    **row,
                    "debit_cents": row["credit_cents"],
                    "credit_cents": row["debit_cents"],
                    "virtual": True,
                    "reason": "Reciprocal balance elimination within selected entities",
                }
                elimination_rows.append(eliminated)
        rows += elimination_rows
    if segment and account_id is not None:
        rows = [r for r in rows if r["account_id"] == account_id]
        elimination_rows = [
            r for r in elimination_rows if r["account_id"] == account_id
        ]
    group_adjustments = []
    group_cash_events = set()
    if report_group:
        adjustments = (
            db.query(m.GroupAdjustment)
            .order_by(m.GroupAdjustment.id)
            .filter(
                m.GroupAdjustment.group_id == report_group.id,
                m.GroupAdjustment.date <= end,
                m.GroupAdjustment.basis.in_(("both", basis)),
            )
            .all()
        )
        accounts = _group_accounts(
            db,
            {
                ln["account_id"]
                for adjustment in adjustments
                for ln in adjustment.lines
                if account_id is None or ln["account_id"] == account_id
            },
        )
        for adjustment in adjustments:
            group_adjustments.append(values(adjustment))
            group_cash_events.update(adjustment.cash_flow_event_ids)
            for ln in adjustment.lines:
                if account_id is not None and ln["account_id"] != account_id:
                    continue
                acct = accounts[ln["account_id"]]
                rows.append(
                    {
                        **ln,
                        "event_id": -adjustment.id,
                        "entity_id": acct.entity_id,
                        "date": adjustment.date.isoformat(),
                        "name": acct.name,
                        "type": acct.account_type.value,
                        "role": acct.role,
                        "opening": False,
                        "virtual": True,
                        "reason": adjustment.reason,
                    }
                )
    return (
        rows,
        selected,
        report_group,
        elimination_rows,
        group_adjustments,
        group_cash_events,
    )


def before_period(row, start_iso):
    return row["date"] < start_iso or (row["opening"] and row["date"] == start_iso)


def _settlement_accounts(db, event_ids, through, *, include_cards=False):
    """Trace each event to its posted settlement accounts across the full event.

    A suspense correction may only post to noncash accounts. Follow the
    correction and dated line links back to the physical entries. Never infer
    a specific bank from a shared amount, a memo or an unverified source ID.
    """
    roles = ("bank", "cash_equivalent")
    if include_cards:
        roles += ("credit_card",)
    parents = {}
    pending = set(event_ids)
    while pending:
        links = _lookup(db, m.Event, pending, m.Event.corrects_id)
        parents.update((key, row.corrects_id) for key, row in links.items())
        pending = {
            r.corrects_id for r in links.values() if r.corrects_id
        } - parents.keys()
    cash = defaultdict(dict)
    keys = sorted(parents)
    for batch in _id_batches(db, keys):
        for model in (m.JournalScope, m.CashClassification, m.LineAllocation):
            relation = (
                model.transaction_id == TransactionLine.transaction_id
                if model is m.JournalScope
                else model.line_id == TransactionLine.id
            )
            query = (
                db.query(
                    model.event_id, TransactionLine.account_id, m.AccountScope.role
                )
                .select_from(model)
                .join(TransactionLine, relation)
                .join(
                    m.AccountScope,
                    m.AccountScope.account_id == TransactionLine.account_id,
                )
                .join(Transaction, Transaction.id == TransactionLine.transaction_id)
                .filter(
                    model.event_id.in_(batch),
                    m.AccountScope.role.in_(roles),
                    Transaction.date <= through,
                )
            )
            if model is not m.JournalScope:
                query = query.filter(model.date <= through)
            for key, account_id, role in query.distinct():
                cash[key][account_id] = role
    linked = {}
    for key in event_ids:
        source = key
        seen = set()
        while source and source not in seen:
            if source in cash:
                linked.setdefault(key, {}).update(cash[source])
            seen.add(source)
            source = parents[source]
    return linked


def _mixed_source_events(db, event_ids, through):
    """Check asset and debt roles outside this scope without returning their lines."""
    debt, assets = set(), set()
    keys = sorted(event_ids)
    for batch in _id_batches(db, keys):
        roles = (
            db.query(m.JournalScope.event_id, m.AccountScope.role)
            .select_from(m.JournalScope)
            .join(Transaction, Transaction.id == m.JournalScope.transaction_id)
            .join(TransactionLine, TransactionLine.transaction_id == Transaction.id)
            .join(
                m.AccountScope, m.AccountScope.account_id == TransactionLine.account_id
            )
            .filter(
                m.JournalScope.event_id.in_(batch),
                m.AccountScope.role.in_(("debt", "fixed_asset", "project")),
                Transaction.date <= through,
            )
        )
        for key, role in roles.distinct():
            (debt if role == "debt" else assets).add(key)
    return debt & assets


def comparative_statements(
    db, start, end, compare_start, compare_end, entity_ids, property_id, basis, group_id
):
    """Share posted inputs only within a single comparison, newest cutoff first.

    Validate each perimeter before reading it. Each period applies its own
    effective allocations, classifications, eliminations and adjustments.
    """
    from app.portfolio.ledger_snapshot import LedgerSnapshot

    packet = members = None

    def project(through, selected):
        nonlocal packet, members
        if packet is None:
            members = set(selected)
            packet = LedgerSnapshot(
                db,
                through,
                entity_ids=selected,
                candidate_property_id=property_id,
                adjustments=basis == "modified_cash_bank_posting",
            )
        elif set(selected) != members:
            fail("group_scope", "The two reporting periods must have the same members")
        return packet._statement_view(through, property_id, basis)

    def period(first, last):
        return statements(
            db,
            first,
            last,
            entity_ids,
            property_id,
            basis,
            group_id,
            _comparison=project,
        )

    if end >= compare_end:
        return period(start, end), period(compare_start, compare_end)
    comparison = period(compare_start, compare_end)
    return period(start, end), comparison


def statements(
    db,
    start,
    end,
    entity_ids=None,
    property_id=None,
    basis="accrual",
    group_id=None,
    *,
    _comparison=None,
):
    (
        rows,
        selected,
        report_group,
        elimination_rows,
        group_adjustments,
        group_cash_events,
    ) = statement_rows(
        db,
        start,
        end,
        entity_ids,
        property_id,
        basis,
        group_id,
        _comparison=_comparison,
    )
    members = set(selected)
    issues = []
    balances = defaultdict(int)
    begin = defaultdict(int)
    period = defaultdict(int)
    meta = {}
    flow = defaultdict(int)
    noncash = []
    mixed_financing = []
    source_events = set()
    asset_events, debt_events, visible_cash = set(), set(), set()
    partial_scope = bool(property_id or entity_ids or report_group)
    start_iso = start.isoformat()
    # A segment transfer is internal only when its reciprocal bank leg is
    # also in that segment as of this cutoff. Fetch no evidence or rationale.
    transfer_fields = []
    if len(selected) > 1:
        transfer_fields = [
            m.Event.kind,
            m.Event.source["counterparty_entity_id"].label("counterparty"),
        ]
        if property_id:
            transfer_fields.extend(
                [
                    m.Event.source["observation_id"].label("observation"),
                    m.Event.source["paired_observation_id"].label("paired"),
                ]
            )
    # A single entity still checks the existence of every referenced event.
    classifications = _lookup(
        db,
        m.Event,
        (
            r.get("classification_event_id", r["event_id"])
            for r in rows
            if r["role"] in ("bank", "cash_equivalent")
            and (property_id or not before_period(r, start_iso))
            and r["event_id"] > 0
        ),
        *transfer_fields,
    )
    transfers = (
        {
            ev.observation: ev.paired
            for ev in classifications.values()
            if ev.kind == "transfer" and ev.observation and ev.paired
        }
        if property_id and transfer_fields
        else {}
    )
    for row in rows:
        for ident in (
            row["event_id"],
            row.get("allocation_event_id"),
            row.get("classification_event_id"),
        ):
            if ident and ident > 0:
                source_events.add(ident)
        if row["virtual"] and row["role"] in ("bank", "cash_equivalent"):
            issues.append(
                "Cash includes a virtual basis adjustment. Compare physical bank activity separately."
            )
        key = row["account_id"]
        value = row["debit_cents"] - row["credit_cents"]
        meta[key] = row
        balances[key] += value
        if before_period(row, start_iso):
            begin[key] += value
        else:
            period[key] += value
            if row["opening"]:
                issues.append(
                    "Opening positions begin inside the reporting period; earlier history is incomplete"
                )
            elif not row["virtual"]:
                if row["role"] in ("fixed_asset", "project"):
                    asset_events.add(row["event_id"])
                elif row["role"] == "debt":
                    debt_events.add(row["event_id"])
                elif partial_scope and row["role"] in ("bank", "cash_equivalent"):
                    visible_cash.add(row["event_id"])
            if row["role"] in ("bank", "cash_equivalent"):
                group = row.get("cash_flow")
                event = classifications.get(
                    row.get("classification_event_id", row["event_id"])
                )
                if (
                    len(selected) > 1
                    and event is not None
                    and event.kind == "transfer"
                    and event.counterparty in members
                ):
                    if not property_id or (
                        event.observation
                        and transfers.get(event.paired) == event.observation
                    ):
                        group = "internal"
                    else:
                        issues.append(
                            "A transfer counterpart falls outside this property or the reporting cutoff. Its posted cash classification is retained. Review timing before comparing segments."
                        )
                if row["event_id"] in group_cash_events:
                    group = "internal"
                if group == "internal":
                    # Within a single entity internal bank movements cancel;
                    # timing differences remain explicit and reconcile to cash.
                    flow["internal_transit"] += value
                elif group in ("operating", "investing", "financing"):
                    flow[group] += value
                else:
                    flow["unclassified"] += value
                    if value:
                        issues.append(
                            f"Cash flow classification missing on event {row['event_id']}"
                        )

    def totals(source, types):
        return sum(v for key, v in source.items() if meta[key]["type"] in types)

    ni = -totals(period, PL)
    cumulative = -totals(balances, PL)
    beginning_ni = -totals(begin, PL)
    assets = totals(balances, {"asset"})
    liabilities = -totals(balances, {"liability"})
    equity = -totals(balances, {"equity"}) + cumulative
    beginning_equity = -totals(begin, {"equity"}) + beginning_ni
    contributions = -sum(
        v for k, v in period.items() if meta[k]["role"] == "contribution"
    )
    distributions = sum(
        v for k, v in period.items() if meta[k]["role"] == "distribution"
    )
    other = -sum(
        v
        for k, v in period.items()
        if meta[k]["type"] == "equity"
        and meta[k]["role"] not in ("contribution", "distribution")
    )
    cash_start = sum(
        v for k, v in begin.items() if meta[k]["role"] in ("bank", "cash_equivalent")
    )
    cash_end = sum(
        v for k, v in balances.items() if meta[k]["role"] in ("bank", "cash_equivalent")
    )
    if assets - liabilities - equity:
        issues.append(
            "Property/entity attribution does not produce a balanced statement"
        )
    banks = (
        db.query(m.AccountScope)
        .filter(m.AccountScope.entity_id.in_(selected), m.AccountScope.role == "bank")
        .all()
        if selected
        else []
    )
    for bank in banks:
        if not bank.coverage_start:
            issues.append(
                f"Bank account {bank.account_id} has no supported opening coverage date"
            )
        elif bank.coverage_start > start:
            issues.append(
                f"Bank account {bank.account_id} history begins {bank.coverage_start}"
            )
    review_count = (
        db.query(m.ReviewItem.id)
        .filter(m.ReviewItem.entity_id.in_(selected), m.ReviewItem.status == "open")
        .count()
        if selected
        else 0
    )
    if review_count:
        issues.append(
            f"{review_count} open review items; assess materiality before issuing statements"
        )
    # Explicitly disclose noncash events instead of treating movements in debt
    # or fixed assets as proof of investing or financing cash flows.
    candidates = asset_events | debt_events
    cash_linked = _settlement_accounts(db, candidates, end)
    mixed = asset_events & debt_events & cash_linked.keys()
    if partial_scope:
        # The debt may be general company activity even when both the purchase
        # and down payment are assigned to a property, or vice versa.
        outside = _mixed_source_events(
            db, (visible_cash | cash_linked.keys()) - mixed, end
        )
        partial = outside | (mixed - visible_cash)
        mixed.update(outside)
        if partial:
            issues.append(
                "Some mixed financing entries have linked cash, asset or debt lines outside this scope. "
                "Review the complete events before interpreting the selected lines."
            )
    # Collect complete in-scope lines only for disclosures, keeping their
    # journal order even when the first line is not itself debt or an asset.
    noncash_ids = candidates - cash_linked.keys()
    disclosed = noncash_ids | mixed
    events = defaultdict(list)
    if disclosed:
        for row in rows:
            if (
                row["event_id"] in disclosed
                and start_iso <= row["date"]
                and not row["opening"]
                and not row["virtual"]
            ):
                events[row["event_id"]].append(row)
    for ident, lines in events.items():
        target = noncash if ident in noncash_ids else mixed_financing
        # Only the lines returned to callers need a private copy of the
        # comparison's internal view, including overlapping report periods.
        if _comparison is not None:
            lines = [dict(line) for line in lines]
        target.append({"event_id": ident, "lines": lines})
    if mixed_financing:
        issues.append(
            f"Review {len(mixed_financing)} cash-linked asset and debt "
            f"{'event' if len(mixed_financing) == 1 else 'events'} for mixed financing. "
            "No noncash split is inferred."
        )

    def account_rows(source, types):
        return [
            {
                "account_id": k,
                "entity_id": meta[k]["entity_id"],
                "name": meta[k]["name"],
                "type": meta[k]["type"],
                "amount_cents": (
                    v if meta[k]["type"] in ("asset", "expense", "cogs") else -v
                ),
            }
            for k, v in sorted(source.items())
            if v and meta[k]["type"] in types
        ]

    # A source-linked bridge keeps bank-management results distinct from both formal bases.
    basis_bridge = []
    adjustment_query = db.query(m.BasisAdjustment).filter(
        m.BasisAdjustment.entity_id.in_(selected),
        m.BasisAdjustment.date >= start,
        m.BasisAdjustment.date <= end,
    )
    adjustments = adjustment_query.all()
    adjusted = _lookup(
        db,
        Account,
        (
            ln["account_id"]
            for a in adjustments
            for ln in a.lines
            if not property_id or ln.get("property_id") == property_id
        ),
        Account.account_type,
    )
    for adjustment in adjustments:
        difference = 0
        for ln in adjustment.lines:
            if property_id and ln.get("property_id") != property_id:
                continue
            if adjusted[ln["account_id"]].account_type.value in PL:
                difference -= ln["debit_cents"] - ln["credit_cents"]
        if difference:
            source_events.add(adjustment.event_id)
            basis_bridge.append(
                {
                    "event_id": adjustment.event_id,
                    "reason": adjustment.reason,
                    "net_income_difference_cents": difference,
                }
            )
    if report_group:
        specific = (
            db.query(m.GroupAdjustment)
            .filter(
                m.GroupAdjustment.group_id == report_group.id,
                m.GroupAdjustment.date >= start,
                m.GroupAdjustment.date <= end,
                m.GroupAdjustment.basis != "both",
            )
            .all()
        )
        types = _lookup(
            db,
            Account,
            (ln["account_id"] for a in specific for ln in a.lines),
            Account.account_type,
        )
        for adjustment in specific:
            change = -sum(
                ln["debit_cents"] - ln["credit_cents"]
                for ln in adjustment.lines
                if types[ln["account_id"]].account_type.value in PL
            )
            basis_bridge.append(
                {
                    "group_adjustment_id": adjustment.id,
                    "reason": adjustment.reason,
                    "net_income_difference_cents": (
                        change
                        if adjustment.basis == "modified_cash_bank_posting"
                        else -change
                    ),
                }
            )
    difference = sum(x["net_income_difference_cents"] for x in basis_bridge)
    management_query = db.query(m.ManagementAllocation).filter(
        m.ManagementAllocation.entity_id.in_(selected),
        m.ManagementAllocation.date >= start,
        m.ManagementAllocation.date <= end,
    )
    if property_id:
        management_query = management_query.filter_by(property_id=property_id)
    management_net = 0
    for ident, amount in management_query.with_entities(
        m.ManagementAllocation.event_id, m.ManagementAllocation.amount_cents
    ).yield_per(512):
        # A correction can supply a settlement allocation for the original
        # bank date even when its journal falls outside this reporting period.
        source_events.add(ident)
        management_net += amount
    checks = {
        "balance_sheet_difference_cents": assets - liabilities - equity,
        "equity_rollforward_difference_cents": equity
        - (beginning_equity + ni + contributions - distributions + other),
        "cash_flow_difference_cents": cash_end - cash_start - sum(flow.values()),
        "trial_balance_difference_cents": sum(balances.values()),
    }
    return {
        "basis": basis,
        "basis_label": (
            "Accrual"
            if basis == "accrual"
            else "Modified cash basis—bank-posting settlement convention"
        ),
        "scope_label": (
            ("Consolidated reporting group: " + report_group.name)
            if report_group
            else (
                "Property segment financial statements"
                if property_id
                else (
                    "Combined entity statements with reciprocal balance eliminations; not GAAP consolidation"
                    if len(selected) > 1
                    else "Entity statements"
                )
            )
        ),
        "start": start.isoformat(),
        "end": end.isoformat(),
        "entity_ids": selected,
        "property_id": property_id,
        "income_statement": {"lines": account_rows(period, PL), "net_income_cents": ni},
        "balance_sheet": {
            "lines": account_rows(balances, {"asset", "liability", "equity"}),
            "assets_cents": assets,
            "liabilities_cents": liabilities,
            "accumulated_income_cents": cumulative,
            "equity_cents": equity,
        },
        "changes_in_equity": {
            "beginning_cents": beginning_equity,
            "net_income_cents": ni,
            "contributions_cents": contributions,
            "distributions_cents": distributions,
            "other_identified_changes_cents": other,
            "ending_cents": equity,
        },
        "cash_flows": {
            "beginning_cents": cash_start,
            "sections_cents": dict(flow),
            "net_change_cents": sum(flow.values()),
            "ending_cents": cash_end,
            "noncash_events": noncash,
            "mixed_financing_events": mixed_financing,
        },
        "checks": checks,
        "basis_reconciliation": {
            "accrual_net_income_cents": ni if basis == "accrual" else ni - difference,
            "modified_cash_net_income_cents": (
                ni + difference if basis == "accrual" else ni
            ),
            "bank_management_net_cents": management_net,
            "adjustments": basis_bridge,
            "note": "Bank management excludes retained noncash charges. Group-specific basis adjustments are listed separately.",
        },
        "readiness": "provisional",
        "limitations": sorted(
            set(
                issues
                + [
                    "Accounting policies, opening completeness and applicable disclosures require review before a GAAP-complete claim."
                ]
            )
        ),
        "eliminations": elimination_rows,
        "source_event_ids": sorted(source_events),
        "group_id": group_id,
        "group_adjustments": group_adjustments,
        "policies": [
            values(p)
            for p in db.query(m.ReportingPolicy).filter(
                m.ReportingPolicy.entity_id.in_(selected),
                m.ReportingPolicy.start <= end,
            )
            if p.end is None or p.end >= start
        ],
    }


def _bank_allocations(db, allocations, bank_id, end):
    """Partition signed management allocations before narrowing to a bank.

    Management allocations carry their own property and settlement date.
    A bank filter cannot assign a whole shared event to each of its banks.
    """
    sources = _settlement_accounts(
        db, {a.event_id for a in allocations}, end, include_cards=True
    )
    selected = []
    ambiguous = []
    by_source = {
        role: dict(allocation_count=0, net_cents=0)
        for role in ("bank", "credit_card", "cash_equivalent", "ambiguous", "unlinked")
    }
    for allocation in allocations:
        accounts = sources.get(allocation.event_id)
        if not accounts:
            role = "unlinked"
        elif len(accounts) > 1:
            role = "ambiguous"
            if bank_id in accounts:
                ambiguous.append(allocation.event_id)
        else:
            role = next(iter(accounts.values()))
            if bank_id in accounts:
                selected.append(allocation)
        by_source[role]["allocation_count"] += 1
        by_source[role]["net_cents"] += allocation.amount_cents

    events = sorted(set(ambiguous))
    return selected, dict(
        bank_id=bank_id,
        selected_allocation_count=len(selected),
        selected_net_cents=sum(a.amount_cents for a in selected),
        ambiguous_allocation_count=len(ambiguous),
        ambiguous_event_count=len(events),
        ambiguous_event_ids=events[:100],
        more_ambiguous_events=len(events) > 100,
        before_bank_filter=dict(
            allocation_count=len(allocations),
            net_cents=sum(bucket["net_cents"] for bucket in by_source.values()),
            by_source=by_source,
            scope=(
                "Signed management allocations for the selected dates, entity and property before "
                "filtering by bank. Each allocation appears once. Bank includes all single-bank sources. "
                "Ambiguous means multiple settlement accounts. Unlinked means no supported account link."
            ),
        ),
    )


def overview(
    db, start, end, entity_id=None, property_id=None, bank_id=None, *, projection="full"
):
    from urllib.parse import urlencode

    from app.portfolio.ledger_snapshot import iter_ledger

    if projection not in ("full", "compact"):
        fail("invalid_projection", "Choose a full or compact overview")
    read_snapshot(db)
    if start > end:
        fail("date_range", "Report end precedes start")
    if entity_id is not None:
        get(db, m.Entity, entity_id)
    if property_id is not None:
        get(db, m.Property, property_id)
    if bank_id is not None:
        bank = get(db, m.AccountScope, bank_id)
        if bank.role != "bank" or (
            entity_id is not None and entity_id != bank.entity_id
        ):
            fail("report_scope", "Choose a bank account in the selected scope")
    compact = projection == "compact"
    ids = [entity_id] if entity_id is not None else None
    rows = iter_ledger(
        db,
        end,
        entity_ids=ids,
        property_id=property_id,
        account_id=bank_id,
        overview=projection,
    )
    event_ids = set() if property_id or bank_id else None
    balances = defaultdict(int)
    meta = {}
    funds = defaultdict(int)
    intercompany = defaultdict(int)
    for row in rows:
        if event_ids is not None:
            event_ids.add(row["event_id"])
        value = row["debit_cents"] - row["credit_cents"]
        if row["role"] == "bank":
            balances[row["account_id"]] += value
            if not compact:
                meta[row["account_id"]] = row
                if row["fund_id"]:
                    funds[row["fund_id"]] += value
        elif not compact and row["role"] in ("due_from", "due_to"):
            intercompany[
                (row["entity_id"], row["counterparty_id"], row["item"], row["role"])
            ] += value
    q = db.query(m.ManagementAllocation).filter(
        m.ManagementAllocation.date >= start, m.ManagementAllocation.date <= end
    )
    if entity_id:
        q = q.filter_by(entity_id=entity_id)
    if property_id:
        q = q.filter_by(property_id=property_id)
    allocations = q.with_entities(
        m.ManagementAllocation.account_id,
        m.ManagementAllocation.amount_cents,
        m.ManagementAllocation.event_id,
    ).yield_per(512)
    note = "Bank cash counts physical banks once. Beneficiary holdings and Due From are not additional bank cash."
    bank_scope = None
    if not bank_id:
        note += " Management income and expenses include all recorded allocations in scope, including card activity and entries without a supported settlement account. Verify bank movements separately."
    else:
        allocations, bank_scope = _bank_allocations(db, list(allocations), bank_id, end)
        note += " Management totals include allocations linked uniquely to this bank."
        ambiguous = bank_scope["ambiguous_allocation_count"]
        if ambiguous:
            note += (
                f" Excluded {ambiguous} {'allocation' if ambiguous == 1 else 'allocations'} "
                "linked to multiple settlement accounts. Review the source events before attributing amounts to a bank."
            )
        unlinked = bank_scope["before_bank_filter"]["by_source"]["unlinked"][
            "allocation_count"
        ]
        if unlinked:
            note += (
                f" Across this selection before filtering by bank, {unlinked} "
                f"{'allocation lacks' if unlinked == 1 else 'allocations lack'} a supported settlement account link. "
                "Single-bank totals exclude these amounts."
            )
    management = defaultdict(int)
    for ident, amount, _ in allocations:
        management[ident] += amount
    accounts = _lookup(db, Account, management, Account.account_type)
    reviewq = db.query(m.ReviewItem).filter_by(status="open")
    if entity_id:
        reviewq = reviewq.filter_by(entity_id=entity_id)
    if event_ids is not None:
        reviewq = reviewq.filter(m.ReviewItem.event_id.in_(_bound_ids(db, event_ids)))
    result = {
        "start": start.isoformat(),
        "end": end.isoformat(),
        "basis": "Bank-posting management",
        "bank_scope": bank_scope,
        "bank_cash_cents": sum(balances.values()),
        "income_cents": sum(
            amount
            for ident, amount in management.items()
            if accounts[ident].account_type.value == "income"
        ),
        "expense_cents": -sum(
            amount
            for ident, amount in management.items()
            if accounts[ident].account_type.value in ("expense", "cogs")
        ),
    }
    review_count = reviewq.with_entities(func.count(m.ReviewItem.id)).scalar()
    if compact:
        scope = {"entity_id": entity_id, "property_id": property_id, "bank_id": bank_id}
        filters = {k: v for k, v in scope.items() if v is not None}
        query = urlencode({"start": start, "end": end, **filters})
        return {
            **result,
            "review_count": review_count,
            "note": note,
            "projection": projection,
            "scope": filters,
            "omitted_fields": ["banks", "funds", "intercompany", "review_items"],
            "full_result_ref": "/api/portfolio/overview?" + query,
        }
    fund_details = _lookup(db, m.Fund, funds, m.Fund.code, m.Fund.restriction)
    reviews = [values(r) for r in reviewq.order_by(m.ReviewItem.id).limit(100)]
    return {
        **result,
        "banks": [
            {
                "account_id": k,
                "name": meta[k]["name"],
                "entity_id": meta[k]["entity_id"],
                "balance_cents": v,
            }
            for k, v in balances.items()
        ],
        "funds": [
            {
                "fund_id": k,
                "code": fund_details[k].code,
                "held_cents": v,
                "restriction": fund_details[k].restriction,
            }
            for k, v in funds.items()
        ],
        "intercompany": [
            {
                "entity_id": k[0],
                "counterparty_id": k[1],
                "item": k[2],
                "role": k[3],
                "balance_cents": v if k[3] == "due_from" else -v,
            }
            for k, v in intercompany.items()
            if v
        ],
        "review_items": reviews,
        "review_count": review_count,
        "note": note,
    }


def event_detail(db, ident):
    event = get(db, m.Event, ident)
    lines = [
        {
            "line_id": ln.id,
            "entity_id": journal.entity_id,
            "account_id": ln.account_id,
            "account_name": acct.name,
            "debit_cents": cents(ln.debit),
            "credit_cents": cents(ln.credit),
            **values(dim),
        }
        for ln, journal, dim, acct in db.query(
            TransactionLine, m.JournalScope, m.LineScope, Account
        )
        .join(
            m.JournalScope,
            m.JournalScope.transaction_id == TransactionLine.transaction_id,
        )
        .join(m.LineScope, m.LineScope.line_id == TransactionLine.id)
        .join(Account, Account.id == TransactionLine.account_id)
        .filter(m.JournalScope.event_id == ident)
        .order_by(m.JournalScope.transaction_id, TransactionLine.id)
    ]
    document_rows = (
        db.query(m.DocumentLink, m.Document)
        .join(m.Document, m.Document.id == m.DocumentLink.document_id)
        .filter(m.DocumentLink.event_id == ident)
        .order_by(m.DocumentLink.id)
        .all()
    )
    locations = defaultdict(list)
    # A scoped join avoids per-document reads and large IN parameter lists.
    for location in (
        db.query(m.DocumentLocation)
        .filter(
            m.DocumentLocation.document_id.in_(
                db.query(m.DocumentLink.document_id).filter_by(event_id=ident)
            )
        )
        .order_by(m.DocumentLocation.id)
    ):
        locations[location.document_id].append(values(location))
    links = [
        {"document": values(doc), "page": link.page, "locations": locations[doc.id]}
        for link, doc in document_rows
    ]
    return {
        "event": values(event),
        "lines": lines,
        "documents": links,
        "management_allocations": [
            values(x)
            for x in db.query(m.ManagementAllocation).filter_by(event_id=ident)
        ],
        "cash_classifications": [
            values(x) for x in db.query(m.CashClassification).filter_by(event_id=ident)
        ],
        "line_allocations": [
            values(x) for x in db.query(m.LineAllocation).filter_by(event_id=ident)
        ],
        "item_applications": [
            values(x) for x in db.query(m.ItemApplication).filter_by(event_id=ident)
        ],
        "reviews_created": [
            values(x) for x in db.query(m.ReviewItem).filter_by(event_id=ident)
        ],
        "reviews_resolved": [
            values(x) for x in db.query(m.ReviewItem).filter_by(resolved_event_id=ident)
        ],
        "basis_adjustments": [
            values(x) for x in db.query(m.BasisAdjustment).filter_by(event_id=ident)
        ],
    }


def ownership_as_of(db, day, entity_id=None, property_id=None, unit_id=None):
    targets = [
        ("entity_id", entity_id),
        ("property_id", property_id),
        ("unit_id", unit_id),
    ]
    targets = [x for x in targets if x[1] is not None]
    if len(targets) != 1:
        fail("ownership_target", "Choose one entity, property or unit")
    active = (
        db.query(m.Ownership)
        .filter(
            m.Ownership.start <= day,
            (m.Ownership.end.is_(None)) | (m.Ownership.end > day),
            m.Ownership.interest == "economic",
        )
        .all()
    )
    paths = []
    issues = []

    def walk(key, ident, portion, path, visited):
        if (key, ident) in visited:
            issues.append("Circular ownership path; beneficial ownership is incomplete")
            return
        owners = [r for r in active if getattr(r, key) == ident]
        if sum(r.share_ppm or 0 for r in owners) != 1000000:
            issues.append(
                f"{key} {ident}: economic ownership is incomplete or includes unknown shares"
            )
        for row in owners:
            party = get(db, m.Party, row.owner_id)
            fraction = (
                None
                if portion is None or row.share_ppm is None
                else portion * row.share_ppm / 1000000
            )
            branch = path + [
                {
                    "ownership_id": row.id,
                    "party_id": party.id,
                    "name": party.name,
                    "share_ppm": row.share_ppm,
                }
            ]
            if party.entity_id and any(r.entity_id == party.entity_id for r in active):
                walk(
                    "entity_id",
                    party.entity_id,
                    fraction,
                    branch,
                    visited | {(key, ident)},
                )
            else:
                paths.append(
                    {
                        "owner_id": party.id,
                        "name": party.name,
                        "effective_share": fraction,
                        "path": branch,
                    }
                )

    walk(*targets[0], 1, [], set())
    return {
        "as_of": day.isoformat(),
        "paths": paths,
        "limitations": sorted(set(issues)),
        "note": "Ownership is descriptive. It does not allocate cash, expenses, debt or capital automatically.",
    }
