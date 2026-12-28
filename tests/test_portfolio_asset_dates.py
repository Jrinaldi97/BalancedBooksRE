"""Native BBRE posts supported amounts, with explicit schedule boundaries."""

import pytest

from app.portfolio import models as m
from app.portfolio.service import Problem, balance
from tests.test_balancedbooks_portfolio import account, portfolio as _portfolio, run

portfolio = _portfolio


@pytest.fixture
def machine(portfolio):
    db, owner, _, expense, _ = portfolio
    contra = account(db, owner, "accumulated", "asset", "contra_asset")

    def schedule(code="press", supersedes_id=None, **inputs):
        return run(
            db,
            "create_schedule",
            entity_id=owner,
            kind="asset",
            code=code,
            description="Machine",
            evidence="Supplier invoice and approved schedule",
            supersedes_id=supersedes_id,
            inputs={
                "asset_kind": "equipment",
                "cost_cents": 15000,
                "available_for_use": "2026-02-01",
                **inputs,
            },
        )["schedule_id"]

    def depreciate(sid, day="2026-03-31"):
        return run(
            db,
            "depreciate",
            schedule_id=sid,
            date=day,
            amount_cents=123,
            expense_account_id=expense,
            accumulated_account_id=contra,
            evidence="Approved schedule",
        )

    return db, expense, contra, schedule, depreciate


@pytest.mark.parametrize(
    "inputs,code",
    [
        ({"salvage_cents": -1}, "asset_inputs"),
        ({"asset_kind": " Land "}, "nondepreciable"),
        ({"available_for_use": 20260201}, "asset_date"),
        ({"available_for_use": "2026-02-29"}, "asset_date"),
        ({"available_for_use": "2026-04-01"}, "asset_date"),
        ({"purchase_date": "2026-04-01"}, "asset_date"),
        ({"disposal_date": "2026-03-30"}, "asset_date"),
        ({"disposal_date": "unknown"}, "asset_date"),
    ],
)
def test_unsupported_inputs_leave_schedule_and_books_unposted(machine, inputs, code):
    db, expense, contra, schedule, depreciate = machine
    sid = schedule(**inputs)
    with pytest.raises(Problem) as exc:
        depreciate(sid)
    assert exc.value.code == code
    assert db.query(m.SchedulePosting).count() == 0
    assert balance(db, expense) == balance(db, contra) == 0


def test_revised_disposal_cannot_predate_posted_depreciation(machine):
    db, expense, contra, schedule, depreciate = machine
    old = schedule(purchase_date=None)
    depreciate(old)
    revised = schedule("revision", old, disposal_date="2026-03-15")
    with pytest.raises(Problem, match="precedes posted depreciation"):
        depreciate(revised, "2026-02-28")
    assert balance(db, expense) == 123 and balance(db, contra) == -123
    final = schedule("corrected", revised, disposal_date="2026-04-30")
    depreciate(final, "2026-04-30")
    assert balance(db, expense) == 246 and balance(db, contra) == -246
