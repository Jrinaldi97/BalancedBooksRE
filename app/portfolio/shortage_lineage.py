"""Identify physical restoration receipts across immutable classification history."""

import json
from datetime import date
from sqlalchemy import literal_column, select, func, true, union_all
from app.portfolio import models as m
from app.portfolio.ledger_snapshot import LedgerSnapshot
from app.models.transactions import TransactionLine


def restoration_receipt(db, assessment, selected, component=None, *, packet=None):
    from app.portfolio.service import get, fail, cents, digest, scope

    account_id, fund_id = assessment["account_id"], assessment["fund_id"]
    source = selected.source or {}
    obs_id = source.get("observation_id") if isinstance(source, dict) else None
    obs = db.get(m.BankObservation, obs_id) if type(obs_id) is int else None
    if (
        assessment["effective_historical_balance_cents"] >= 0
        or not obs
        or obs.status != "posted"
        or obs.amount_cents <= 0
        or obs.account_id != account_id
        or obs.date != selected.date
        or selected.date <= date.fromisoformat(assessment["alert_date"])
        or not obs.event_id
    ):
        fail(
            "restoration_evidence",
            "Identify a later original receipt in the exact shortage scope",
        )
    # Keep indexed single-source and batch references separate. Mixing them
    # under an OR otherwise expands JSON for every event in the company.
    scalar = func.json_extract(m.Event.source, literal_column("'$.observation_id'"))
    linked_ids = func.json_each(m.Event.source, "$.observation_ids").table_valued(
        "value"
    )
    root_ids = union_all(
        select(m.Event.id).where(m.Event.id == obs.event_id),
        select(m.Event.id).where(scalar == obs.id),
        select(m.Event.id)
        .join_from(m.Event, linked_ids, true())
        .where(
            func.json_type(m.Event.source, literal_column("'$.observation_ids'"))
            == "array",
            linked_ids.c.value == obs.id,
        ),
    )
    roots = db.query(m.Event).filter(m.Event.id.in_(root_ids))
    events = {e.id: e for e in roots}
    frontier = set(events)
    while frontier:
        children = db.query(m.Event).filter(m.Event.corrects_id.in_(frontier)).all()
        frontier = {e.id for e in children} - events.keys()
        events.update({e.id: e for e in children})
    for event in events.values():
        metadata = event.source or {}
        if (
            event.date != obs.date
            or not isinstance(metadata, dict)
            or type(metadata.get("observation_id", obs.id)) is not int
            or metadata.get("observation_id", obs.id) != obs.id
            or not isinstance(metadata.get("observation_ids", []), list)
            or not isinstance(metadata.get("source_event_ids", []), list)
            or any(
                type(i) is not int or i != obs.id
                for i in metadata.get("observation_ids", [])
            )
            or any(
                type(i) is not int or i not in events
                for i in metadata.get("source_event_ids", [])
            )
            or (event.corrects_id is not None and event.corrects_id not in events)
        ):
            fail(
                "restoration_lineage",
                "Receipt ancestry includes another source, date or observation",
            )
    # Query all immutable physical bank rows, before any effective attribution.
    physical = (
        db.query(TransactionLine, m.JournalScope)
        .join(
            m.JournalScope,
            m.JournalScope.transaction_id == TransactionLine.transaction_id,
        )
        .join(m.AccountScope, m.AccountScope.account_id == TransactionLine.account_id)
        .filter(m.JournalScope.event_id.in_(events), m.AccountScope.role == "bank")
        .all()
    )
    originals = [
        (line, journal) for line, journal in physical if journal.event_id == selected.id
    ]
    if (
        len(originals) != 1
        or originals[0][0].account_id != account_id
        or cents(originals[0][0].debit) - cents(originals[0][0].credit)
        != obs.amount_cents
    ):
        fail(
            "restoration_evidence",
            "Select the unique original physical receipt, not a later attribution or classification",
        )
    # A new positive source under the same observation would be duplicate funding.
    # Cashless classification descendants are supported; gross attribution needs
    # the allocation workflow instead of being treated as another receipt.
    overlays = {}
    for line, journal in physical:
        if journal.event_id == selected.id:
            continue
        # Net only within one correction, account, and date. Separate economic
        # movements cannot cancel each other across events or bank accounts.
        line_scope = db.get(m.LineScope, line.id)
        key = (
            journal.event_id,
            line.account_id,
            line_scope.fund_id if line_scope else None,
        )
        overlays[key] = overlays.get(key, 0) + cents(line.debit) - cents(line.credit)
    if packet is None:
        packet = LedgerSnapshot(db, obs.date, account_id=account_id, adjustments=False)
    rows = packet.project(obs.date)
    normalized = None
    if any(overlays.values()) or component is not None:
        family = [r for r in rows if r["event_id"] in events]
        if {r["line_id"] for r in family} != {line.id for line, _ in physical}:
            fail(
                "restoration_lineage",
                "Receipt cash includes another bank, date or unscoped physical line",
            )
        # A dated, zero-net legacy attribution can move the original receipt
        # between fund dimensions without adding any physical bank movement.
        # Use the same strict source-family normalizer as posted corrections;
        # never net unrelated events, accounts, dates or observations together.
        from types import SimpleNamespace
        from app.portfolio.cash_lineage import normalized_cash
        from app.portfolio.service import Problem

        original_ref = SimpleNamespace(
            id=obs.id,
            event_id=selected.id,
            account_id=obs.account_id,
            date=obs.date,
            amount_cents=obs.amount_cents,
        )
        try:
            normalized, _ = normalized_cash(
                db,
                original_ref,
                {"event_ids": sorted(events)},
                events=events,
                rows=family,
            )
        except Problem as exc:
            fail(
                "restoration_lineage",
                str(exc),
                {
                    "observation_id": obs.id,
                    "selected_event_id": selected.id,
                    "source_event_ids": sorted(events),
                    "blocking_scopes": [
                        {
                            "event_id": key[0],
                            "account_id": key[1],
                            "fund_id": key[2],
                            "amount_cents": amount,
                        }
                        for key, amount in overlays.items()
                        if amount
                    ],
                },
            )
        if any(row["credit_cents"] for row in normalized):
            fail(
                "restoration_lineage",
                "Receipt attribution cannot borrow from another fund",
                {"effective_components": normalized},
            )
    classification = get(db, m.Event, obs.event_id)
    if classification.id != selected.id:
        descendants = {selected.id}
        while True:
            expanded = descendants | {
                e.id for e in events.values() if e.corrects_id in descendants
            }
            if expanded == descendants:
                break
            descendants = expanded
        explicit_links = (
            db.query(m.CashClassification)
            .filter_by(
                line_id=originals[0][0].id, event_id=classification.id, date=obs.date
            )
            .all()
        )
        if classification.id not in descendants:
            # match_transfer originally changed the pointer without corrects_id.
            # Its immutable per-line classification is the explicit linking edge.
            pair_id = (classification.source or {}).get("paired_observation_id")
            pair = db.get(m.BankObservation, pair_id) if type(pair_id) is int else None
            peer = db.get(m.Event, pair.event_id) if pair and pair.event_id else None
            holder = scope(db, obs.account_id)
            pair_holder = scope(db, pair.account_id) if pair else None
            if (
                classification.kind != "transfer"
                or len(explicit_links) != 1
                or (classification.source or {}).get("purpose")
                not in {"internal", "advance", "repayment"}
                or not pair
                or pair.id == obs.id
                or pair.account_id == obs.account_id
                or pair.status != "posted"
                or pair.amount_cents != -obs.amount_cents
                or not peer
                or peer.kind != "transfer"
                or (peer.source or {}).get("observation_id") != pair.id
                or (peer.source or {}).get("paired_observation_id") != obs.id
                or (peer.source or {}).get("purpose")
                != (classification.source or {}).get("purpose")
                or holder.role != "bank"
                or pair_holder.role != "bank"
                or (classification.source or {}).get("counterparty_entity_id")
                != pair_holder.entity_id
                or (peer.source or {}).get("counterparty_entity_id") != holder.entity_id
                or (
                    (holder.entity_id == pair_holder.entity_id)
                    != ((classification.source or {}).get("purpose") == "internal")
                )
            ):
                fail(
                    "restoration_lineage",
                    "The current classification has no verified reciprocal receipt ancestry",
                )
        permitted = descendants | {classification.id}
        if set(events) - permitted:
            fail(
                "restoration_lineage",
                "Unrelated receipt classifications make the source ambiguous",
            )
    elif any(e.id != selected.id and e.corrects_id is None for e in events.values()):
        fail(
            "restoration_lineage", "Multiple unrelated originals claim the same receipt"
        )
    scoped = [r for r in rows if fund_id is None or r["fund_id"] == fund_id]
    incoming = sum(
        r["debit_cents"] - r["credit_cents"]
        for r in (normalized if normalized is not None else scoped)
        if (fund_id is None or r["fund_id"] == fund_id)
        and (normalized is not None or r["line_id"] == originals[0][0].id)
    )
    component_proof = None
    if component:
        component_proof = _component_proof(
            db, component, obs, fund_id, incoming, events, family, normalized
        )
    elif incoming != obs.amount_cents:
        fail(
            "restoration_evidence",
            "The whole physical receipt must belong to the original shortage scope",
        )
    closing = sum(r["debit_cents"] - r["credit_cents"] for r in scoped)
    before = closing - incoming
    if before >= 0 or closing < 0:
        fail(
            "unresolved_shortage",
            "The identified receipt does not itself restore this shortfall",
        )
    # An alert cannot borrow a receipt from a later, separate deficit episode.
    daily = {}
    if fund_id is None:
        for row in packet.rows:
            daily[row["date"]] = (
                daily.get(row["date"], 0) + row["debit_cents"] - row["credit_cents"]
            )
    else:
        # An allocation can change a balance on a day without a posting.
        # Do not backdate the final attribution to the source line.
        from app.portfolio.dated_balances import fund_movements

        for day, _, delta, _, _ in fund_movements(packet, {fund_id}):
            daily[day] = daily.get(day, 0) + delta
    running = 0
    episode_start = None
    alert_date = assessment["alert_date"]
    for day in sorted(daily):
        if day >= obs.date.isoformat():
            break
        prior = running
        running += daily[day]
        if running < 0 and prior >= 0:
            episode_start = day
        if running >= 0:
            episode_start = None
            if day >= alert_date:
                fail(
                    "restoration_episode",
                    "The original deficit ended before this receipt",
                )
    if episode_start is None or episode_start > alert_date:
        fail(
            "restoration_episode",
            "The receipt does not close the original dated deficit episode",
        )
    proof = {
        "observation_id": obs.id,
        "physical_event_id": selected.id,
        "physical_line_id": originals[0][0].id,
        "classification_event_id": classification.id,
        "amount_cents": incoming,
        "account_id": account_id,
        "fund_id": fund_id,
        "deficit_start": episode_start,
        "restoration_date": obs.date.isoformat(),
        "balance_before_receipt_cents": before,
        "balance_after_receipt_cents": closing,
        "normalized_attribution": normalized,
    }
    if component_proof:
        proof["component"] = component_proof
    proof["episode_id"] = digest(
        {
            k: proof[k]
            for k in (
                "observation_id",
                "account_id",
                "fund_id",
                "deficit_start",
                "restoration_date",
            )
        }
    )
    shared = []
    # A restoration is a single-event operation. Every previous proof names
    # the physical receipt as resolved_event_id. Include all family events
    # for historical classifications, regardless of the alert's current type.
    for review in db.query(
        m.ReviewItem.id, m.ReviewItem.resolution, m.ReviewItem.resolved_event_id
    ).filter(
        m.ReviewItem.resolved_event_id.in_(events), m.ReviewItem.status == "resolved"
    ):
        try:
            prior = json.loads(review.resolution or "{}")
        except (ValueError, TypeError):
            continue
        if not isinstance(prior, dict):
            continue
        previous = prior.get("restoration_receipt")
        if not isinstance(previous, dict):
            previous = {}
        if previous.get("observation_id") == obs.id or (
            prior.get("reason") == "supported_restoration"
            and review.resolved_event_id == selected.id
        ):
            prior_part = previous.get("component")
            if (
                isinstance(prior_part, dict)
                and component_proof
                and previous.get("fund_id") != fund_id
                and prior_part.get("source_digest") == component_proof["source_digest"]
            ):
                # Two distinct fund components may even share the same physical
                # line, but only under the exact same verified allocation map.
                continue
            if (
                previous.get("episode_id") != proof["episode_id"]
                or prior_part != component_proof
            ):
                fail(
                    "restoration_reuse",
                    "This receipt was already used outside the verified deficit episode",
                )
            shared.append(review.id)
    proof["same_episode_review_ids"] = sorted(shared)
    return proof


def _component_proof(db, component, obs, fund_id, incoming, events, family, normalized):
    """Attribute only an exact, effective receipt component to a single fund."""
    from app.portfolio.service import get, fail, scope, digest

    holder = scope(db, obs.account_id).entity_id
    targets = [r for r in family if r["fund_id"] == fund_id and r["debit_cents"]]
    # Require one unambiguous contributing line, not a positive line that
    # was subsequently zeroed and replaced by another one for the same total.
    if (
        fund_id is None
        or len(targets) != 1
        or targets[0]["line_id"] != component.line_id
        or targets[0]["property_id"] != component.property_id
        or targets[0]["debit_cents"] != component.amount_cents
        or not 0 < incoming < obs.amount_cents
        or incoming != component.amount_cents
    ):
        fail(
            "restoration_component",
            "Require one exact, positive, source-backed component in the reviewed fund",
        )
    for row in family:
        revision = row.get("allocation_event_id")
        if revision is not None and revision not in events:
            fail(
                "restoration_lineage",
                "The allocation event is outside the original receipt family",
            )
    for row in normalized:
        if row["fund_id"] is None:
            continue
        fund = get(db, m.Fund, row["fund_id"])
        if (
            fund.holder_entity_id != holder
            or (fund.property_id and fund.property_id != row["property_id"])
            or (fund.unit_id and fund.unit_id != row["unit_id"])
        ):
            fail(
                "restoration_component",
                "Receipt funds must match their bank holder, property and unit",
            )
    return {
        **component.model_dump(),
        "event_id": targets[0]["event_id"],
        "allocation_event_id": targets[0].get("allocation_event_id"),
        "physical_amount_cents": obs.amount_cents,
        "excluded_cents": obs.amount_cents - incoming,
        "source_digest": digest(
            [
                (
                    r["event_id"],
                    r["line_id"],
                    r.get("allocation_event_id"),
                    r["fund_id"],
                    r["property_id"],
                    r["unit_id"],
                    r["debit_cents"],
                    r["credit_cents"],
                )
                for r in family
            ]
        ),
    }
