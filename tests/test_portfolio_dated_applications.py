"""Do not consume capacity reserved by an already recorded later application."""

import pytest
from app.portfolio import models as m
from app.portfolio.service import Problem, control
from app.portfolio.observation_state import observation_state
from tests.test_balancedbooks_portfolio import portfolio as _portfolio, bank_rows, run
from tests.test_portfolio_owner_distributions import (
    distribution as _distribution,
    distribute,
)

portfolio = _portfolio
distribution = _distribution


def invoice(books, movements, kind="expense"):
    db, owner, bank, expense, income = books
    item = run(
        db,
        "recognize",
        code="Dated",
        entity_id=owner,
        date="2026-01-01",
        kind=kind,
        account_id=expense if kind == "expense" else income,
        control_id=control(db, owner, "payable" if kind == "expense" else "receivable"),
        amount_cents=10000,
        description="Synthetic invoice",
        evidence="Document",
    )["item_id"]
    return item, bank_rows(
        db,
        bank,
        [
            dict(
                date=f"2026-01-{day:02}",
                amount_cents=amount if kind == "expense" else -amount,
            )
            for day, amount in movements
        ],
    )


def apply(db, item, oid, op="settle", **kwargs):
    return run(
        db, op, item_id=item, observation_id=oid, evidence="Synthetic payment", **kwargs
    )


@pytest.mark.parametrize("kind", ["expense", "income"])
@pytest.mark.parametrize("posted", [False, True])
def test_earlier_settlement_cannot_overapply_before_a_later_return(
    portfolio, kind, posted
):
    db = portfolio[0]
    item, (paid, returned, earlier, allowed) = invoice(
        portfolio, [(10, -9000), (12, 5000), (5, -1001), (5, -1000)], kind
    )
    apply(db, item, paid)
    apply(db, item, returned, "return_settlement")
    kw = {}
    if posted:
        run(db, "post_bank", observation_id=earlier, rationale="Statement")
        review = (
            db.query(m.ReviewItem)
            .filter_by(code="suspense", observation_id=earlier)
            .one()
        )
        kw = dict(
            op="correct_posted_settlement",
            review_id=review.id,
            expected_state_digest=observation_state(db, earlier)["state_digest"],
        )
    before = db.query(m.Event).count()
    with pytest.raises(Problem, match="2026-01-10") as caught:
        apply(db, item, earlier, **kw)
    assert caught.value.code == "overpayment"
    assert db.query(m.Event).count() == before
    assert db.query(m.ItemApplication).count() == 2
    if posted:
        assert review.status == "open"
    else:
        assert db.get(m.BankObservation, earlier).event_id is None
    apply(db, item, allowed)


def test_earlier_return_cannot_consume_money_already_returned(portfolio):
    db = portfolio[0]
    item, (paid, returned, repaid, earlier, allowed) = invoice(
        portfolio, [(2, -10000), (14, 9900), (16, -7000), (10, 101), (10, 100)]
    )
    apply(db, item, paid)
    apply(db, item, returned, "return_settlement")
    apply(db, item, repaid)
    with pytest.raises(Problem, match="2026-01-14"):
        apply(db, item, earlier, "return_settlement")
    apply(db, item, allowed, "return_settlement")
    assert db.get(m.BankObservation, earlier).status == "imported"


def test_backdated_batch_sees_the_first_operation_and_rolls_it_back(portfolio):
    db = portfolio[0]
    item, ids = invoice(portfolio, [(15, -7000), (10, -4000)])
    with pytest.raises(Problem, match="2026-01-15"):
        run(
            db,
            "batch",
            operations=[
                dict(
                    operation="settle",
                    data=dict(item_id=item, observation_id=oid, evidence="Synthetic"),
                )
                for oid in ids
            ],
        )
    assert not db.query(m.ItemApplication).count()
    assert all(db.get(m.BankObservation, oid).event_id is None for oid in ids)


@pytest.mark.parametrize("distribution", [{}], indirect=True)
def test_custody_requires_beneficiary_workflow(distribution):
    db = distribution["db"]
    item = distribute(distribution)["custody_items"][0]["item_id"]
    oid = bank_rows(
        db,
        distribution["holder_bank"],
        [dict(date="2026-02-01", amount_cents=-1000)],
        "later.csv",
    )[0]
    with pytest.raises(Problem, match="beneficiary"):
        apply(db, item, oid)
    assert db.get(m.BankObservation, oid).event_id is None
