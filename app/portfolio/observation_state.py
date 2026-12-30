"""Read-only correction lineage and dimensional residuals for one observation."""

from collections import defaultdict
from datetime import date
from functools import lru_cache
from sqlalchemy import (
    JSON,
    Text,
    bindparam,
    case,
    cast,
    func,
    literal_column,
    or_,
    select,
    true,
    union_all,
)
from app.portfolio import models as m
from app.portfolio.allocations import DIMENSIONS
from app.portfolio.prefunding import ancestry, revisions
from app.portfolio.schemas import MAX_ID
from app.portfolio.service import get, values, digest
from app.portfolio.reports import read_snapshot
from app.portfolio.ledger_snapshot import LedgerSnapshot

SOURCE_MOVEMENT_KINDS = {
    "bank": "bank_cash",
    "credit_card": "card_liability",
    "bridge": "clearing_transit",
}


def observation_state(db, observation_id, through=None):
    return observation_states(db, [observation_id], through)[0]


def observation_states(db, observation_ids, through=None):
    """Exact per-observation packets sharing one ephemeral database read snapshot."""
    return [state for state, _ in observation_packets(db, observation_ids, through)]


def event_observation_array():
    # Match both the expression and predicate of SQLite's ix_re_event_arrays.
    # Expand the stored ID array alone, without parsing every source document.
    path = literal_column("'$.observation_ids'")
    return (
        func.json_extract(m.Event.source, path, type_=JSON),
        func.json_type(m.Event.source, path) == literal_column("'array'"),
    )


def observation_roots(ids, *, postgres=False, strict=False):
    """Explicit observation links only. Preserve legacy and strict readers."""
    obs, event = m.BankObservation, m.Event
    original = select(obs.id.label("oid"), obs.event_id.label("eid")).where(
        obs.id.in_(ids), obs.event_id.is_not(None)
    )
    if postgres:
        # Compare the serialized JSON token with an existing ID. This rejects
        # quoted digits, booleans, objects and oversized numbers without ever
        # casting untrusted JSON to an integer. Only expand real arrays.
        token = cast(obs.id, Text)
        scalar = event.source["observation_id"]
        array = event.source["observation_ids"]
        items = func.json_array_elements(
            case((func.json_typeof(array) == "array", array))
        ).table_valued("value")
        single = (
            select(obs.id, event.id)
            .select_from(event)
            .join(obs, cast(scalar, Text) == token)
            .where(obs.id.in_(ids))
        )
        batch = (
            select(obs.id, event.id)
            .select_from(event)
            .join(items, true())
            .join(obs, cast(items.c.value, Text) == token)
            .where(obs.id.in_(ids))
        )
    else:
        key = literal_column("'$.observation_id'")
        scalar = func.json_extract(event.source, key)
        array, is_array = event_observation_array()
        items = func.json_each(array).table_valued("value", "type")
        single = select(scalar, event.id).where(scalar.in_(ids))
        batch = (
            select(items.c.value, event.id)
            .select_from(event)
            .join(items, true())
            .where(is_array, items.c.value.in_(ids))
        )
        if strict:
            single = single.where(func.json_type(event.source, key) == "integer")
            batch = batch.where(items.c.type == "integer")
    return union_all(original, single, batch).subquery()


@lru_cache(maxsize=2)
def _root_statement(postgres):
    """Share the query shape, binding the selected IDs on each execution."""
    roots = observation_roots(
        bindparam("observation_ids", expanding=True), postgres=postgres
    )
    return select(roots.c.oid, m.Event).join_from(
        roots, m.Event, m.Event.id == roots.c.eid
    )


def observation_packets(db, observation_ids, through=None):
    """Yield each state and the exact ledger rows used for its digest.

    Family pages and workbooks already need those rows. Reuse them within
    this snapshot instead of rebuilding a second ledger for every transaction.
    Neither projection is embedded in the state returned to the client.
    """
    from app.portfolio.service import fail

    if (
        not 1 <= len(observation_ids) <= 200
        or any(type(i) is not int or not 1 <= i <= MAX_ID for i in observation_ids)
        or len(set(observation_ids)) != len(observation_ids)
    ):
        fail("observation_ids", "Choose 1 to 200 unique positive observation IDs")
    read_snapshot(db)
    through = through or date.max
    observations = {}
    entities = {}
    for obs, entity_id in (
        db.query(m.BankObservation, m.AccountScope.entity_id)
        .outerjoin(
            m.AccountScope, m.AccountScope.account_id == m.BankObservation.account_id
        )
        .filter(m.BankObservation.id.in_(observation_ids))
    ):
        observations[obs.id] = obs
        entities[obs.id] = entity_id
    for ident in observation_ids:
        if ident not in observations:
            get(db, m.BankObservation, ident)
    # Read each explicit JSON reference once for the entire batch. Distinct
    # roots can name the same event through more than one kind of pointer.
    per_observation = defaultdict(set)
    events = {}
    for ident, event in db.execute(
        _root_statement(db.get_bind().dialect.name == "postgresql"),
        {"observation_ids": observation_ids},
    ):
        per_observation[ident].add(event.id)
        events[event.id] = event
    revised = {}
    frontier = set(events)
    while frontier:
        attributions = [
            events[i].source.get("observation_id")
            for i in frontier
            if events[i].kind == "source_cash_attribution"
        ]
        if attributions:
            revised.update(revisions(db, attributions))
        source_ids = {
            ident
            for event_id in frontier
            for ident in ancestry(events[event_id], revised)
            if type(ident) is int and ident > 0
        } - events.keys()
        descendants = m.Event.corrects_id.in_(frontier)
        if source_ids:
            descendants = or_(descendants, m.Event.id.in_(source_ids))
        children = db.query(m.Event).filter(descendants).all()
        frontier = {event.id for event in children} - events.keys()
        events.update({event.id: event for event in children})
    edges = defaultdict(set)
    for event in events.values():
        if event.corrects_id in events:
            edges[event.corrects_id].add(event.id)
        edges[event.id].update(
            ident
            for ident in ancestry(event, revised)
            if type(ident) is int and ident in events
        )
    for identifiers in per_observation.values():
        frontier = set(identifiers)
        while frontier:
            frontier = set().union(*(edges[ident] for ident in frontier)) - identifiers
            identifiers.update(frontier)
    active_union = {
        ident
        for identifiers in per_observation.values()
        for ident in identifiers
        if events[ident].date <= through
    }
    # Cash lineage uses the immutable observation date even when the state is
    # inspected later. Preserve complete effective revision history for both.
    max_cutoff = max([through, *(obs.date for obs in observations.values())])
    ledger_input = LedgerSnapshot(db, max_cutoff, event_ids=active_union)
    reviews = defaultdict(list)
    for review in (
        db.query(m.ReviewItem)
        .filter(m.ReviewItem.observation_id.in_(observation_ids))
        .order_by(m.ReviewItem.id)
    ):
        reviews[review.observation_id].append(values(review))
    # A shared event can have several original sources. Index by event once
    # instead of rescanning every source for every requested observation.
    sources = defaultdict(list)
    for oid, event_id, account_id, day, amount, role in (
        db.query(
            m.BankObservation.id,
            m.BankObservation.event_id,
            m.BankObservation.account_id,
            m.BankObservation.date,
            m.BankObservation.amount_cents,
            m.AccountScope.role,
        )
        .join(m.AccountScope, m.AccountScope.account_id == m.BankObservation.account_id)
        .filter(m.BankObservation.event_id.in_(active_union))
    ):
        if role in SOURCE_MOVEMENT_KINDS:
            sources[event_id].append(
                {
                    "observation_id": oid,
                    "event_id": event_id,
                    "kind": SOURCE_MOVEMENT_KINDS[role],
                    "account_id": account_id,
                    "date": day.isoformat(),
                    "amount_cents": amount,
                }
            )
    links = defaultdict(list)
    for receipt in (
        db.query(m.RequestRecord)
        .filter(
            m.RequestRecord.operation == "link_classified_transfer",
            or_(
                m.RequestRecord.result["withdrawal_id"]
                .as_integer()
                .in_(observation_ids),
                m.RequestRecord.result["deposit_id"].as_integer().in_(observation_ids),
            ),
        )
        .order_by(m.RequestRecord.key)
    ):
        value = {
            "request_key": receipt.key,
            **{
                key: receipt.result[key]
                for key in ("withdrawal_id", "deposit_id", "evidence")
            },
        }
        for ident in (value["withdrawal_id"], value["deposit_id"]):
            links[ident].append(value)
    from app.portfolio.transfer_associations import association_packets

    associations = association_packets(db, observation_ids)
    for ident in observation_ids:
        obs = observations[ident]
        active = sorted(i for i in per_observation[ident] if events[i].date <= through)
        rows_by_basis = ledger_input.project_bases(through, event_ids=active)
        # The original ordering is part of the state digest. Copy each
        # source so mutating one packet cannot change a sibling packet.
        originals = sorted(
            (dict(row) for eid in active for row in sources.get(eid, ())),
            key=lambda row: row["observation_id"],
        )
        state = _assemble_state(
            db,
            obs,
            through,
            active,
            events,
            rows_by_basis,
            reviews[ident],
            originals,
            ledger_input.project(obs.date, event_ids=active),
            entities[ident],
            links[ident],
            associations[ident],
            {i: revised[i] for i in active if i in revised},
        )
        yield state, rows_by_basis


def _assemble_state(
    db,
    obs,
    through,
    active,
    events,
    rows_by_basis,
    reviews,
    source_observations,
    cash_rows,
    entity_id,
    counterparty_links,
    transfer_associations,
    revised,
):
    residuals = {}
    cash = defaultdict(int)
    movements = defaultdict(int)
    for basis in ("accrual", "modified_cash_bank_posting"):
        totals = defaultdict(int)
        for row in rows_by_basis[basis]:
            amount = row["debit_cents"] - row["credit_cents"]
            if row["role"].startswith("suspense"):
                key = (
                    row["entity_id"],
                    row["account_id"],
                    *(row.get(k) for k in DIMENSIONS),
                )
                totals[key] += amount
            if basis == "accrual" and row["role"] == "bank":
                cash[(row["account_id"], row["date"])] += amount
            if basis == "accrual" and row["role"] in SOURCE_MOVEMENT_KINDS:
                movements[
                    (
                        SOURCE_MOVEMENT_KINDS[row["role"]],
                        row["event_id"],
                        row["account_id"],
                        row["date"],
                    )
                ] += amount
        residuals[basis] = [
            {
                "entity_id": key[0],
                "account_id": key[1],
                **dict(zip(DIMENSIONS, key[2:])),
                "amount_cents": amount,
            }
            for key, amount in sorted(totals.items(), key=lambda pair: repr(pair[0]))
            if amount
        ]
    state = {
        "observation": values(obs),
        "as_of": through.isoformat(),
        "event_ids": active,
        "suspense_residuals": residuals,
        "bank_movements": [
            {"account_id": key[0], "date": key[1], "amount_cents": amount}
            for key, amount in sorted(cash.items())
            if amount
        ],
        # These distinguish liability and transit activity from bank cash. The
        # immutable originals remain explicit even when two legs net to zero.
        "source_observations": source_observations,
        "source_movements": [
            {
                "kind": key[0],
                "event_id": key[1],
                "account_id": key[2],
                "date": key[3],
                "amount_cents": amount,
            }
            for key, amount in sorted(movements.items())
            if amount
        ],
        # Bind the caller's state guard to the complete effective economics,
        # including non-suspense allocation and basis changes.
        "effective_ledger_digest": digest(rows_by_basis),
        "reviews": reviews,
        "scope": "Explicit observation references and correction descendants; unrelated journals are not inferred.",
    }
    if revised:
        state["correction_source_revisions"] = [values(r) for r in revised.values()]
    if counterparty_links:
        state["counterparty_links"] = counterparty_links
    if transfer_associations:
        state["transfer_associations"] = transfer_associations
        state["remaining_unassociated_cents"] = abs(obs.amount_cents) - sum(
            row["amount_cents"] for row in transfer_associations if row["active"]
        )
    from app.portfolio.cash_lineage import normalized_cash
    from app.portfolio.service import Problem

    if obs.event_id:
        try:
            normalized, physical = normalized_cash(
                db,
                obs,
                state,
                rows=cash_rows,
                events={ident: events[ident] for ident in active},
                entity_id=entity_id,
                revised=revised,
            )
            state["cash_lineage"] = {
                "supported": True,
                "physical_line_ids": sorted(r["line_id"] for r in physical),
                "net_amount_cents": sum(
                    r["debit_cents"] - r["credit_cents"] for r in normalized
                ),
                "effective_components": normalized,
            }
        except Problem as exc:
            state["cash_lineage"] = {
                "supported": False,
                "code": exc.code,
                "message": str(exc),
            }
    state["state_digest"] = digest(state)
    return state
