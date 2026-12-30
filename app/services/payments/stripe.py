# ============================================================================
# Stripe provider — wraps the official `stripe` SDK behind PaymentProvider.
# Pass credentials with each SDK call, never via process-wide defaults.
# ============================================================================

from decimal import Decimal
from typing import Mapping, Optional

import stripe

from app.models.invoices import Invoice
from app.services.payments.base import (
    CheckoutSession,
    PaymentProvider,
    PaymentResult,
    captured_cents,
    named_invoice,
)
from app.services.donor_documents import document_label
from app.services.terminology import document_reference, terms_for

# The SDK otherwise creates a persistent telemetry ID and sends it, platform
# details, and previous-request metrics alongside operator-initiated API calls.
stripe.enable_telemetry = False


def _plain(obj):
    """A Stripe payload as plain dicts and lists, whatever the SDK handed us.

    stripe-python 8+ returns StripeObjects that are no longer dicts: they
    index like one (``session["id"]``) but have no ``.get`` (2.30.0 gate
    W-45, "'get' is a dict method, but a Session is not a dict"). Older
    SDKs returned dict subclasses, and the tests hand in dicts. Every
    reader below takes what this returns, so it reads the same under any
    SDK within the requirements pin."""
    if hasattr(obj, "to_dict") and not isinstance(obj, dict):
        obj = obj.to_dict()
    if isinstance(obj, dict):
        return {k: _plain(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_plain(v) for v in obj]
    return obj


def _paid_session(session):
    """Both a webhook and a poll need a paid USD checkout with our metadata."""
    session_id = session.get("id")
    metadata = session.get("metadata")
    invoice_id = (
        named_invoice(metadata.get("invoice_id"))
        if isinstance(metadata, dict)
        else None
    )
    amount = captured_cents(session.get("amount_total"))
    if (
        session.get("payment_status") != "paid"
        or session.get("currency") not in ("usd", "USD")
        or not isinstance(session_id, str)
        or not session_id
        or invoice_id is None
        or amount is None
    ):
        return None
    return PaymentResult(
        status="paid",
        external_id=session_id,
        amount=amount,
        invoice_id=invoice_id,
        raw=session,
    )


class StripeProvider(PaymentProvider):
    name = "stripe"
    display_name = "Stripe"
    settings_keys = (
        "stripe_enabled",
        "stripe_publishable_key",
        "stripe_secret_key",
        "stripe_webhook_secret",
    )
    secret_keys = ("stripe_secret_key", "stripe_webhook_secret")

    def is_configured(self, settings: Mapping[str, str]) -> bool:
        return bool(settings.get("stripe_secret_key"))

    def create_checkout(
        self, invoice: Invoice, settings: Mapping[str, str], base_url: str
    ) -> CheckoutSession:
        # what the payer sees on the hosted page; the ids and metadata
        # the webhook resolves by are untouched
        terms = terms_for(settings)
        amount_cents = int(Decimal(str(invoice.balance_due)) * 100)

        customer_email = None
        if invoice.customer and invoice.customer.email:
            customer_email = invoice.customer.email

        session = stripe.checkout.Session.create(
            api_key=settings["stripe_secret_key"],
            payment_method_types=["card"],
            mode="payment",
            line_items=[
                {
                    "price_data": {
                        "currency": "usd",
                        "product_data": {
                            "name": document_reference(
                                document_label(invoice, terms), invoice.invoice_number
                            ),
                            "description": f"Payment for {document_label(invoice, terms).lower()} #{invoice.invoice_number}",
                        },
                        "unit_amount": amount_cents,
                    },
                    "quantity": 1,
                }
            ],
            metadata={
                "invoice_id": str(invoice.id),
                "payment_token": invoice.payment_token,
            },
            customer_email=customer_email,
            success_url=f"{base_url}/pay/{invoice.payment_token}?status=success&provider=stripe",
            cancel_url=f"{base_url}/pay/{invoice.payment_token}?status=cancelled&provider=stripe",
        )
        return CheckoutSession(url=session.url, external_id=session.id)

    def verify_webhook(
        self, payload: bytes, headers: Mapping[str, str], settings: Mapping[str, str]
    ) -> Optional[PaymentResult]:
        webhook_secret = settings.get("stripe_webhook_secret", "")
        if not webhook_secret:
            raise ValueError("Webhook secret not configured")
        sig_header = headers.get("stripe-signature", "")
        try:
            event = stripe.Webhook.construct_event(payload, sig_header, webhook_secret)
        except Exception as exc:
            raise ValueError("Invalid webhook signature") from exc

        event = _plain(event)
        if (
            not isinstance(event, dict)
            or event.get("type") != "checkout.session.completed"
        ):
            return None
        data = event.get("data")
        session = data.get("object") if isinstance(data, dict) else None
        return _paid_session(session) if isinstance(session, dict) else None

    def poll_status(
        self, external_id: str, settings: Mapping[str, str]
    ) -> PaymentResult:
        session = _plain(
            stripe.checkout.Session.retrieve(
                external_id, api_key=settings["stripe_secret_key"]
            )
        )
        if not isinstance(session, dict) or session.get("id") != external_id:
            return PaymentResult(status="unknown", external_id=external_id)
        if session.get("payment_status") == "paid":
            return _paid_session(session) or PaymentResult(
                status="unknown", external_id=external_id, raw=session
            )
        cancelled = session.get("status") == "expired"
        return PaymentResult(
            status="cancelled" if cancelled else "pending",
            external_id=external_id,
            raw=session,
        )
