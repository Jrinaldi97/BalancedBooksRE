"""Synthetic cross-checks for document voids and live exports (#448, #661, #1711)."""

import csv
from datetime import date
from decimal import Decimal
from io import StringIO

import pytest

from app.models.bills import BillPayment
from app.models.payments import Payment
from app.models.transactions import Transaction
from app.portfolio import models as m
from app.portfolio.payees import register
from app.portfolio.service import Problem, balance
from app.services import csv_export, iif_export
from app.services.accounting import create_journal_entry, reversing_lines
from app.services.bank_matching import candidate_lines
from app.services.voids import voided_transaction_ids
from tests.test_balancedbooks_portfolio import portfolio as _portfolio, run
from tests.test_bank_register_refs import paid_bill as _paid_bill
from tests.test_portfolio_payees import assign, create
from tests.test_portfolio_review_workspace import movement

DAY = date(2026, 2, 10)
portfolio = _portfolio
paid_bill = _paid_bill


def deposit(client, bank, ref, day=DAY):
    response = client.post(
        "/api/deposits",
        json={
            "deposit_to_account_id": bank,
            "date": day.isoformat(),
            "total": 50,
            "reference": ref,
        },
    )
    assert response.status_code == 200, response.text
    return response.json()["transaction_id"]


def test_void_is_kept_in_history_but_not_in_deposit_exports(
    client, db_session, seed_accounts
):
    bank = seed_accounts["1000"].id
    keep = deposit(client, bank, "LIVE")
    gone = deposit(client, bank, "CANCELLED")
    deposit(client, bank, "LATER", date(2026, 2, 11))
    assert "CANCELLED" in iif_export.export_all(db_session)
    assert client.post(f"/api/journal/{gone}/void").status_code == 400
    assert client.post(f"/api/deposits/{gone}/void").status_code == 200
    assert client.post(f"/api/journal/{gone}/void").status_code == 400
    db_session.expire_all()
    assert voided_transaction_ids(db_session, [keep, gone]) == {gone}
    assert voided_transaction_ids(db_session, range(1, gone + 40000)) == {gone}
    assert db_session.query(Transaction).filter_by(source_type="deposit").count() == 3
    assert (
        db_session.query(Transaction).filter_by(source_type="deposit_void").count() == 1
    )
    text = csv_export.export_deposits(db_session, DAY, DAY)
    [row] = csv.DictReader(StringIO(text))
    assert row["Reference"] == "LIVE" and Decimal(row["Amount"]) == 50
    text = iif_export.export_deposits(db_session, DAY, DAY)
    assert "LIVE" in text and "CANCELLED" not in text and "LATER" not in text
    all_entries = iif_export.export_all(db_session)
    assert "CANCELLED" not in all_entries and "LATER" in all_entries


def test_payment_void_cannot_claim_an_unrelated_deposit_with_the_same_id(
    client, db_session, seed_accounts, seed_customer
):
    bank = seed_accounts["1000"].id
    # A payment document and a distinct live journal with the same ID.
    doc_id = deposit(client, bank, "KEEP")
    class_id = client.post("/api/classes", json={"name": "Machine shop"}).json()["id"]
    posting = create_journal_entry(
        db_session,
        DAY,
        "Receipt",
        [
            {"account_id": bank, "debit": 50},
            {"account_id": seed_accounts["1100"].id, "credit": 50},
        ],
        source_type="payment",
        source_id=doc_id,
        class_id=class_id,
    )
    posting_id = posting.id
    assert posting_id != doc_id
    db_session.add(
        Payment(
            id=doc_id,
            customer_id=seed_customer.id,
            amount=50,
            date=DAY,
            deposit_to_account_id=bank,
            transaction_id=posting_id,
        )
    )
    db_session.commit()
    assert client.post(f"/api/journal/{posting_id}/void").status_code == 400
    assert client.post(f"/api/payments/{doc_id}/void").status_code == 200
    assert client.post(f"/api/journal/{posting_id}/void").status_code == 400
    db_session.expire_all()
    assert voided_transaction_ids(db_session, [doc_id, posting_id]) == {posting_id}
    assert client.get(f"/api/journal/{posting_id}").json()["voided"]
    assert not client.get(f"/api/journal/{doc_id}").json()["voided"]
    reversal = db_session.query(Transaction).filter_by(source_type="payment_void").one()
    assert {line.class_id for line in reversal.lines} == {class_id}
    [match] = candidate_lines(db_session, bank, Decimal("50"), DAY)
    assert match["transaction_id"] == doc_id
    assert candidate_lines(db_session, bank, Decimal("-50"), DAY) == []
    assert "KEEP" in csv_export.export_deposits(db_session)
    assert "KEEP" in iif_export.export_deposits(db_session)


def test_preexisting_manual_reversal_cannot_be_applied_voided_or_exported_again(
    client, db_session, seed_accounts, seed_customer, paid_bill
):
    response = client.post(
        "/api/payments",
        json={
            "customer_id": seed_customer.id,
            "date": DAY.isoformat(),
            "deposit_to_account_id": seed_accounts["1000"].id,
            "amount": 75,
            "reference": "LEGACY",
            "allocations": [],
        },
    )
    assert response.status_code == 201, response.text
    payment_id = response.json()["id"]
    assert "LEGACY" in iif_export.export_payments(db_session)
    # Simulate a journal reversal made by an earlier version. No document
    # flags were changed, but the accounting entries have already netted.
    for p in (
        db_session.get(Payment, payment_id),
        db_session.get(BillPayment, paid_bill["id"]),
    ):
        txn = p.transaction
        create_journal_entry(
            db_session,
            txn.date,
            "Historical reversal",
            reversing_lines(txn.lines),
            source_type="manual_void",
            source_id=txn.id,
        )
    db_session.commit()
    count = db_session.query(Transaction).count()
    for path in (f"payments/{payment_id}", f"bill-payments/{paid_bill['id']}"):
        r = client.post(f"/api/{path}/void")
        assert r.status_code == 400 and "already voided" in r.json()["detail"]
    apply = client.post(
        f"/api/payments/{payment_id}/apply",
        json={"allocations": [{"invoice_id": 1, "amount": 5}]},
    )
    assert apply.status_code == 400 and "nothing to apply" in apply.json()["detail"]
    assert "LEGACY" not in iif_export.export_payments(db_session)
    assert db_session.query(Transaction).count() == count


def test_void_of_document_without_a_posting_cannot_hide_other_exports(
    client, db_session, seed_accounts, seed_customer
):
    bank = seed_accounts["1000"].id
    live = deposit(client, bank, "ACTIVE")
    # Some imported documents carry only a balance, with no local posting.
    db_session.add(
        Payment(
            id=live,
            customer_id=seed_customer.id,
            date=DAY,
            amount=25,
            transaction_id=None,
            is_voided=True,
        )
    )
    db_session.add(Transaction(date=DAY, source_type="payment_void", source_id=live))
    db_session.commit()
    assert voided_transaction_ids(db_session, [live]) == set()
    assert "ACTIVE" in iif_export.export_deposits(db_session)


def test_same_day_receipts_use_their_own_allocated_bank_account(
    client, db_session, seed_accounts, seed_customer
):
    expected = {}
    for number in ("1000", "1200"):
        account = seed_accounts[number]
        response = client.post(
            "/api/sales-receipts",
            json={
                "customer_id": seed_customer.id,
                "date": DAY.isoformat(),
                "deposit_to_account_id": account.id,
                "lines": [{"description": "Service", "quantity": 1, "rate": "50.00"}],
            },
        )
        assert response.status_code == 201, response.text
        expected[response.json()["invoice"]["invoice_number"]] = account.name
    rows = csv.reader(StringIO(iif_export.export_all(db_session)), delimiter="\t")
    assert {r[6]: r[3] for r in rows if r[:2] == ["TRNS", "CASH SALE"]} == expected


def test_native_correction_keeps_the_statement_link_and_payee_once(portfolio):
    """Native equivalent of #1709 uses linked corrections instead of replacing cash."""
    db, _, bank, expense, _ = portfolio
    oid, review = movement(db, bank, -5100)
    pid = create(db)
    run(db, "assign_payee", **assign(db, oid, pid))
    receipt = db.get(m.BankObservation, oid)
    original = receipt.event_id
    before = register(db, observation_id=oid)["transactions"]
    correction = run(
        db,
        "correct_suspense",
        review_id=review.id,
        account_id=expense,
        date="2026-03-02",
        evidence="Supplier invoice",
    )
    db.expire_all()
    assert db.get(m.Event, correction["event_id"]).corrects_id == original
    assert receipt.event_id == original and receipt.status == "posted"
    assert register(db, observation_id=oid)["transactions"] == before
    assert register(db, payee_id=pid, counts_only=True)["observations"] == 1
    with pytest.raises(Problem, match="already posted"):
        run(db, "post_bank", observation_id=oid, rationale="Duplicate attempt")
    assert balance(db, bank) == 94900 and balance(db, expense) == 5100
