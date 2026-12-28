"""Adapted from SlowBooks Pro #1796 for the BBRE chart of accounts."""

from datetime import date
from decimal import Decimal

import pytest

from app.models.accounts import Account, AccountType
from app.services.cash_flow import statement_of_cash_flows
from tests.test_cash_flow_report import _post

START, END = date(2026, 12, 1), date(2026, 12, 31)
DAY = date(2026, 12, 1)


@pytest.fixture
def chart(db_session):
    made = {
        "checking": Account(
            name="Checking", account_type=AccountType.ASSET, bank_kind="bank"
        ),
        "equipment": Account(
            name="Equipment",
            account_number="1500",
            account_type=AccountType.ASSET,
        ),
        "vehicles": Account(
            name="Vehicles",
            account_number="1520",
            account_type=AccountType.ASSET,
        ),
        "loan": Account(
            name="Equipment loan",
            account_number="2500",
            account_type=AccountType.LIABILITY,
        ),
        "equity": Account(
            name="Owner contributions",
            account_number="3000",
            account_type=AccountType.EQUITY,
        ),
        "interest": Account(name="Interest expense", account_type=AccountType.EXPENSE),
        "revenue": Account(name="Service revenue", account_type=AccountType.INCOME),
    }
    db_session.add_all(made.values())
    db_session.flush()
    return made


def _statement(db_session):
    db_session.flush()
    out = statement_of_cash_flows(db_session, START, END)
    # the sections add up to the change in the bank accounts, always
    sections = Decimal(str(out["total_operating"]))
    sections += Decimal(str(out["total_investing"])) + Decimal(
        str(out["total_financing"])
    )
    assert sections == Decimal(str(out["net_change"]))
    assert Decimal(str(out["net_change"])) == Decimal(
        str(out["ending_cash"])
    ) - Decimal(str(out["beginning_cash"]))
    return out


def _note(out):
    return [(r["account_name"], r["amount"]) for r in out["noncash"]]


def _lines(out, key):
    return [(r["account_name"], r["amount"]) for r in out[key]]


def test_equipment_bought_on_a_loan_is_in_no_section(client, db_session, chart):
    _post(
        db_session,
        DAY,
        "journal",
        (chart["equipment"], "10000", "0"),
        (chart["loan"], "0", "10000"),
    )
    out = _statement(db_session)
    assert out["investing"] == [] and out["financing"] == []
    assert out["total_investing"] == 0 and out["total_financing"] == 0
    assert out["total_operating"] == 0 and out["net_change"] == 0
    assert _note(out) == [("Equipment acquired with Equipment loan", 10000.0)]
    assert out["total_noncash"] == 10000.0
    row = out["noncash"][0]
    assert row["account_id"] is None and row["group"] == "noncash"
    assert row["investing_account_id"] == chart["equipment"].id
    assert row["financing_account_id"] == chart["loan"].id


def test_cash_paid_and_cash_borrowed_read_as_before(client, db_session, chart):
    _post(
        db_session,
        DAY,
        "journal",
        (chart["equipment"], "10000", "0"),
        (chart["checking"], "0", "10000"),
    )
    _post(
        db_session,
        DAY,
        "journal",
        (chart["checking"], "6000", "0"),
        (chart["loan"], "0", "6000"),
    )
    # a payment on the loan, with its interest
    _post(
        db_session,
        date(2026, 12, 20),
        "journal",
        (chart["loan"], "500", "0"),
        (chart["interest"], "40", "0"),
        (chart["checking"], "0", "540"),
    )
    out = _statement(db_session)
    assert _lines(out, "investing") == [("Equipment", -10000.0)]
    assert _lines(out, "financing") == [("Equipment loan", 5500.0)]
    assert out["noncash"] == [] and out["total_noncash"] == 0
    assert out["net_change"] == -4540.0


def test_a_down_payment_is_investing_and_the_note_is_the_rest(
    client, db_session, chart
):
    _post(
        db_session,
        DAY,
        "journal",
        (chart["vehicles"], "10000", "0"),
        (chart["checking"], "0", "2000"),
        (chart["loan"], "0", "8000"),
    )
    out = _statement(db_session)
    assert _lines(out, "investing") == [("Vehicles", -2000.0)]
    assert out["financing"] == [] and out["net_change"] == -2000.0
    assert _note(out) == [("Vehicles acquired with Equipment loan", 8000.0)]


def test_proceeds_deposited_and_paid_out_in_one_entry_are_cash_both_ways(
    client, db_session, chart
):
    _post(
        db_session,
        DAY,
        "journal",
        (chart["checking"], "8000", "0"),
        (chart["loan"], "0", "8000"),
        (chart["equipment"], "10000", "0"),
        (chart["checking"], "0", "10000"),
    )
    out = _statement(db_session)
    assert _lines(out, "investing") == [("Equipment", -10000.0)]
    assert _lines(out, "financing") == [("Equipment loan", 8000.0)]
    assert out["noncash"] == []


def test_an_asset_the_owner_put_in_and_one_given_up_for_a_loan(
    client, db_session, chart
):
    _post(
        db_session,
        DAY,
        "journal",
        (chart["equipment"], "3000", "0"),
        (chart["equity"], "0", "3000"),
    )
    _post(
        db_session,
        date(2026, 12, 9),
        "journal",
        (chart["loan"], "4000", "0"),
        (chart["vehicles"], "0", "4000"),
    )
    out = _statement(db_session)
    assert out["investing"] == [] and out["financing"] == []
    assert _note(out) == [
        ("Equipment acquired with Owner contributions", 3000.0),
        ("Vehicles given up for Equipment loan", 4000.0),
    ]
    assert out["total_noncash"] == 7000.0


def test_the_same_pair_twice_is_one_row_and_a_cash_purchase_stays(
    client, db_session, chart
):
    for day, amount in ((1, "10000"), (15, "2500")):
        _post(
            db_session,
            date(2026, 12, day),
            "journal",
            (chart["equipment"], amount, "0"),
            (chart["loan"], "0", amount),
        )
    _post(
        db_session,
        date(2026, 12, 18),
        "journal",
        (chart["equipment"], "700", "0"),
        (chart["checking"], "0", "700"),
    )
    out = _statement(db_session)
    assert _lines(out, "investing") == [("Equipment", -700.0)]
    assert out["financing"] == []
    assert _note(out) == [("Equipment acquired with Equipment loan", 12500.0)]


def test_an_opening_balance_and_another_period_are_not_listed(
    client, db_session, chart
):
    _post(
        db_session,
        DAY,
        "opening_balance",
        (chart["equipment"], "9000", "0"),
        (chart["loan"], "0", "9000"),
    )
    _post(
        db_session,
        date(2026, 11, 30),
        "journal",
        (chart["equipment"], "1000", "0"),
        (chart["loan"], "0", "1000"),
    )
    out = _statement(db_session)
    assert out["noncash"] == [] and out["investing"] == [] and out["financing"] == []


def test_the_report_answers_with_the_note(client, db_session, chart):
    _post(
        db_session,
        DAY,
        "journal",
        (chart["equipment"], "10000", "0"),
        (chart["loan"], "0", "10000"),
    )
    db_session.commit()
    r = client.get("/api/reports/cash-flow?start_date=2026-12-01&end_date=2026-12-31")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["total_investing"] == 0 and body["total_financing"] == 0
    assert [n["account_name"] for n in body["noncash"]] == [
        "Equipment acquired with Equipment loan"
    ]
    assert body["total_noncash"] == 10000.0
