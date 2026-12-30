"""Offline regressions for SlowBooks #1906 and 2.34.2 payment checks.

Test clients use the suite's temporary database. Stripe verifies synthetic
events locally. Provider lookups and PayPal's verifier use test doubles.
"""

from datetime import date
from decimal import Decimal
import hashlib
import hmac
import json
import secrets
import time
from types import SimpleNamespace

import pytest
import stripe

from app.models.bills import BillPayment, BillPaymentAllocation
from app.models.invoices import Invoice, InvoiceStatus
from app.models.payments import Payment, PaymentAllocation
from app.models.transactions import Transaction
from app.services.payments import get_provider, paypal, square
from app.services.settings_service import set_setting


@pytest.mark.parametrize("explicit", [False, True])
def test_bill_requires_an_active_pay_from_account(
    client, db_session, seed_accounts, explicit
):
    vendor = client.post("/api/vendors", json={"name": "Supply Store"}).json()["id"]
    bill = client.post(
        "/api/bills",
        json={
            "vendor_id": vendor,
            "date": "2026-12-01",
            "lines": [{"account_id": seed_accounts["6000"].id, "rate": "42.50"}],
        },
    )
    assert bill.status_code == 201, bill.text
    bill = bill.json()
    checking = seed_accounts["1000"]
    checking.is_active = False
    db_session.commit()
    before = db_session.query(Transaction).count()
    data = {
        "date": "2026-12-04",
        "vendor_id": vendor,
        "amount": "42.50",
        "allocations": [{"bill_id": bill["id"], "amount": "42.50"}],
    }
    if explicit:
        data["pay_from_account_id"] = checking.id
    response = client.post("/api/bill-payments", json=data)
    assert response.status_code == 400
    assert "inactive" in response.text and "pay_from_account_id" in response.text
    assert db_session.query(Transaction).count() == before
    assert not db_session.query(BillPayment).count()
    assert not db_session.query(BillPaymentAllocation).count()
    assert client.get(f"/api/bills/{bill['id']}").json()["balance_due"] == "42.50"

    data["pay_from_account_id"] = seed_accounts["1010"].id
    assert client.post("/api/bill-payments", json=data).status_code == 201
    db_session.expire_all()
    assert checking.balance == 0
    assert seed_accounts["1010"].balance == Decimal("-42.50")


@pytest.mark.parametrize("explicit", [False, True])
def test_charge_requires_an_active_card(client, db_session, seed_accounts, explicit):
    card = seed_accounts["2100"]
    card.is_active = False
    db_session.commit()
    data = {"date": "2026-12-01", "account_id": seed_accounts["6000"].id, "amount": 23}
    if explicit:
        data["card_account_id"] = card.id
    response = client.post("/api/cc-charges", json=data)
    assert response.status_code == 400
    assert "inactive" in response.text and "card_account_id" in response.text
    assert not db_session.query(Transaction).count()
    db_session.refresh(card)
    assert card.balance == 0


@pytest.fixture
def invoices(db_session, seed_accounts, seed_customer):
    rows = []
    for number in ("A", "B"):
        invoice = Invoice(
            invoice_number=number,
            customer_id=seed_customer.id,
            date=date(2026, 12, 1),
            status=InvoiceStatus.SENT,
            subtotal=Decimal("100"),
            total=Decimal("100"),
            balance_due=Decimal("100"),
            checkout_provider="stripe",
            checkout_external_id=f"checkout-{number}",
        )
        db_session.add(invoice)
        rows.append(invoice)
    db_session.commit()
    return rows


@pytest.fixture
def webhook_secret(db_session):
    secret = secrets.token_urlsafe(24)
    set_setting(db_session, "stripe_webhook_secret", secret)
    set_setting(db_session, "stripe_secret_key", secrets.token_urlsafe(24))
    set_setting(db_session, "stripe_enabled", "true")
    db_session.commit()
    return secret


def _session(inv, **changes):
    return {
        "object": "checkout.session",
        "id": inv.checkout_external_id,
        "currency": "usd",
        "amount_total": 1234,
        "payment_status": "paid",
        "metadata": {"invoice_id": str(inv.id), "payment_token": inv.payment_token},
        **changes,
    }


def _deliver(client, secret, session):
    body = json.dumps(
        {
            "object": "event",
            "type": "checkout.session.completed",
            "data": {"object": session},
        }
    ).encode()
    now = str(int(time.time()))
    signature = hmac.new(secret.encode(), now.encode() + b"." + body, hashlib.sha256)
    return client.post(
        "/api/stripe/webhook",
        content=body,
        headers={"stripe-signature": f"t={now},v1={signature.hexdigest()}"},
    )


def _unchanged(db, invoices):
    db.expire_all()
    assert [invoice.balance_due for invoice in invoices] == [100, 100]
    assert all(invoice.status == InvoiceStatus.SENT for invoice in invoices)
    for model in (Payment, PaymentAllocation, Transaction):
        assert not db.query(model).count()


@pytest.mark.parametrize("which", ["stored", "mirror", "earlier"])
def test_matched_stripe_checkout_records_once(
    unauthed_client, db_session, invoices, webhook_secret, which
):
    invoice, other = invoices
    session = _session(invoice)
    if which == "mirror":
        invoice.stripe_checkout_session_id = session["id"]
        invoice.checkout_provider = invoice.checkout_external_id = None
        session["metadata"].pop("payment_token")
    if which == "earlier":
        invoice.checkout_external_id = "second-tab"
    db_session.commit()
    for status in ("payment_recorded", "already_processed"):
        result = _deliver(unauthed_client, webhook_secret, session)
        assert result.status_code == 200
        assert result.json() == {"status": status}
    db_session.expire_all()
    assert invoice.balance_due == Decimal("87.66") and other.balance_due == 100
    payment = db_session.query(Payment).one()
    assert payment.reference == session["id"]
    assert payment.allocations[0].invoice_id == invoice.id
    journal = db_session.query(Transaction).one()
    assert payment.transaction_id == journal.id
    assert sum(line.credit for line in journal.lines) == Decimal("12.34")
    assert sum(line.debit for line in journal.lines) == Decimal("12.34")


def test_stripe_event_requires_checkout_and_consistent_metadata(
    unauthed_client, db_session, invoices, webhook_secret
):
    invoice, other = invoices
    session = _session(invoice)
    for changes in (
        {"currency": "cad"},
        {"currency": None},
        {"payment_status": "unpaid"},
        {"amount_total": 0},
        {"amount_total": -1},
        {"amount_total": True},
        {"amount_total": 1.5},
        {"id": ""},
        {"id": "x" * 101},
        {"metadata": None},
        {"metadata": {"invoice_id": "other"}},
        {"metadata": {"invoice_id": str(2**64)}},
        {
            "metadata": {
                "invoice_id": str(invoice.id),
                "payment_token": other.payment_token,
            }
        },
        {"id": other.checkout_external_id},
        {"id": "elsewhere", "metadata": {"invoice_id": str(invoice.id)}},
        {
            "id": "elsewhere",
            "metadata": {
                "invoice_id": str(invoice.id),
                "payment_token": other.payment_token,
            },
        },
    ):
        response = _deliver(unauthed_client, webhook_secret, session | changes)
        assert response.status_code == 200, changes
        assert response.json() == {"status": "ignored"}, changes
    assert _deliver(unauthed_client, "wrong", session).status_code == 400
    other.checkout_external_id = invoice.checkout_external_id
    db_session.commit()
    assert (
        _deliver(unauthed_client, webhook_secret, session).json()["status"] == "ignored"
    )
    _unchanged(db_session, invoices)


def test_stripe_poll_and_public_return_use_requested_invoice_only(
    client, db_session, invoices, webhook_secret, monkeypatch
):
    invoice, other = invoices
    url = f"/api/payments/stripe/check-status/{invoice.id}"
    page = f"/pay/{invoice.payment_token}?status=success&provider=stripe"
    for result in (
        _session(invoice, metadata={"invoice_id": str(other.id)}),
        _session(invoice, id=other.checkout_external_id),
        _session(invoice, currency="eur"),
        _session(invoice, payment_status="unpaid"),
    ):
        monkeypatch.setattr(
            stripe.checkout.Session, "retrieve", lambda *a, **kw: result
        )
        assert client.post(url).json()["status"] in ("ignored", "not_paid")
        assert "being confirmed" in client.get(page).text
    _unchanged(db_session, invoices)
    result = _session(invoice)
    assert "Payment received" in client.get(page).text
    assert client.post(url).json()["status"] == "already_processed"
    assert db_session.query(Payment).count() == 1


@pytest.mark.parametrize(
    "path", ["/api/stripe/webhook", "/api/payments/stripe/webhook"]
)
def test_body_cap_precedes_verification(unauthed_client, monkeypatch, path):
    seen = []

    def verify(body, headers, settings):
        seen.append(len(body))

    monkeypatch.setattr(get_provider("stripe"), "verify_webhook", verify)
    chunk = b" " * (512 * 1024)
    assert (
        unauthed_client.post(path, content=iter([chunk, chunk, b"!"])).status_code
        == 413
    )
    assert not seen
    assert unauthed_client.post(path, content=chunk + chunk).status_code == 200
    assert seen == [1024 * 1024]


def test_stripe_sdk_requests_keep_their_own_key(monkeypatch, invoices):
    invoice = invoices[0]
    seen = []
    original = stripe.api_key
    session = _session(invoice)

    def create(**options):
        seen.append(options.get("api_key"))
        return SimpleNamespace(id=session["id"], url="https://example.invalid/")

    def retrieve(external_id, **options):
        seen.append(options.get("api_key"))
        return session

    monkeypatch.setattr(stripe.checkout.Session, "create", create)
    monkeypatch.setattr(stripe.checkout.Session, "retrieve", retrieve)
    provider = get_provider("stripe")
    for key in ("first", "second"):
        settings = {"stripe_secret_key": key}
        checkout = provider.create_checkout(
            invoice, settings, "https://example.invalid"
        )
        assert provider.poll_status(checkout.external_id, settings).status == "paid"
        assert stripe.api_key == original
    assert seen == ["first", "first", "second", "second"]


def _reply(data):
    return SimpleNamespace(status_code=200, json=lambda: data)


def test_paypal_tokens_isolated_by_environment_and_secret(monkeypatch):
    monkeypatch.setattr(paypal, "_token_cache", {})
    answers = iter(["one", "two", "three"])
    monkeypatch.setattr(
        paypal._http,
        "send",
        lambda req: _reply({"access_token": next(answers), "expires_in": 3600}),
    )
    provider = get_provider("paypal")
    settings = {"paypal_client_id": "client", "paypal_client_secret": "first"}
    assert provider._access_token(settings) == "one"
    assert provider._access_token(settings) == "one"
    assert provider._access_token(settings | {"paypal_environment": "live"}) == "two"
    assert (
        provider._access_token(settings | {"paypal_client_secret": "second"}) == "three"
    )


def test_paypal_captures_match_order_and_invoice(
    unauthed_client, db_session, invoices, monkeypatch
):
    invoice, other = invoices
    invoice.checkout_provider = "paypal"
    for key in ("paypal_client_id", "paypal_client_secret", "paypal_webhook_id"):
        set_setting(db_session, key, secrets.token_hex(8))
    db_session.commit()
    provider = get_provider("paypal")
    monkeypatch.setattr(provider, "_access_token", lambda settings: "test-token")
    monkeypatch.setattr(
        paypal._http, "send", lambda req: _reply({"verification_status": "SUCCESS"})
    )
    capture = {
        "status": "COMPLETED",
        "amount": {"value": "12.34", "currency_code": "USD"},
        "custom_id": str(invoice.id),
        "supplementary_data": {
            "related_ids": {"order_id": invoice.checkout_external_id}
        },
    }

    def deliver(**changes):
        return unauthed_client.post(
            "/api/payments/paypal/webhook",
            json={
                "event_type": "PAYMENT.CAPTURE.COMPLETED",
                "resource": capture | changes,
            },
        ).json()["status"]

    for changes in (
        {"custom_id": str(other.id)},
        {"custom_id": "unrelated"},
        {
            "supplementary_data": {
                "related_ids": {"order_id": other.checkout_external_id}
            }
        },
        {"status": "PENDING"},
        {"amount": {"value": "12.34", "currency_code": "EUR"}},
        {"amount": {"value": "NaN", "currency_code": "USD"}},
        {"amount": {"value": "0.001", "currency_code": "USD"}},
    ):
        assert deliver(**changes) == "ignored"
    _unchanged(db_session, invoices)
    assert deliver() == "payment_recorded"
    assert db_session.query(Payment).one().allocations[0].invoice_id == invoice.id


@pytest.mark.parametrize("provider", ["paypal", "square"])
def test_external_orders_must_be_dollar_captures_for_this_order(monkeypatch, provider):
    service = get_provider(provider)
    if provider == "paypal":
        monkeypatch.setattr(service, "_access_token", lambda settings: "test-token")
    settings = {"square_access_token": "test-token"}
    for number, currency, expected in (
        ("other", "USD", "unknown"),
        ("order", "EUR", "unknown"),
        ("order", "USD", "paid"),
    ):
        if provider == "paypal":
            reply = {
                "id": number,
                "status": "COMPLETED",
                "purchase_units": [
                    {"amount": {"currency_code": currency, "value": "12.34"}}
                ],
            }
        else:
            reply = {
                "order": {
                    "id": number,
                    "state": "COMPLETED",
                    "total_money": {"currency": currency, "amount": 1234},
                }
            }
        monkeypatch.setattr(paypal._http, "send", lambda req: _reply(reply))
        result = service.poll_status("order", settings)
        assert result.status == expected
        assert result.amount == (Decimal("12.34") if expected == "paid" else None)


def test_square_rejects_another_providers_order_and_currency(
    unauthed_client, db_session, invoices
):
    key = secrets.token_hex(16)
    path = "/api/payments/square/webhook"
    url = "https://example.invalid" + path
    set_setting(db_session, "square_webhook_signature_key", key)
    set_setting(db_session, "square_notification_url", url)
    db_session.commit()
    for currency in ("USD", "EUR"):
        payment = {
            "status": "COMPLETED",
            "order_id": invoices[0].checkout_external_id,
            "amount_money": {"amount": 1234, "currency": currency},
        }
        body = json.dumps(
            {"type": "payment.updated", "data": {"object": {"payment": payment}}}
        ).encode()
        signature = square.webhook_signature(key, url, body)
        response = unauthed_client.post(
            path, content=body, headers={"x-square-hmacsha256-signature": signature}
        )
        assert response.json() == {"status": "ignored"}
    _unchanged(db_session, invoices)


def test_paypal_checks_approved_unit_before_capture(monkeypatch):
    provider = get_provider("paypal")
    monkeypatch.setattr(provider, "_access_token", lambda settings: "test-token")
    unit = {"custom_id": "42", "amount": {"value": "12.34", "currency_code": "USD"}}

    def read_only(request):
        assert request["method"] == "GET"
        return _reply(
            {"id": "order", "status": "APPROVED", "purchase_units": [unit | changes]}
        )

    monkeypatch.setattr(paypal._http, "send", read_only)
    for changes in (
        {"custom_id": "43"},
        {"custom_id": "not-an-id"},
        {"amount": {"value": "12.34", "currency_code": "EUR"}},
    ):
        result = provider.poll_for_invoice("order", {}, 42)
        assert result.status == "unknown" and result.amount is None


def test_paypal_pending_capture_never_uses_order_total(monkeypatch):
    provider = get_provider("paypal")
    monkeypatch.setattr(provider, "_access_token", lambda settings: "test-token")
    usd = {"value": "12.34", "currency_code": "USD"}
    order = {
        "id": "order",
        "status": "COMPLETED",
        "purchase_units": [{"custom_id": "42", "amount": usd}],
    }
    monkeypatch.setattr(paypal._http, "send", lambda req: _reply(order))
    for capture in (
        {"status": "PENDING", "amount": usd},
        {"status": "COMPLETED", "amount": {"value": "12.34", "currency_code": "EUR"}},
    ):
        order["purchase_units"][0]["payments"] = {"captures": [capture]}
        result = provider.poll_for_invoice("order", {}, 42)
        assert result.status == "unknown" and result.amount is None


def test_payment_reference_on_another_invoice_is_not_a_confirmation(
    client, db_session, invoices, webhook_secret, monkeypatch
):
    invoice, other = invoices
    session = _session(invoice)
    payment = Payment(
        date=date(2026, 12, 2),
        customer_id=other.customer_id,
        amount=Decimal("12.34"),
        reference=session["id"],
        method="stripe",
    )
    payment.allocations.append(
        PaymentAllocation(invoice_id=other.id, amount=payment.amount)
    )
    db_session.add(payment)
    db_session.commit()
    monkeypatch.setattr(stripe.checkout.Session, "retrieve", lambda *a, **kw: session)
    assert _deliver(client, webhook_secret, session).json() == {"status": "ignored"}
    page = client.get(f"/pay/{invoice.payment_token}?status=success&provider=stripe")
    assert "Payment received" not in page.text and "being confirmed" in page.text
    db_session.refresh(invoice)
    assert db_session.query(Payment).count() == 1 and invoice.balance_due == 100
    assert not db_session.query(Transaction).count()


def test_currency_change_blocks_checkout_and_notices(
    client, db_session, invoices, webhook_secret, monkeypatch
):
    invoice = invoices[0]
    set_setting(db_session, "home_currency", "CAD")
    db_session.commit()
    monkeypatch.setattr(
        stripe.checkout.Session,
        "create",
        lambda **kw: pytest.fail("unexpected checkout"),
    )
    monkeypatch.setattr(
        stripe.checkout.Session,
        "retrieve",
        lambda *a, **kw: pytest.fail("unexpected poll"),
    )
    response = client.post(
        "/api/payments/stripe/create-checkout-session",
        json={"payment_token": invoice.payment_token},
    )
    assert response.status_code == 400 and "USD" in response.text
    assert _deliver(client, webhook_secret, _session(invoice)).json() == {
        "status": "ignored"
    }
    assert (
        client.post(f"/api/payments/stripe/check-status/{invoice.id}").json()["status"]
        == "ignored"
    )
    _unchanged(db_session, invoices)


def test_payment_refreshes_invoice_after_provider_lookup(db_session, invoices):
    """A second session paid it while this one waited for the provider."""
    from app.services.payments import PaymentResult
    from app.services.payments.checkout import record_checkout

    invoice = invoices[0]
    session = _session(invoice)
    result = PaymentResult(
        status="paid",
        external_id=session["id"],
        amount=Decimal("12.34"),
        invoice_id=invoice.id,
        raw=session,
    )
    db_session.query(Invoice).filter_by(id=invoice.id).update(
        {"status": InvoiceStatus.PAID, "balance_due": 0, "amount_paid": 100},
        synchronize_session=False,
    )
    assert invoice.balance_due == 100
    assert (
        record_checkout(db_session, get_provider("stripe"), result)
        == "invoice_already_settled"
    )
    assert invoice.balance_due == 0
    assert not db_session.query(Payment).count()
    assert not db_session.query(Transaction).count()
