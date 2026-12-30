"""Bind a verified provider response to this company's invoice before posting.

Adapted from SlowBooks Pro 2.34.2 (57795bdd, 28ce6505). The same provider
account can serve many companies. A provider's invoice number alone is never
a local checkout identity.
"""

import hmac

from sqlalchemy import and_, or_
from sqlalchemy.orm import Session

from app.models.invoices import Invoice
from app.services.settings_service import get_setting_raw
from app.services.payments.base import PaymentProvider, PaymentResult
from app.services.payments.recorder import record_provider_payment


def usd_checkout(db, invoice):
    """All three providers open USD checkouts. The recorder does no FX conversion."""
    home = (get_setting_raw(db, "home_currency") or "USD").upper()
    return home == "USD" and (invoice.currency or home).upper() == home


def valid_checkout_id(key):
    """A provider id must fit Payment.reference intact to be safe to retry."""
    return (
        isinstance(key, str)
        and 0 < len(key) <= 100
        and key.isascii()
        and key.isprintable()
        and key == key.strip()
    )


def checkout_id(invoice, provider_name):
    if invoice.checkout_provider == provider_name and invoice.checkout_external_id:
        return invoice.checkout_external_id
    if provider_name == "stripe":
        return invoice.stripe_checkout_session_id
    return None


def _stripe_token_matches(invoice, result):
    metadata = result.raw.get("metadata") or {}
    token = metadata.get("payment_token")
    return (
        isinstance(token, str)
        and token.isascii()
        and bool(invoice.payment_token)
        and invoice.payment_token.isascii()
        and hmac.compare_digest(invoice.payment_token, token)
    )


def _bound_invoice(db, provider_name, result):
    """Refresh under the posting lock, after any potentially slow provider call."""
    match = and_(
        Invoice.checkout_provider == provider_name,
        Invoice.checkout_external_id == result.external_id,
    )
    if provider_name == "stripe":
        match = or_(match, Invoice.stripe_checkout_session_id == result.external_id)
    query = db.query(Invoice).populate_existing().with_for_update()
    matches = query.filter(match).limit(2).all()
    if len(matches) > 1:
        return None
    if matches:
        invoice = matches[0]
        if result.invoice_id is not None and result.invoice_id != invoice.id:
            return None
        if (
            provider_name == "stripe"
            and "payment_token" in (result.raw.get("metadata") or {})
            and not _stripe_token_matches(invoice, result)
        ):
            return None
        return invoice

    # A second Pay click replaces the first Stripe session id. An earlier
    # paid tab must carry BOTH the invoice id and that invoice's own token.
    if provider_name == "stripe" and result.invoice_id is not None:
        invoice = query.filter_by(id=result.invoice_id).first()
        if (
            invoice is not None
            and checkout_id(invoice, "stripe")
            and _stripe_token_matches(invoice, result)
        ):
            return invoice
    return None


def record_checkout(
    db: Session,
    provider: PaymentProvider,
    result: PaymentResult,
    *,
    expected_invoice_id: int | None = None,
    expected_external_id: str | None = None,
) -> str:
    """Shared by webhooks, the authenticated poll and the public pay return."""
    key = result.external_id
    if (
        result.status != "paid"
        or result.amount is None
        or not result.amount.is_finite()
        or not 0 < result.amount < 10**13
        or not valid_checkout_id(key)
        or (expected_external_id is not None and key != expected_external_id)
    ):
        return "ignored"
    invoice = _bound_invoice(db, provider.name, result)
    if (
        invoice is None
        or (expected_invoice_id is not None and invoice.id != expected_invoice_id)
        or not usd_checkout(db, invoice)
    ):
        return "ignored"
    return record_provider_payment(
        db, provider.name, provider.display_name, invoice.id, key, result.amount
    )
