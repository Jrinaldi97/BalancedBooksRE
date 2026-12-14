"""Separate a documented prior transfer from a withdrawal's cash ancestry."""

from app.portfolio import models as m


def revisions(db, observation_ids):
    """The immutable record applies only to its named correction."""
    rows = db.query(m.ResearchRecord).filter(
        m.ResearchRecord.kind == "prefunding_evidence",
        m.ResearchRecord.observation_id.in_(observation_ids),
    )
    return {r.payload["correction_event_id"]: r for r in rows}


def ancestry(event, revisions_by_event):
    revision = revisions_by_event.get(event.id)
    if revision:
        return revision.payload["ancestry_event_ids"]
    return (event.source or {}).get("source_event_ids", [])


def distinguish_prefunding_evidence(db, data, actor):
    from app.portfolio.service import fail, get, scope
    from app.portfolio.review_workspace import append
    from app.portfolio.observation_state import observation_state

    obs = get(db, m.BankObservation, data.observation_id)
    correction = get(db, m.Event, data.correction_event_id)
    outgoing, incoming = [
        get(db, m.BankObservation, i)
        for i in (data.transfer_withdrawal_id, data.transfer_deposit_id)
    ]
    before = observation_state(db, obs.id)
    if before["state_digest"] != data.expected_state_digest:
        fail("stale_state", "Refresh the withdrawal and its complete source family")
    if (
        obs.status != "posted"
        or obs.amount_cents >= 0
        or not obs.event_id
        or correction.kind != "source_cash_attribution"
        or correction.corrects_id != obs.event_id
        or correction.date != obs.date
        or correction.source.get("observation_id") != obs.id
        or correction.id in revisions(db, [obs.id])
    ):
        fail("correction_source", "Choose an unrevised withdrawal cash attribution")
    owner = scope(db, obs.account_id)
    peer = scope(db, outgoing.account_id)
    if (
        owner.role != "bank"
        or peer.role != "bank"
        or peer.entity_id != owner.entity_id
        or outgoing.account_id == incoming.account_id
        or incoming.account_id != obs.account_id
        or outgoing.status != "posted"
        or incoming.status != "posted"
        or incoming.date != outgoing.date
        or incoming.date >= obs.date
        or outgoing.amount_cents != obs.amount_cents
        or incoming.amount_cents != -obs.amount_cents
    ):
        fail(
            "prefunding_pair",
            "Require an earlier equal internal transfer into the withdrawal account",
        )
    for leg, other in ((outgoing, incoming), (incoming, outgoing)):
        event = get(db, m.Event, leg.event_id)
        source = event.source
        if (
            event.kind != "transfer"
            or event.date != leg.date
            or event.corrects_id
            or source.get("purpose") != "internal"
            or source.get("observation_id") != leg.id
            or source.get("paired_observation_id") != other.id
            or source.get("counterparty_entity_id") != owner.entity_id
        ):
            fail(
                "prefunding_pair",
                "Require both original reciprocal internal-transfer records",
            )
    support = {outgoing.event_id, incoming.event_id}
    refs = correction.source.get("source_event_ids", [])
    if not support.issubset(refs) or obs.event_id not in refs:
        fail(
            "correction_source",
            "The immutable correction must name both transfer legs and the original withdrawal",
        )
    result = append(
        db,
        "prefunding_evidence",
        actor,
        {
            **data.model_dump(),
            "original_source_event_ids": refs,
            "ancestry_event_ids": [i for i in refs if i not in support],
            "supporting_event_ids": sorted(support),
        },
        observation_id=obs.id,
        account_id=obs.account_id,
    )
    cash = observation_state(db, obs.id)["cash_lineage"]
    if (
        not cash["supported"]
        or cash["net_amount_cents"] != obs.amount_cents
        or any(row["debit_cents"] for row in cash["effective_components"])
    ):
        fail(
            "cash_lineage",
            "Revised ancestry must prove one exact withdrawal and independently zero-net corrections",
        )
    return {**result, "cash_lineage": cash}
