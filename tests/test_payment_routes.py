"""Provider payment routes: auth exemptions, provider resolution, and the
public checkout path that was 401ing before the abstraction refactor."""

from datetime import date
from decimal import Decimal
import secrets

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.models.contacts import Customer
from app.models.invoices import Invoice, InvoiceStatus
from app.services import pdf_service
from app.services.payments import CheckoutSession, get_provider
from app.services.settings_service import SECRET_PLACEHOLDER, set_setting
from tests.test_api_tokens import _bearer, _mint
from tests.test_sales_receipts import _post_receipt


@pytest.fixture
def invoice(db_session, seed_accounts):
    customer = Customer(name="Route Test Customer", is_active=True)
    db_session.add(customer)
    db_session.flush()
    inv = Invoice(
        invoice_number="ROUTE-1001",
        customer_id=customer.id,
        date=date(2026, 7, 1),
        status=InvoiceStatus.SENT,
        subtotal=Decimal("100.00"),
        tax_rate=Decimal("0"),
        tax_amount=Decimal("0"),
        total=Decimal("100.00"),
        amount_paid=Decimal("0"),
        balance_due=Decimal("100.00"),
        payment_token="test-token-route-1001",
    )
    db_session.add(inv)
    db_session.commit()
    return inv


def test_public_checkout_not_blocked_by_session_auth(unauthed_client, invoice):
    """The public pay page calls create-checkout-session without a session.

    Before the provider refactor this path 401'd (it was never on the
    auth-exempt list), making the public Pay button unusable. It must get
    past the session middleware; with Stripe unconfigured in tests it then
    400s with a domain error — the point is it is NOT a 401.
    """
    resp = unauthed_client.post(
        "/api/payments/stripe/create-checkout-session",
        json={"payment_token": invoice.payment_token},
    )
    assert resp.status_code != 401
    assert resp.status_code == 400
    assert "not enabled" in resp.json()["detail"].lower()


def test_unknown_provider_is_400_not_500(unauthed_client, invoice):
    resp = unauthed_client.post(
        "/api/payments/nonexistent/create-checkout-session",
        json={"payment_token": invoice.payment_token},
    )
    assert resp.status_code == 400
    assert "unknown payment provider" in resp.json()["detail"].lower()


def test_webhook_is_auth_exempt(unauthed_client):
    """Webhook auth = provider signature; the session middleware must not
    intercept it. Unverifiable payload → 400, never 401."""
    resp = unauthed_client.post("/api/payments/stripe/webhook", content=b"{}")
    assert resp.status_code == 400


def test_legacy_stripe_webhook_alias_still_routed(unauthed_client):
    """Operator webhook configs point at /api/stripe/webhook — the alias
    must keep working (same handler, same 400-on-bad-signature)."""
    resp = unauthed_client.post("/api/stripe/webhook", content=b"{}")
    assert resp.status_code == 400


def test_check_status_requires_session(unauthed_client, invoice):
    """The polling endpoint is operator-facing and must stay session-gated."""
    resp = unauthed_client.post(f"/api/payments/stripe/check-status/{invoice.id}")
    assert resp.status_code == 401


def test_payment_link_requires_session(unauthed_client, invoice):
    resp = unauthed_client.get(f"/api/payments/payment-link/{invoice.id}")
    assert resp.status_code == 401


def test_payment_link_returns_pay_url(client, invoice):
    resp = client.get(f"/api/payments/payment-link/{invoice.id}")
    assert resp.status_code == 200
    assert f"/pay/{invoice.payment_token}" in resp.json()["url"]


def test_public_pay_page_renders_without_auth(unauthed_client, invoice):
    resp = unauthed_client.get(f"/pay/{invoice.payment_token}")
    assert resp.status_code == 200
    assert invoice.invoice_number in resp.text


def test_success_banner_not_shown_on_unverified_return(unauthed_client, invoice):
    """?status=success alone must NOT render 'Payment received' — the
    payment gets verified against the provider first (none configured
    here, so the page shows the pending message instead)."""
    resp = unauthed_client.get(f"/pay/{invoice.payment_token}?status=success")
    assert resp.status_code == 200
    assert "Payment received" not in resp.text
    assert "being confirmed" in resp.text


def test_readonly_cannot_obtain_or_make_a_payment_link(client, db_session, invoice):
    reader = _bearer(_mint(client)["token"])
    path = f"/api/payments/payment-link/{invoice.id}"
    had = invoice.payment_token
    blocked = reader.get(path)
    assert blocked.status_code == 403
    assert had not in blocked.text and "/pay/" not in blocked.text
    invoice.payment_token = None
    db_session.commit()
    refused = reader.get(path)
    assert refused.status_code == 403
    assert "read-only" in refused.json()["detail"]
    db_session.refresh(invoice)
    assert invoice.payment_token is None
    keeper = _bearer(_mint(client, "keeper", "bookkeeper")["token"])
    created = keeper.get(path)
    db_session.refresh(invoice)
    assert invoice.payment_token and created.status_code == 200
    assert created.json()["url"].endswith("/pay/" + invoice.payment_token)
    assert client.get(path).json() == created.json()


@pytest.fixture
def enabled(db_session):
    secret = secrets.token_urlsafe(24)
    set_setting(db_session, "stripe_enabled", "true")
    set_setting(db_session, "stripe_secret_key", secret)
    db_session.commit()
    return secret


@pytest.mark.parametrize("via_session", [False, True])
def test_reader_can_review_documents_without_payment_credentials(
    client, invoice, enabled, monkeypatch, via_session
):
    if via_session:
        password = secrets.token_urlsafe(24)
        login = dict(username="reader", password=password)
        created = client.post("/api/users", json={**login, "role": "readonly"})
        assert created.status_code == 201, created.text
        reader = TestClient(app)
        assert reader.post("/api/auth/login", json=login).status_code == 200
    else:
        reader = _bearer(_mint(client)["token"])
    receipt = _post_receipt(client, invoice.customer_id)
    assert receipt.status_code == 201
    token = invoice.payment_token
    receipt_token = receipt.json()["invoice"]["payment_token"]
    assert token and receipt_token
    url = f"/api/invoices/{invoice.id}"
    for path in (url, "/api/invoices", "/api/sales-receipts"):
        response = reader.get(path)
        assert response.status_code == 200
        assert token not in response.text and receipt_token not in response.text
        rows = [response.json()] if path == url else response.json()
        assert rows and all(row["payment_token"] is None for row in rows)
    assert reader.get(f"/api/payments/payment-link/{invoice.id}").status_code == 403
    for path, data in (
        (url + "/email-preview", {}),
        (
            "/api/email-templates/preview",
            dict(invoice_id=invoice.id, body_template="{{ pay_url }}"),
        ),
    ):
        response = reader.post(path, json=data)
        assert response.status_code == 403
        assert token not in response.text and "/pay/" not in response.text

    # Exercise the real template with and without the ability to print
    # additional fields. Capture the HTML sent to the optional PDF engine.
    monkeypatch.setattr(pdf_service, "render_pdf", lambda html: html.encode())
    face = reader.get(url + "/print-preview")
    assert face.status_code == 200 and invoice.invoice_number in face.text
    assert invoice.customer.name in face.text and token not in face.text
    env = pdf_service._jinja_env
    template = env.from_string(
        "{{ inv.invoice_number }} | {{ inv.payment_token }} | {{ company.stripe_secret_key }}"
    )
    monkeypatch.setattr(env, "get_template", lambda name: template)
    for path in (url + "/pdf", url + "/print-preview"):
        response = reader.get(path)
        assert response.status_code == 200 and invoice.invoice_number in response.text
        assert token not in response.text and "/pay/" not in response.text
        assert enabled not in response.text and SECRET_PLACEHOLDER in response.text
    # The restricted response is a copy. A subsequent authorized read is intact.
    assert client.get(url).json()["payment_token"] == token
    assert client.get("/api/sales-receipts").json()[0]["payment_token"] == receipt_token


def test_sender_previews_and_public_checkout_keep_the_invoice_link(
    client, invoice, enabled, monkeypatch
):
    from app.routes import public

    token = invoice.payment_token
    path = f"/api/invoices/{invoice.id}"
    keeper = _bearer(_mint(client, "keeper", "bookkeeper")["token"])
    for sender in (client, keeper):
        assert sender.get(path).json()["payment_token"] == token
        assert token in sender.get("/api/invoices").text
        link = sender.get(f"/api/payments/payment-link/{invoice.id}").json()["url"]
        assert link.endswith("/pay/" + token)
        previews = [
            sender.post(path + "/email-preview", json={}),
            sender.post(
                "/api/email-templates/preview",
                json=dict(invoice_id=invoice.id, body_template="{{ pay_url }}"),
            ),
        ]
        for response in previews:
            assert response.status_code == 200 and link in response.json()["html_body"]
            assert enabled not in response.text
    payer = TestClient(app)
    page = payer.get("/pay/" + token)
    assert page.status_code == 200 and "pay-btn-stripe" in page.text
    assert page.headers["referrer-policy"] == "no-referrer"
    env = public._jinja_env
    template = env.from_string("{{ company.stripe_secret_key }}")
    monkeypatch.setattr(env, "get_template", lambda name: template)
    assert payer.get("/pay/" + token).text == SECRET_PLACEHOLDER
    checkout = CheckoutSession(
        url="https://example.invalid/checkout", external_id="demo"
    )
    monkeypatch.setattr(
        get_provider("stripe"), "create_checkout", lambda *args: checkout
    )
    response = payer.post(
        "/api/payments/stripe/create-checkout-session", json={"payment_token": token}
    )
    assert response.status_code == 200 and response.json() == {
        "checkout_url": checkout.url
    }


def test_refused_provider_calls_do_not_repeat_credentials(
    client, db_session, invoice, enabled, monkeypatch, caplog
):
    provider = get_provider("stripe")
    invoice.checkout_provider = "stripe"
    invoice.checkout_external_id = "demo"
    db_session.commit()
    token = invoice.payment_token

    def fail(*args):
        raise ValueError(f"Rejected credential {enabled} for /pay/{token}")

    for method in ("create_checkout", "poll_status", "verify_webhook"):
        monkeypatch.setattr(provider, method, fail)
    for endpoint, body, status in (
        ("create-checkout-session", {"payment_token": token}, 502),
        (f"check-status/{invoice.id}", {}, 502),
        ("webhook", {}, 400),
    ):
        response = client.post("/api/payments/stripe/" + endpoint, json=body)
        assert response.status_code == status
        assert token not in response.text and enabled not in response.text
    assert "ValueError" in caplog.text
    assert token not in caplog.text and enabled not in caplog.text
    db_session.refresh(invoice)
    assert invoice.checkout_external_id == "demo" and invoice.balance_due == 100
