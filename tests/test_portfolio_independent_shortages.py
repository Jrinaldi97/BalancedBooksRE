"""Separate historical alerts and responsibility without creating or moving money."""

import copy
from datetime import date

import pytest
from pydantic import ValidationError

from app.portfolio import models as m
from app.portfolio.assessments import shortage_assessment
from app.portfolio.ledger_snapshot import LedgerSnapshot
from app.portfolio.observation_state import observation_state
from app.portfolio.outgoing_funding import outgoing_funding_assessment
from app.portfolio.service import Problem, balance, execute
from app.portfolio.shortage_allocations import _replacement_balances
from tests import test_balancedbooks_portfolio as fixtures
from tests import test_portfolio_outgoing_funding as funding
from tests.test_balancedbooks_portfolio import bank_rows, journal, ln, run
from tests.test_portfolio_historical_proofs import (
    CUTOFF,
    financial_snapshot,
    resolution_data,
)

correction_pool = fixtures.correction_pool
funded = funding.funded


def _block(db, review):
    run(
        db,
        "retype_review",
        review_id=review.id,
        expected_code=review.code,
        new_code="software_limitation",
        evidence="Unsupported native workflow",
        source="Prior guarded preview",
    )


def _reconcile(db, bank):
    run(
        db,
        "reconcile",
        account_id=bank,
        start="2026-01-01",
        end=CUTOFF.isoformat(),
        opening_cents=0,
        ending_cents=balance(db, bank, CUTOFF),
    )


def _case(
    correction_pool, *, same_day=False, legacy=False, shortfall=3000, reconcile=True
):
    db, holder, bank, (target, other, reserve) = correction_pool
    source = run(
        db,
        "create_fund",
        code="SOURCE",
        holder_entity_id=holder,
        beneficiary_id=db.get(m.Fund, target).beneficiary_id,
        purpose="unresolved",
    )["fund_id"]
    day = "2026-02-01" if same_day else "2026-02-04"
    opening, debit, sibling, receipt = bank_rows(
        db,
        bank,
        [
            dict(date="2026-01-02", amount_cents=30000),
            dict(date="2026-02-01", amount_cents=-5000),
            dict(date="2026-02-01", amount_cents=-shortfall),
            dict(date=day, amount_cents=10000),
        ],
    )
    run(
        db,
        "pool_activity",
        observation_id=opening,
        fund_id=reserve,
        evidence="Other client funds",
    )
    first, second, original = [
        run(db, "post_bank", observation_id=oid, fund_id=fid, rationale="Statement")[
            "event_id"
        ]
        for oid, fid in ((debit, target), (sibling, other), (receipt, source))
    ]
    alert, other_alert = [
        db.query(m.ReviewItem).filter_by(event_id=eid, code="actual_shortage").one()
        for eid in (first, second)
    ]
    _block(db, alert)
    if legacy:
        result = journal(
            db,
            holder,
            day,
            [
                ln(bank, -10000, fund_id=source),
                ln(bank, 6000, fund_id=target),
                ln(bank, 4000, fund_id=other),
            ],
            corrects_id=original,
            source={"observation_id": receipt},
        )
    else:
        result = run(
            db,
            "correct_posted_pool_split",
            observation_id=receipt,
            review_id=db.query(m.ReviewItem)
            .filter_by(observation_id=receipt, code="suspense")
            .one()
            .id,
            expected_state_digest=observation_state(db, receipt)["state_digest"],
            evidence="Verified settlement report",
            components=[
                dict(
                    observation_id=receipt,
                    fund_id=f,
                    amount_cents=n,
                    evidence="Individual receipt",
                )
                for f, n in ((target, 6000), (other, 4000))
            ],
        )
    if reconcile:
        _reconcile(db, bank)
    return db, alert, other_alert, original, result["event_id"]


def _split(db, alert, original, amount=6000):
    data = resolution_data(db, alert, original)
    packet = shortage_assessment(db, alert.id, CUTOFF)
    part = next(
        row for row in packet["later_receipts"] if row["amount_cents"] == amount
    )
    data["restoration_component"] = {
        k: part[k] for k in ("line_id", "property_id", "amount_cents")
    }
    return data


@pytest.mark.parametrize("legacy", [False, True])
def test_only_exact_split_counts_and_distinct_funds_can_use_their_own_components(
    correction_pool, legacy
):
    db, alert, sibling, original, correction = _case(correction_pool, legacy=legacy)
    before = financial_snapshot(db)
    for review, amount in ((alert, 6000), (sibling, 4000)):
        data = _split(db, review, original, amount)
        result = run(db, "resolve_historical_shortage", **data)
        proof = result["restoration_receipt"]
        assert proof["amount_cents"] == amount
        assert proof["component"]["physical_amount_cents"] == 10000
        assert proof["component"]["excluded_cents"] == 10000 - amount
        assert proof["component"]["allocation_event_id"] == (
            None if legacy else correction
        )
        assert proof["balance_after_receipt_cents"] == 1000
        assert not proof["same_episode_review_ids"]
    assert financial_snapshot(db) == before


@pytest.mark.parametrize(
    "field", ["line", "amount", "property", "event", "unspecified", "wrong_reason"]
)
def test_split_rejects_guesses(correction_pool, field):
    db, alert, _, original, correction = _case(correction_pool)
    data = _split(db, alert, original)
    part = data["restoration_component"]
    if field == "line":
        part["line_id"] += 1
    elif field == "amount":
        part["amount_cents"] = 10000
    elif field == "property":
        part["property_id"] = 9999
    elif field == "event":
        data["corrective_event_id"] = correction
    elif field == "unspecified":
        del data["restoration_component"]
    else:
        data["reason"] = "import_order_artifact"
    with pytest.raises(ValidationError if field == "wrong_reason" else Problem):
        run(db, "resolve_historical_shortage", **data)
    assert alert.status == "open"


def test_single_day_allocation_preserves_separate_improved_deficit(correction_pool):
    db, alert, sibling, _, correction = _case(
        correction_pool, same_day=True, shortfall=8000
    )
    packet = shortage_assessment(db, alert.id, CUTOFF)
    related = next(
        r
        for r in packet["related_open_shortages"]
        if r["event_id"] == correction and sibling.detail == r["detail"]
    )
    other = db.get(m.ReviewItem, related["review_id"])
    data = resolution_data(db, alert, correction, "source_allocation_corrected")
    before = financial_snapshot(db)
    for ids in ([], [sibling.id], [alert.id], [other.id, sibling.id]):
        with pytest.raises(Problem) as err:
            run(
                db,
                "resolve_historical_shortage",
                preserved_shortage_review_ids=ids,
                **data,
            )
        assert err.value.code in ("replacement_deficit", "replacement_scope")
    result = run(
        db,
        "resolve_historical_shortage",
        preserved_shortage_review_ids=[other.id],
        **data,
    )
    proof = result["allocation_causal_proof"]
    (retained,) = proof["preserved_shortages"]
    assert retained["review_id"] == other.id and retained["improvement_cents"] == 4000
    assert retained["before_cents"] == -8000 and retained["after_cents"] == -4000
    assert proof["counterfactual_balance_cents"] == -5000
    assert other.status == sibling.status == "open" and alert.status == "resolved"
    assert result["review_lifecycle"]["preexisting_closed_ids"] == [alert.id]
    assert financial_snapshot(db) == before


def test_closing_separate_deficit_invalidates_earlier_proof(correction_pool):
    db, alert, sibling, _, correction = _case(
        correction_pool, same_day=True, shortfall=8000
    )
    other = (
        db.query(m.ReviewItem)
        .filter_by(code="actual_shortage", event_id=correction, detail=sibling.detail)
        .one()
    )
    data = resolution_data(db, alert, correction, "source_allocation_corrected")
    other.status = "resolved"
    db.flush()
    with pytest.raises(Problem) as err:
        run(
            db,
            "resolve_historical_shortage",
            preserved_shortage_review_ids=[other.id],
            **data,
        )
    assert err.value.code == "stale_assessment"
    fresh = resolution_data(db, alert, correction, "source_allocation_corrected")
    with pytest.raises(Problem) as err:
        run(
            db,
            "resolve_historical_shortage",
            preserved_shortage_review_ids=[other.id],
            **fresh,
        )
    assert err.value.code == "replacement_deficit"


def test_reference_to_open_shortage_cannot_waive_loss_of_funds(correction_pool):
    db, alert, _, original, correction = _case(
        correction_pool, same_day=True, reconcile=False
    )
    bank = correction_pool[2]
    alloc = db.query(m.LineAllocation).filter_by(event_id=correction).one()
    source = db.get(m.LineScope, alloc.line_id).fund_id
    charge = bank_rows(
        db, bank, [dict(date="2026-02-01", amount_cents=-12000)], name="late.csv"
    )[0]
    debit = run(
        db,
        "post_bank",
        observation_id=charge,
        fund_id=source,
        rationale="Other withdrawal",
    )
    # Simulate a legacy alert recorded for this very correction. It has
    # the right dimensions, but the correction worsens the deficit.
    other = (
        db.query(m.ReviewItem)
        .filter_by(code="actual_shortage", event_id=debit["event_id"])
        .one()
    )
    other.event_id = correction
    db.flush()
    _reconcile(db, bank)
    data = resolution_data(db, alert, correction, "source_allocation_corrected")
    with pytest.raises(Problem) as err:
        run(
            db,
            "resolve_historical_shortage",
            preserved_shortage_review_ids=[other.id],
            **data,
        )
    assert err.value.code == "replacement_deficit"
    assert alert.status == other.status == "open"


def test_changed_allocation_cannot_reuse_receipt_as_if_unchanged(correction_pool):
    db, alert, sibling, original, correction = _case(correction_pool)
    run(db, "resolve_historical_shortage", **_split(db, alert, original))
    old_data = _split(db, sibling, original, 4000)
    allocation = db.query(m.LineAllocation).filter_by(event_id=correction).one()
    src = db.get(m.Event, original)
    # Same economics, new dated attribution evidence superseding the map.
    revision = journal(
        db,
        correction_pool[1],
        "2026-02-04",
        [
            ln(fixtures.control(db, correction_pool[1], "equity"), 1),
            ln(fixtures.control(db, correction_pool[1], "suspense_credit"), -1),
        ],
        corrects_id=original,
        source=src.source,
    )
    db.add(
        m.LineAllocation(
            line_id=allocation.line_id,
            event_id=revision["event_id"],
            date=allocation.date,
            supersedes_id=allocation.id,
            components=allocation.components,
            evidence="Later allocation map",
        )
    )
    db.flush()
    with pytest.raises(Problem) as err:
        run(db, "resolve_historical_shortage", **old_data)
    assert err.value.code == "stale_assessment"
    fresh = _split(db, sibling, original, 4000)
    with pytest.raises(Problem) as err:
        run(db, "resolve_historical_shortage", **fresh)
    assert err.value.code == "restoration_reuse"


def test_balance_sweep_matches_dated_projection_for_revisions(correction_pool):
    db, _, _, _, correction = _case(correction_pool)
    allocation = db.query(m.LineAllocation).filter_by(event_id=correction).one()
    revised = copy.deepcopy(allocation.components)
    revised[0]["amount_cents"] -= 100
    revised[1]["amount_cents"] += 100
    db.add(
        m.LineAllocation(
            line_id=allocation.line_id,
            event_id=correction,
            date=date(2026, 2, 9),
            supersedes_id=allocation.id,
            components=revised,
            evidence="Reallocation on a nonposting day",
        )
    )
    db.flush()
    packet = LedgerSnapshot(
        db, CUTOFF, account_id=correction_pool[2], adjustments=False
    )
    funds = {r["fund_id"] for r in packet.rows} | {None}
    days = []
    for day, amounts in _replacement_balances(packet, funds, date(2026, 2, 1), CUTOFF):
        rows = packet.project(day)
        days.append(day)
        assert amounts == {
            f: sum(
                r["debit_cents"] - r["credit_cents"] for r in rows if r["fund_id"] == f
            )
            for f in funds
        }
    assert days == [date(2026, 2, 1), date(2026, 2, 4), date(2026, 2, 9), CUTOFF]


def _responsibility_case(funded, *, policy_patch=None, restore=False):
    db, holder, bank, unknown, own, obs, _, result = funded
    review = db.get(m.ReviewItem, result["open_funding_review_ids"][0])
    _block(db, review)
    amounts = [("2026-01-05", -12000)]
    if restore:
        amounts.extend([("2026-01-06", 3000), ("2026-01-07", -3500)])
    observed = bank_rows(
        db,
        bank,
        [dict(date=d, amount_cents=n) for d, n in amounts],
        name="deficits.csv",
    )
    for oid in observed:
        run(
            db,
            "post_bank",
            observation_id=oid,
            fund_id=own,
            rationale="Original bank statement",
        )
    opening = db.get(m.BankObservation, observed[0])
    shortage = (
        db.query(m.ReviewItem)
        .filter_by(code="actual_shortage", event_id=opening.event_id)
        .one()
    )
    assumptions = dict(
        observation_ids=[obs],
        review_ids=[review.id],
        receivable_event_ids=[review.event_id],
        amount_cents_by_observation=[3000],
        bank_account_id=bank,
        fund_id=own,
        unresolved_fund_id=unknown,
    )
    assumptions.update(policy_patch or {})
    policy = run(
        db,
        "record_policy",
        entity_id=holder,
        topic="Responsibility",
        start="2026-01-01",
        assumptions=assumptions,
        guidance="Holder is responsible for this receivable",
        treatment="Hold allocation until reconciled",
        reviewed_by="Reviewer",
        evidence="Owner statement",
    )
    cmd = funding.command(funded)
    cmd["operation"] = "record_funding_responsibility"
    cmd["data"].update(
        evidence_policy_id=policy["policy_id"], open_shortage_review_id=shortage.id
    )
    return db, review, shortage, cmd


def test_documented_responsibility_never_assigns_negative_cash(funded):
    db, review, shortage, cmd = _responsibility_case(funded)
    before = financial_snapshot(db)
    with pytest.raises(Problem) as err:
        execute(db, funding.command(funded))
    assert err.value.code == "funding_availability"
    result = execute(db, cmd)
    assert result["recorded_closing_cents"] == -2000
    assert result["cash_attribution_unchanged"] and not result["source_cash_verified"]
    assert result["resolved_review_ids"] == [review.id]
    assert result["review_lifecycle"]["net_open_reduction"] == 1
    assert review.status == "resolved" and shortage.status == "open"
    assert db.query(m.LineAllocation).count() == 0
    assert (
        db.get(m.ResearchRecord, result["record_id"]).payload[
            "preserved_shortage_review_id"
        ]
        == shortage.id
    )
    assert execute(db, cmd)["replayed"]
    assert financial_snapshot(db) == before
    assessment = outgoing_funding_assessment(db, cmd["data"]["observation_id"])
    assert not assessment["funding_reviews"]
    assert not assessment["documented_responsibilities"][0]["source_cash_verified"]
    run(
        db,
        "reopen_review",
        review_id=review.id,
        expected_resolution=review.resolution,
        expected_resolved_event_id=None,
        reason="Reassess source",
        evidence="Review availability",
    )
    with pytest.raises(Problem) as err:
        execute(db, funding.command(funded))
    assert err.value.code == "funding_availability"
    assert review.status == shortage.status == "open"
    assert financial_snapshot(db) == before


@pytest.mark.parametrize(
    "patch",
    [
        {"amount_cents_by_observation": [2999]},
        {"review_ids": []},
        {"observation_ids": [99999]},
        {"receivable_event_ids": [99999]},
        {"fund_id": True},
        {"unresolved_fund_id": None},
        {"bank_account_id": "1"},
        {"review_ids": [True]},
        {"amount_cents_by_observation": None},
    ],
)
def test_responsibility_requires_exact_and_typed_current_policy(funded, patch):
    db, review, shortage, cmd = _responsibility_case(funded, policy_patch=patch)
    with pytest.raises(Problem) as err:
        execute(db, cmd)
    assert err.value.code in ("responsibility_policy", "funding_evidence")
    assert review.status == shortage.status == "open"
    assert (
        db.query(m.ResearchRecord).filter_by(kind="funding_responsibility").count() == 0
    )


@pytest.mark.parametrize(
    "defect", ["interrupted", "wrong_fund", "closed", "outdated", "stale", "party"]
)
def test_responsibility_rejects_other_episodes_and_stale_inputs(funded, defect):
    db, review, shortage, cmd = _responsibility_case(
        funded, restore=defect == "interrupted"
    )
    data = cmd["data"]
    code = "responsibility_shortage"
    if defect == "wrong_fund":
        shortage.detail = shortage.detail.replace(
            f"fund {funded[4]} ", f"fund {funded[3]} "
        )
    elif defect == "closed":
        shortage.status = "resolved"
    elif defect == "outdated":
        run(
            db,
            "record_policy",
            entity_id=funded[1],
            topic="Responsibility",
            start="2026-01-01",
            supersedes_id=data["evidence_policy_id"],
            guidance="Revisit",
            treatment="Uncertain",
            reviewed_by="Reviewer",
            evidence="Additional source",
        )
        code = "funding_evidence"
    elif defect == "stale":
        data["expected_funding_digest"] = "f" * 64
        code = "stale_funding"
    elif defect == "party":
        data["party_id"] += 1
        code = "funding_party"
    db.flush()
    before = financial_snapshot(db)
    with pytest.raises(Problem) as err:
        execute(db, cmd)
    assert err.value.code == code
    assert review.status == "open"
    assert financial_snapshot(db) == before


def test_verified_split_must_itself_cross_the_negative_balance(correction_pool):
    db, _, sibling, original, _ = _case(correction_pool, shortfall=8000)
    with pytest.raises(Problem) as err:
        run(db, "resolve_historical_shortage", **_split(db, sibling, original, 4000))
    assert err.value.code == "unresolved_shortage"
    assert sibling.status == "open"


portfolio = fixtures.portfolio


@pytest.mark.parametrize("change", ["none", "delayed_posting", "unposted"])
def test_statement_window_preserves_each_ending_and_inventory(portfolio, change):
    from app.portfolio.reconciliation_evidence import validate_coverage

    db, holder, bank, expense, income = portfolio
    ids = bank_rows(
        db,
        bank,
        [
            dict(date="2026-01-31", amount_cents=1000),
            dict(date="2026-01-31", amount_cents=-200),
            dict(date="2026-02-01", amount_cents=-800),
        ],
    )
    for oid, offset in zip(ids, [income, expense, expense]):
        run(
            db,
            "post_bank",
            observation_id=oid,
            offset_account_id=offset,
            rationale="Statement",
        )
    expected = [
        run(
            db,
            "reconcile",
            account_id=bank,
            start=start,
            end=end,
            opening_cents=opening,
            ending_cents=closing,
        )["reconciliation_id"]
        for start, end, opening, closing in (
            ("2026-01-01", "2026-01-31", 100000, 100800),
            ("2026-02-01", "2026-02-28", 100800, 100000),
        )
    ]
    bank_scope = db.get(m.AccountScope, bank)
    if change == "none":
        assert validate_coverage(db, bank_scope, CUTOFF) == expected
        return
    if change == "delayed_posting":
        # A zero overall change cannot conceal a disagreement in January.
        for day, n in (("2026-01-31", 5), ("2026-02-01", -5)):
            journal(db, holder, day, [ln(bank, n), ln(income, -n)], observed=True)
        assert balance(db, bank, CUTOFF) == 100000
        code = "bank_reconciliation_difference"
    else:
        db.get(m.BankObservation, ids[-1]).status = "imported"
        db.flush()
        code = "stale_reconciliation"
    with pytest.raises(Problem) as err:
        validate_coverage(db, bank_scope, CUTOFF)
    assert err.value.code == code
