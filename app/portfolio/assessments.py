"""Evidence-bounded read-only investigation of historical shortage alerts."""

import re
from datetime import date
from app.models.transactions import TransactionLine, Transaction
from app.portfolio import models as m
from app.portfolio.ledger_snapshot import LedgerSnapshot
from app.portfolio.reports import read_snapshot
from app.portfolio.service import get, fail, scope, cents, digest


def alert_scope(detail):
    # Existing alerts encode their precise triggering scope in this fixed text.
    # Refuse to guess from unrelated lines if older/free-form text differs.
    match = re.fullmatch(
        r"Actual bank activity leaves account (\d+)(?: fund (\d+))? with a shortage; verify coverage, opening balances and financing\. Obligations remain owed\.",
        detail,
    )
    if match:
        return int(match[1]), int(match[2]) if match[2] else None
    return None


def classify_shortage(
    coverage_start, day, historical, original_balance, current, allocations
):
    # coverage_start establishes the supported start, not proof that every
    # later statement is present or that an opening balance is correct.
    coverage_known = coverage_start is not None and coverage_start <= day
    if not coverage_known:
        classification = "insufficient_source_coverage"
    elif historical >= 0 and original_balance < 0 and allocations:
        classification = "allocation_artifact_candidate"
    elif historical < 0 and current >= 0:
        classification = "historical_shortfall_later_nonnegative"
    elif historical < 0:
        classification = "unresolved_shortfall"
    else:
        classification = "no_end_of_day_shortfall"
    return classification


def shortage_assessment(db, review_id, through=None, corrective_event_ids=None):
    return _assess(db, review_id, through, corrective_event_ids)[0]


def _assess(db, review_id, through, corrective_event_ids):
    """Reuse the same immutable account snapshot for the subsequent proof."""
    read_snapshot(db)
    from app.portfolio.shortage_allocations import (
        canonical_event_ids,
        allocation_evidence,
    )
    from app.portfolio.reconciliation_evidence import coverage_snapshot

    selected = canonical_event_ids(corrective_event_ids)
    review = get(db, m.ReviewItem, review_id)
    from app.portfolio.review_workspace import original_review_code

    eligible = review.code == "actual_shortage" or (
        review.code == "software_limitation"
        and original_review_code(db, review) == "actual_shortage"
    )
    if not eligible or not review.event_id:
        fail("review_type", "Choose an actual shortage alert with an originating event")
    event = get(db, m.Event, review.event_id)
    through = through or date.today()
    if through < event.date:
        fail("assessment_date", "Assessment cutoff precedes the original alert")
    ids = alert_scope(review.detail)
    if ids is None:
        return {
            "review_id": review.id,
            "classification": "unknown_alert_scope",
            "read_only": True,
            "reason": "Original alert scope cannot be identified without guessing",
        }, None
    account_id, fund_id = ids
    bank = scope(db, account_id)
    if (
        bank.role != "bank"
        or bank.entity_id != review.entity_id
        or (
            fund_id is not None
            and get(db, m.Fund, fund_id).holder_entity_id != bank.entity_id
        )
    ):
        fail("alert_scope", "Alert account does not belong to the reviewed entity")
    packet = LedgerSnapshot(db, through, account_id=account_id, adjustments=False)
    rows = packet.project(through)
    scoped = [r for r in rows if fund_id is None or r["fund_id"] == fund_id]
    historical_rows = rows if through == event.date else packet.project(event.date)
    historical = sum(
        r["debit_cents"] - r["credit_cents"]
        for r in historical_rows
        if fund_id is None or r["fund_id"] == fund_id
    )
    current = sum(r["debit_cents"] - r["credit_cents"] for r in scoped)
    originals = (
        db.query(TransactionLine.debit, TransactionLine.credit)
        .join(Transaction, Transaction.id == TransactionLine.transaction_id)
        .join(m.LineScope, m.LineScope.line_id == TransactionLine.id)
        .filter(
            TransactionLine.account_id == account_id, Transaction.date <= event.date
        )
    )
    if fund_id is not None:
        originals = originals.filter(m.LineScope.fund_id == fund_id)
    original_balance = sum(cents(debit) - cents(credit) for debit, credit in originals)
    allocations = sorted(
        {
            r["allocation_event_id"]
            for r in historical_rows
            if r.get("allocation_event_id")
        }
    )
    legacy = legacy_allocation_candidates(
        db, account_id, fund_id, historical_rows, event
    )
    classification = classify_shortage(
        bank.coverage_start,
        event.date,
        historical,
        original_balance,
        current,
        allocations,
    )
    later_receipts = [
        {
            "line_id": r["line_id"],
            "event_id": r["event_id"],
            "property_id": r["property_id"],
            "allocation_event_id": r.get("allocation_event_id"),
            "date": r["date"],
            "amount_cents": r["debit_cents"] - r["credit_cents"],
        }
        for r in scoped
        if r["date"] > event.date.isoformat() and r["debit_cents"] > r["credit_cents"]
    ]
    result = {
        "review_id": review.id,
        "review_status": review.status,
        "review_code": review.code,
        "original_event_id": event.id,
        "account_id": account_id,
        "fund_id": fund_id,
        "alert_date": event.date.isoformat(),
        "as_of": through.isoformat(),
        "coverage_start": (
            bank.coverage_start.isoformat() if bank.coverage_start else None
        ),
        "original_scope_balance_cents": original_balance,
        "effective_historical_balance_cents": historical,
        "effective_current_balance_cents": current,
        "classification": classification,
        "allocation_event_ids": allocations,
        "legacy_allocation_corrections": legacy,
        "later_receipts": later_receipts,
        "read_only": True,
        "limitations": [
            "End-of-day balances do not establish intraday availability.",
            "Coverage start does not prove complete statements or an accurate opening balance.",
            "Later positivity and matching amounts do not prove the purpose or source of restoration.",
            "Allocation candidates require review of replacement scopes and correction evidence; no alert is resolved by this assessment.",
        ],
    }
    result["reconciliation_coverage"] = coverage_snapshot(db, bank, through)
    candidate_ids = sorted(
        set(allocations) | {c["event_id"] for c in legacy} | set(selected or [])
    )
    # A new allocation can preserve the closing amount while changing which
    # receipt component restores the fund. Bind the complete dated snapshot.
    result["ledger_digest"] = digest(rows)
    result["allocation_evidence"] = allocation_evidence(
        db,
        candidate_ids,
        through,
        assessed={
            account_id: (result["ledger_digest"], result["reconciliation_coverage"])
        },
    )
    result["related_open_shortages"] = [
        dict(review_id=r.id, event_id=r.event_id, detail=r.detail)
        for r in db.query(m.ReviewItem.id, m.ReviewItem.event_id, m.ReviewItem.detail)
        .filter(
            m.ReviewItem.event_id.in_(
                [
                    a["event_id"]
                    for a in result["allocation_evidence"]["allocations"]
                    if a["date"] == event.date.isoformat()
                ]
            ),
            m.ReviewItem.entity_id == review.entity_id,
            m.ReviewItem.id != review.id,
            m.ReviewItem.status == "open",
            m.ReviewItem.code == "actual_shortage",
        )
        .order_by(m.ReviewItem.id)
    ]
    if selected is not None:
        result["corrective_event_ids"] = selected
    result["resolution_contract"] = {
        "assessment_variant": (
            "correction_set" if selected is not None else "single_event"
        ),
        "allowed_reasons": (
            ["source_allocation_set_corrected"]
            if selected is not None
            else [
                "source_allocation_corrected",
                "import_order_artifact",
                "supported_restoration",
            ]
        ),
        "event_field": (
            "corrective_event_ids" if selected is not None else "corrective_event_id"
        ),
        "split_receipt": "For a split receipt select the original event and supply restoration_component with exact effective line_id, amount_cents and property_id. Only that fund component counts.",
        "independent_shortage": "For a single same-day allocation, preserved_shortage_review_ids must identify each separate open deficit on that correction. No deficit may be worsened.",
        "coverage_instruction": "Use a cutoff covered by actual reconciliations; no coverage is inferred beyond their endpoint.",
    }
    result["assessment_digest"] = digest(result)
    return result, packet


def _correction_events(db, event_ids):
    # Long bank histories can exceed SQLite's parameter limit. Keep proof
    # ordering stable across query plans and batches.
    ids = sorted(event_ids)
    for start in range(0, len(ids), 500):
        yield from (
            db.query(m.Event)
            .filter(
                m.Event.id.in_(ids[start : start + 500]),
                m.Event.corrects_id.isnot(None),
            )
            .order_by(m.Event.id)
        )


def legacy_allocation_candidates(
    db, account_id, fund_id, historical_rows, event, *, fast_path=True
):
    """Whole-account deltas cannot be both zero-net and positive."""
    if fund_id is None and fast_path:
        return []
    candidates = []
    observation_ids = set()
    rows_by_event = {}
    for row in historical_rows:
        rows_by_event.setdefault(row["event_id"], []).append(row)
    for candidate in _correction_events(db, rows_by_event):
        selected = rows_by_event[candidate.id]
        delta = sum(
            r["debit_cents"] - r["credit_cents"]
            for r in selected
            if fund_id is None or r["fund_id"] == fund_id
        )
        transfers_scope = bool(
            selected
            and delta > 0
            and sum(r["debit_cents"] - r["credit_cents"] for r in selected) == 0
        )
        if fast_path and not transfers_scope:
            continue
        obs_id = (candidate.source or {}).get("observation_id")
        obs = db.get(m.BankObservation, obs_id) if obs_id else None
        if not obs or obs.account_id != account_id:
            continue
        observation_ids.add(obs.id)
        if transfers_scope:
            candidates.append(
                (
                    obs.id,
                    {
                        "event_id": candidate.id,
                        "scope_delta_cents": delta,
                        "replacement_fund_ids": sorted(
                            {
                                r["fund_id"]
                                for r in selected
                                if r["credit_cents"] > r["debit_cents"]
                            },
                            key=repr,
                        ),
                    },
                )
            )
    supported = _supported_cash_sources(db, sorted(observation_ids), event.date)
    return [proof for obs_id, proof in candidates if obs_id in supported]


def _supported_cash_sources(db, observation_ids, cutoff):
    """Share the existing dated lineage validator across bounded batches."""
    from app.portfolio.observation_state import observation_states
    from app.portfolio.service import Problem

    supported = set()
    for start in range(0, len(observation_ids), 200):
        batch = observation_ids[start : start + 200]
        try:
            states = observation_states(db, batch, cutoff)
        except Problem:
            # An invalid source may block assembly of an entire batch. Preserve
            # the original per-source behavior for independently valid siblings.
            states = []
            for ident in batch:
                try:
                    states.extend(observation_states(db, [ident], cutoff))
                except Problem:
                    continue
        supported.update(
            s["observation"]["id"]
            for s in states
            if s.get("cash_lineage", {}).get("supported")
        )
    return supported


def resolve_historical(db, data, actor):
    """Resolve one dated alert using a fresh bounded proof, without posting."""
    import json
    from app.portfolio.reconciliation_evidence import validate_coverage
    from app.portfolio.shortage_allocations import validate_allocations
    from app.portfolio.shortage_lineage import restoration_receipt

    assessment, packet = _assess(
        db, data.review_id, data.as_of, data.corrective_event_ids
    )
    if assessment.get("assessment_digest") != data.expected_assessment_digest:
        fail("stale_assessment", "Refresh the dated shortage assessment")
    review = get(db, m.ReviewItem, data.review_id)
    if review.status != "open":
        fail("review_state", "This alert is already resolved")
    bank = scope(db, assessment["account_id"])
    alert = get(db, m.Event, review.event_id)
    selected_ids = data.corrective_event_ids or [data.corrective_event_id]
    corrections = [get(db, m.Event, ident) for ident in selected_ids]
    if not bank.coverage_start or bank.coverage_start > alert.date:
        fail("incomplete_coverage", "A supported opening cutoff is required")
    if any(c.date > data.as_of for c in corrections):
        fail("correction_date", "Correction is after the selected historical cutoff")
    used = validate_coverage(db, bank, data.as_of)
    proof = {}
    if data.reason in {
        "source_allocation_corrected",
        "source_allocation_set_corrected",
    }:
        proof["allocation_causal_proof"] = validate_allocations(
            db,
            assessment,
            selected_ids,
            data.preserved_shortage_review_ids,
            packet=packet,
        )
    elif data.reason == "import_order_artifact":
        if (
            assessment["effective_historical_balance_cents"] < 0
            or corrections[0].id != alert.id
        ):
            fail(
                "historical_deficit",
                "An import-order assessment must refer to the original alert and nonnegative historical holdings",
            )
        if assessment["original_scope_balance_cents"] < 0 and (
            assessment["allocation_event_ids"]
            or assessment["legacy_allocation_corrections"]
        ):
            fail(
                "allocation_evidence_required",
                "Use the allocation proof for shortages removed by allocation corrections",
            )
    else:
        proof["restoration_receipt"] = restoration_receipt(
            db, assessment, corrections[0], data.restoration_component, packet=packet
        )
    review.status = "resolved"
    # A combined proof has no invented single corrective journal.
    review.resolved_event_id = corrections[0].id if len(corrections) == 1 else None
    review.resolution = json.dumps(
        {
            "reason": data.reason,
            "evidence": data.evidence,
            "coverage_evidence": data.coverage_evidence,
            "assessment": assessment,
            "corrective_event_ids": selected_ids,
            "reconciliation_ids": used,
            "intraday_availability": "not_established",
            **proof,
        },
        sort_keys=True,
    )
    return {
        "review_id": review.id,
        "resolved_review_ids": [review.id],
        "assessment": assessment,
        "corrective_event_ids": selected_ids,
        "reconciliation_ids": used,
        "bank_cash_delta_cents": 0,
        "later_alerts_unchanged": True,
        "financial_entries_added": False,
        **proof,
    }
