"""Legacy vendor payments, credit-card exclusions and year-specific screens."""

from decimal import Decimal
import json

import pytest

from app.models.bills import BillPayment
from app.models.transactions import Transaction, TransactionLine
from app.services import form_1099
from app.services.settings_service import set_setting
from tests.test_static_review_284_287 import _bill, _vendor


def _nec(client, name="Contractor", **extra):
    return _vendor(client, name, is_1099_vendor=True, vendor_1099_type="NEC", **extra)[
        "id"
    ]


def _send(client, vendor, amount, day="2026-05-01", **extra):
    r = client.post(
        "/api/bill-payments",
        json=dict(vendor_id=vendor, date=day, amount=amount, **extra),
    )
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _expense(
    client, accounts, vendor, amount, bank="1000", debit="6000", day="2026-06-01"
):
    r = client.post(
        "/api/expenses",
        json=dict(
            vendor_id=vendor,
            payee="Literal description",
            date=day,
            amount=amount,
            expense_account_id=accounts[debit].id,
            paid_from_account_id=accounts[bank].id,
        ),
    )
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _reports(client, year=2026):
    summary = client.get(f"/api/reports/1099-summary?year={year}")
    forms = client.get(f"/api/tax-forms/1099?year={year}")
    assert summary.status_code == forms.status_code == 200
    items, nec = summary.json(), forms.json()
    assert items["threshold"] == nec["threshold"]
    assert items["vendors_above_threshold"] == nec["transmittal"]["form_count"]
    for vendor in nec["vendors"]:
        row = next(i for i in items["items"] if i["vendor_id"] == vendor["vendor_id"])
        assert row["above_threshold"] == vendor["reportable"]
        assert row["combined_paid"] == vendor["combined_paid"]
        assert row["total_paid"] == vendor["total_paid"]
    return items, nec


def test_partial_allocations_expenses_card_and_void(client, seed_accounts):
    vendor = _nec(client)
    bill = _bill(client, vendor, 1000, "2026-05-01", seed_accounts)
    _send(
        client,
        vendor,
        1400,
        method="credit_card",
        allocations=[dict(bill_id=bill["id"], amount=1000)],
    )
    _send(
        client,
        vendor,
        3100,
        method="check",
        pay_from_account_id=seed_accounts["2100"].id,
    )
    _expense(client, seed_accounts, vendor, 575, bank="1010")
    _expense(client, seed_accounts, vendor, 500, bank="2100")
    _expense(client, seed_accounts, vendor, 900, debit="1500")
    _expense(client, seed_accounts, None, 5000)
    _expense(client, seed_accounts, vendor, 3100, day="2025-12-31")
    _expense(client, seed_accounts, vendor, 3200, day="2027-01-01")
    s, nec = _reports(client)
    assert s["total"] == 1975 and nec["transmittal"]["total_amount"] == 0
    cash = _expense(client, seed_accounts, vendor, 25, debit="5000")
    assert _reports(client)[1]["transmittal"]["total_amount"] == 2000
    assert client.post(f"/api/expenses/{cash}/void").status_code == 200
    paid = _send(client, vendor, 50)
    assert _reports(client)[1]["transmittal"]["total_amount"] == 2025
    assert client.post(f"/api/bill-payments/{paid}/void").status_code == 200
    assert _reports(client)[0]["total"] == 1975


@pytest.mark.parametrize("year,limit", [(2025, 600), (2026, 2000), (2027, 2100)])
def test_boundaries_and_box_labels(client, seed_accounts, year, limit, monkeypatch):
    vendor = _nec(client)
    _send(client, vendor, str(Decimal(limit) - Decimal("0.01")), f"{year}-01-01")
    s, nec = _reports(client, year)
    assert s["threshold"] == limit and not nec["vendors"][0]["reportable"]
    _send(client, vendor, "0.01", f"{year}-12-31")
    s, nec = _reports(client, year)
    assert nec["transmittal"]["form_count"] == 1
    assert nec["transmittal"]["total_amount"] == limit and s["vendors_missing_w9"] == 1
    monkeypatch.setattr(form_1099, "render_pdf", lambda html, **kw: html.encode())
    for path in (f"1099/{vendor}", "1096"):
        html = client.get(f"/api/tax-forms/{path}/pdf?year={year}").text
        assert f"${limit:,.2f}" in html and "worksheet" in html
        assert ("Box 1a" if year > 2025 else "Box 1 ") in html


def test_no_stale_threshold_for_later_years(client, seed_accounts, monkeypatch):
    vendor = _nec(client)
    _send(client, vendor, 4000, "2028-04-01")
    s, nec = _reports(client, 2028)
    assert s["threshold"] is None and s["total"] == 4000
    assert s["items"][0]["above_threshold"] is None
    assert nec["transmittal"]["form_count"] is None
    assert nec["transmittal"]["total_amount"] is None
    monkeypatch.setattr(form_1099, "render_pdf", lambda html, **kw: html.encode())
    html = client.get("/api/tax-forms/1096/pdf?year=2028").text
    assert "no transmittal totals" in html and "$0.00" not in html
    for path in ("reports/1099-summary", "tax-forms/1099", "tax-forms/1096/pdf"):
        assert client.get(f"/api/{path}?year=10000").status_code == 422


def test_only_complete_matching_nec_ids_share_a_screen(
    client, seed_accounts, monkeypatch
):
    # Generated fixture strings carry no actual taxpayer data.
    digits = "00000" + "1357"
    formatted = digits[:2] + "-" + digits[2:]
    a = _nec(client, "Supplier", tax_id=formatted)
    b = _nec(client, "Second record", tax_id=digits)
    c = _nec(client, "Unpaid", tax_id=digits)
    misc = _vendor(
        client,
        "Other form",
        is_1099_vendor=True,
        vendor_1099_type="MISC",
        tax_id=digits,
    )["id"]
    for ident, amount in ((a, 900), (b, 1100), (misc, 3000)):
        _send(client, ident, amount)
    s, nec = _reports(client)
    assert s["total"] == 5000 and s["vendors_above_threshold"] == 2
    assert (
        next(i for i in s["items"] if i["vendor_id"] == misc)["above_threshold"] is None
    )
    rows = {v["vendor_id"]: v for v in nec["vendors"]}
    assert rows[a]["threshold_records"] == 2
    assert rows[a]["combined_paid"] == rows[b]["combined_paid"] == 2000
    assert not rows[c]["reportable"] and misc not in rows
    assert rows[a]["total_paid"] == 900 and rows[b]["total_paid"] == 1100
    assert nec["transmittal"]["total_amount"] == 2000
    for secret in (digits, formatted):
        assert secret not in json.dumps((s, nec))
    assert rows[a]["tax_id"] == "*****1357"
    monkeypatch.setattr(form_1099, "render_pdf", lambda html, **kw: html.encode())
    individual = client.get(f"/api/tax-forms/1099/{a}/pdf?year=2026").text
    assert "2 vendor records" in individual and "$900.00" in individual
    assert formatted in individual and digits not in individual


@pytest.mark.parametrize(
    "left,right",
    [
        (None, None),
        ("000000000", "000000000"),
        ("****1357", "****1357"),
        ("000001357", "000011357"),
        ("000-00-" + "1357", "00-" + "0001357"),
        ("pending 000001357", "000001357"),
    ],
)
def test_missing_masked_or_conflicting_identifiers_never_link(
    client, seed_accounts, left, right
):
    _send(client, _nec(client, "First", tax_id=left), 1200)
    _send(client, _nec(client, "Second", tax_id=right), 1200)
    s, nec = _reports(client)
    assert all(v["threshold_records"] == 1 for v in nec["vendors"])
    assert s["total"] == 2400 and s["vendors_above_threshold"] == 0


def test_foreign_payments_are_converted_once_at_each_booked_rate(client, seed_accounts):
    vendor = _nec(client)
    _send(client, vendor, 800, currency="EUR", exchange_rate="1.25")
    _send(client, vendor, 850, currency="EUR", exchange_rate="1.20")
    s, nec = _reports(client)
    assert s["currency"] == "USD" and s["total"] == 2020
    assert nec["transmittal"]["total_amount"] == 2020


@pytest.mark.parametrize(
    "amount,extra",
    [(1100, dict(currency="EUR", exchange_rate="1.818177273")), ("1999.995", {})],
)
def test_cents_at_screen_follow_actual_bank_credit(
    client, db_session, seed_accounts, amount, extra
):
    key = _send(client, _nec(client), amount, **extra)
    payment = db_session.get(BillPayment, key)
    bank = (
        db_session.query(TransactionLine)
        .filter_by(
            transaction_id=payment.transaction_id, account_id=seed_accounts["1000"].id
        )
        .one()
    )
    assert bank.credit == Decimal("2000.00")
    summary, nec = _reports(client)
    assert summary["total"] == nec["transmittal"]["total_amount"] == 2000
    assert nec["vendors"][0]["reportable"] is True


def test_split_bank_credits_count_once_and_exclude_realized_gain(
    client, db_session, seed_accounts
):
    vendor = _nec(client)
    bill = client.post(
        "/api/bills",
        json=dict(
            vendor_id=vendor,
            date="2026-04-01",
            currency="EUR",
            exchange_rate="1.20",
            lines=[dict(account_id=seed_accounts["6000"].id, quantity=1, rate="100")],
        ),
    )
    assert bill.status_code == 201, bill.text
    savings = seed_accounts["1010"].id
    key = _send(
        client,
        vendor,
        100,
        currency="EUR",
        exchange_rate="1.05",
        pay_from_account_id=savings,
        allocations=[dict(bill_id=bill.json()["id"], amount=100)],
    )
    tid = db_session.get(BillPayment, key).transaction_id
    lines = db_session.query(TransactionLine).filter_by(transaction_id=tid)
    assert sorted(row.credit for row in lines if row.credit) == [15, 105]
    lines.filter_by(account_id=savings).one().credit = Decimal("64.27")
    db_session.add(
        TransactionLine(transaction_id=tid, account_id=savings, credit=Decimal("40.73"))
    )
    db_session.commit()
    assert _reports(client)[0]["total"] == 105


@pytest.mark.parametrize(
    "fault", ["wrong_account", "multiple", "missing", "amount", "source"]
)
def test_unknown_and_conflicting_payment_credits_require_review(
    client, db_session, seed_accounts, fault
):
    key = _send(client, _nec(client), 2000)
    payment = db_session.get(BillPayment, key)
    tid = payment.transaction_id
    bank = (
        db_session.query(TransactionLine)
        .filter_by(transaction_id=tid, account_id=seed_accounts["1000"].id)
        .one()
    )
    if fault == "wrong_account":
        payment.pay_from_account_id = seed_accounts["1010"].id
    elif fault == "multiple":
        bank.credit -= 75
        db_session.add(
            TransactionLine(
                transaction_id=tid, account_id=seed_accounts["1010"].id, credit=75
            )
        )
    elif fault == "missing":
        bank.account_id = seed_accounts["1500"].id
    elif fault == "amount":
        payment.amount = Decimal("1000")
    else:
        db_session.get(Transaction, tid).source_id = key + 1
    db_session.commit()
    for endpoint in ("reports/1099-summary", "tax-forms/1099", "tax-forms/1096/pdf"):
        response = client.get(f"/api/{endpoint}?year=2026")
        assert response.status_code == 422
        assert (
            f"funding account and journal for bill payment {key}"
            in response.json()["detail"]
        )


def test_older_unlinked_payments_retain_currency_and_card_rules(
    client, db_session, seed_accounts
):
    vendor = _nec(client)
    for extra in (
        {},
        dict(currency="EUR", exchange_rate="1.25"),
        dict(pay_from_account_id=seed_accounts["2100"].id),
    ):
        key = _send(client, vendor, 100, **extra)
        payment = db_session.get(BillPayment, key)
        payment.transaction_id = None
        if not extra:
            payment.exchange_rate = payment.currency = None
        db_session.commit()
    assert _reports(client)[0]["total"] == 225


def test_missing_foreign_rate_is_not_silently_assumed(
    client, db_session, seed_accounts
):
    vendor = _nec(client)
    payment = _send(client, vendor, 1600, currency="EUR", exchange_rate="1.20")
    db_session.get(BillPayment, payment).exchange_rate = None
    db_session.commit()
    for path in ("reports/1099-summary", "tax-forms/1099", "tax-forms/1096/pdf"):
        response = client.get(f"/api/{path}?year=2026")
        assert response.status_code == 422
        assert f"exchange rate on bill payment {payment}" in response.json()["detail"]


def test_non_usd_books_do_not_apply_usd_screen(
    client, db_session, seed_accounts, monkeypatch
):
    set_setting(db_session, "home_currency", "CAD")
    db_session.commit()
    vendor = _nec(client)
    _send(client, vendor, 2500)
    s, nec = _reports(client)
    assert s["total"] == 2500 and s["currency"] == "CAD"
    assert s["threshold"] is None and s["vendors_missing_w9"] is None
    assert nec["vendors"][0]["reportable"] is None
    assert nec["transmittal"]["total_amount"] is None
    monkeypatch.setattr(form_1099, "render_pdf", lambda html, **kw: html.encode())
    html = client.get(f"/api/tax-forms/1099/{vendor}/pdf?year=2026").text
    assert "CAD 2,500.00" in html and "No automatic comparison" in html
