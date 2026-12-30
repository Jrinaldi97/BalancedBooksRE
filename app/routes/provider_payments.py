# ============================================================================
# Provider payments — generic checkout/webhook/poll routes for every online
# payment provider (Stripe today; PayPal/Square plug into the registry).
#
# Replaces app/routes/stripe_payments.py. The /api/stripe/webhook path is
# kept as an alias so operator webhook configs in the Stripe dashboard
# keep working.
#
# Auth model:
#   - create-checkout-session: UNAUTHENTICATED (called from the public pay
#     page) but rate-limited; the payment_token IS the capability.
#   - webhook: UNAUTHENTICATED; the provider signature is the auth. A
#     payload that fails verification is a 400 and records nothing.
#   - check-status: authenticated (SPA) — the desktop-mode fallback since
#     webhooks can't reach 127.0.0.1.
# ============================================================================

import logging
import uuid

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from app.schemas.common import StrictModel
from sqlalchemy.orm import Session

from app.database import get_db
from app.models.invoices import Invoice, InvoiceStatus
from app.routes.invoices.visibility import require_sender
from app.services.payments import get_provider, provider_settings
from app.services.payments.checkout import (
    checkout_id,
    record_checkout,
    usd_checkout,
    valid_checkout_id,
)
from app.services.rate_limit import limiter


class CheckoutSessionRequest(StrictModel):
    payment_token: str


router = APIRouter(prefix="/api/payments", tags=["payments"])
logger = logging.getLogger(__name__)


def _provider_error(provider, action: str, error: Exception) -> HTTPException:
    # A provider can quote part of the rejected credential in its exception.
    # Keep the operation and exception class, without its text or traceback.
    logger.warning("%s %s failed (%s)", provider.name, action, type(error).__name__)
    return HTTPException(
        status_code=502,
        detail=f"{provider.display_name} could not complete the {action}. Try again in a moment.",
    )


def _resolve_provider(name: str):
    try:
        return get_provider(name)
    except KeyError:
        raise HTTPException(status_code=400, detail=f"Unknown payment provider: {name}")


def _require_provider(db: Session, name: str):
    """Resolve provider + settings; 400 unless enabled and configured."""
    provider = _resolve_provider(name)
    settings = provider_settings(db, provider)
    if not provider.is_enabled(settings):
        raise HTTPException(status_code=400, detail="Online payments are not enabled")
    if not provider.is_configured(settings):
        raise HTTPException(
            status_code=400,
            detail=f"{provider.display_name} is not configured",
        )
    return provider, settings


@router.post("/{provider_name}/create-checkout-session")
@limiter.limit("10/minute")
def create_checkout(
    provider_name: str,
    data: CheckoutSessionRequest,
    request: Request,
    db: Session = Depends(get_db),
):
    """Create a hosted checkout for an invoice (public; token = capability)."""
    provider, settings = _require_provider(db, provider_name)

    invoice = (
        db.query(Invoice).filter(Invoice.payment_token == data.payment_token).first()
    )
    if not invoice:
        raise HTTPException(status_code=404, detail="Invoice not found")
    if invoice.status in (InvoiceStatus.PAID, InvoiceStatus.VOID):
        raise HTTPException(status_code=400, detail="Invoice is already paid or void")
    if invoice.balance_due <= 0:
        raise HTTPException(status_code=400, detail="No balance due")
    if not usd_checkout(db, invoice):
        raise HTTPException(
            status_code=400,
            detail=(
                "Online checkout requires a USD home-currency invoice. "
                "Record this payment manually."
            ),
        )

    base_url = str(request.base_url).rstrip("/")
    try:
        checkout = provider.create_checkout(invoice, settings, base_url)
        if not valid_checkout_id(checkout.external_id):
            raise ValueError("Unsupported checkout id")
    except Exception as exc:
        raise _provider_error(provider, "checkout", exc) from None

    invoice.checkout_provider = provider.name
    invoice.checkout_external_id = checkout.external_id
    if provider.name == "stripe":
        # Kept mirrored during the transition off the provider-specific column
        invoice.stripe_checkout_session_id = checkout.external_id
    db.commit()

    return {"checkout_url": checkout.url}


WEBHOOK_BODY_LIMIT = 1024 * 1024


@router.post("/{provider_name}/webhook")
async def provider_webhook(
    provider_name: str, request: Request, db: Session = Depends(get_db)
):
    """Handle a provider webhook. Signature verification IS the auth."""
    provider = _resolve_provider(provider_name)
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > WEBHOOK_BODY_LIMIT:
            raise HTTPException(status_code=413, detail="Payment notice exceeds 1 MB")
        body.extend(chunk)
    # PayPal verification can require network I/O. Keep the local API loop
    # responsive and avoid holding a database connection during upload.
    return await run_in_threadpool(
        _verify_payment, db, provider, bytes(body), request.headers
    )


def _verify_payment(db, provider, payload, headers):
    settings = provider_settings(db, provider)
    try:
        result = provider.verify_webhook(payload, headers, settings)
    except ValueError:
        raise HTTPException(
            status_code=400, detail="Payment webhook could not be verified."
        ) from None
    except Exception as exc:
        raise _provider_error(provider, "webhook verification", exc) from None

    if result is None:
        return {"status": "ignored"}
    return {"status": record_checkout(db, provider, result)}


@router.post("/{provider_name}/check-status/{invoice_id}")
def check_status(provider_name: str, invoice_id: int, db: Session = Depends(get_db)):
    """Poll the provider for a checkout's state and record it if paid.

    The desktop-mode fallback: webhooks can't reach 127.0.0.1, so the
    invoice page's "Check payment status" button exercises this instead.
    Idempotent with the webhook path — both key on external_id.
    """
    provider, settings = _require_provider(db, provider_name)

    invoice = db.query(Invoice).filter(Invoice.id == invoice_id).first()
    if not invoice:
        raise HTTPException(status_code=404, detail="Invoice not found")
    external_id = checkout_id(invoice, provider.name)
    if not external_id:
        return {"status": "no_checkout"}

    if not usd_checkout(db, invoice):
        return {"status": "ignored", "provider_status": "unknown"}
    try:
        result = provider.poll_for_invoice(external_id, settings, invoice.id)
    except Exception as exc:
        raise _provider_error(provider, "payment status check", exc) from None
    if result.status == "paid" and result.amount is not None:
        recorded = record_checkout(
            db,
            provider,
            result,
            expected_invoice_id=invoice.id,
            expected_external_id=external_id,
        )
        if recorded == "ignored":
            return {"status": "ignored", "provider_status": "unknown"}
        return {"status": recorded, "provider_status": result.status}
    return {"status": "not_paid", "provider_status": result.status}


@router.get("/payment-link/{invoice_id}")
def get_payment_link(invoice_id: int, request: Request, db: Session = Depends(get_db)):
    """Get the public payment URL for an invoice (provider-agnostic)."""
    require_sender(request)
    invoice = db.query(Invoice).filter(Invoice.id == invoice_id).first()
    if not invoice:
        raise HTTPException(status_code=404, detail="Invoice not found")

    if not invoice.payment_token:
        invoice.payment_token = str(uuid.uuid4())
        db.commit()

    base_url = str(request.base_url).rstrip("/")
    return {"url": f"{base_url}/pay/{invoice.payment_token}"}


# ---------------------------------------------------------------------------
# Legacy alias: operator webhook configs in the Stripe dashboard point at
# /api/stripe/webhook. Keep it working by delegating to the generic handler.
# ---------------------------------------------------------------------------

legacy_stripe_router = APIRouter(prefix="/api/stripe", tags=["payments"])


@legacy_stripe_router.post("/webhook")
async def legacy_stripe_webhook(request: Request, db: Session = Depends(get_db)):
    return await provider_webhook("stripe", request, db)
