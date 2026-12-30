# ============================================================================
# PayPal provider — REST Checkout Orders v2 via httpx, no SDK.
#
# Flow: create order (intent=CAPTURE) → customer approves on PayPal's
# hosted page → capture. Approval does NOT capture by itself, so:
#   * poll_status captures an APPROVED order before reporting "paid"
#     (idempotent via the PayPal-Request-Id header). This is what makes
#     the return-redirect / desktop polling path record payments.
#   * The PAYMENT.CAPTURE.COMPLETED webhook is the belt-and-braces path
#     for server installs.
#
# Webhook verification is an API call (POST /v1/notification-webhooks/
# verify-webhook-signature) — unlike Stripe's local HMAC — so tests mock
# the transport, not the crypto.
#
# API base by environment: sandbox → api-m.sandbox.paypal.com,
# live → api-m.paypal.com. OAuth2 client-credentials bearer tokens are
# cached by environment, client id and credential fingerprint.
# ============================================================================

import base64
import hashlib
import logging
import re
import time
from decimal import Decimal
from typing import Mapping, Optional

from app.models.invoices import Invoice
from app.services.accounting import _q
from app.services.payments import _http
from app.services.payments.base import (
    CheckoutSession,
    PaymentProvider,
    PaymentResult,
    named_invoice,
)
from app.services.donor_documents import document_label
from app.services.terminology import document_reference, terms_for

logger = logging.getLogger(__name__)

_BASE_URLS = {
    "sandbox": "https://api-m.sandbox.paypal.com",
    "live": "https://api-m.paypal.com",
}

# A reused client id must not share tokens across environments or a key rotation.
_token_cache: dict[tuple[str, str, bytes], tuple[str, float]] = {}


def api_base(settings: Mapping[str, str]) -> str:
    env = (settings.get("paypal_environment") or "sandbox").strip().lower()
    return _BASE_URLS.get(env, _BASE_URLS["sandbox"])


# ── Pure request builders (unit-testable without network) ────────────────


def build_token_request(settings: Mapping[str, str]) -> dict:
    creds = f"{settings['paypal_client_id']}:{settings['paypal_client_secret']}"
    basic = base64.b64encode(creds.encode()).decode()
    return {
        "method": "POST",
        "url": f"{api_base(settings)}/v1/oauth2/token",
        "headers": {
            "Authorization": f"Basic {basic}",
            "Content-Type": "application/x-www-form-urlencoded",
        },
        "data": {"grant_type": "client_credentials"},
    }


def build_order_request(
    invoice: Invoice, settings: Mapping[str, str], base_url: str, token: str
) -> dict:
    # what the payer sees on the hosted page; the ids and metadata
    # the webhook resolves by are untouched
    terms = terms_for(settings)
    return {
        "method": "POST",
        "url": f"{api_base(settings)}/v2/checkout/orders",
        "headers": {"Authorization": f"Bearer {token}"},
        "json": {
            "intent": "CAPTURE",
            "purchase_units": [
                {
                    "amount": {
                        "currency_code": "USD",
                        "value": str(_q(invoice.balance_due)),
                    },
                    "custom_id": str(invoice.id),
                    "invoice_id": invoice.invoice_number,
                    "description": document_reference(
                        document_label(invoice, terms), invoice.invoice_number
                    ),
                }
            ],
            "application_context": {
                "shipping_preference": "NO_SHIPPING",
                "user_action": "PAY_NOW",
                "return_url": f"{base_url}/pay/{invoice.payment_token}?status=success&provider=paypal",
                "cancel_url": f"{base_url}/pay/{invoice.payment_token}?status=cancelled&provider=paypal",
            },
        },
    }


def build_capture_request(
    order_id: str, settings: Mapping[str, str], token: str
) -> dict:
    return {
        "method": "POST",
        "url": f"{api_base(settings)}/v2/checkout/orders/{order_id}/capture",
        "headers": {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            # Idempotency: retrying the same capture (poll racing the
            # return redirect) must not double-charge.
            "PayPal-Request-Id": f"capture-{order_id}",
        },
        "json": {},
    }


def build_get_order_request(
    order_id: str, settings: Mapping[str, str], token: str
) -> dict:
    return {
        "method": "GET",
        "url": f"{api_base(settings)}/v2/checkout/orders/{order_id}",
        "headers": {"Authorization": f"Bearer {token}"},
    }


def build_verify_webhook_request(
    payload: bytes, headers: Mapping[str, str], settings: Mapping[str, str], token: str
) -> dict:
    import json as _json

    return {
        "method": "POST",
        "url": f"{api_base(settings)}/v1/notification-webhooks/verify-webhook-signature",
        "headers": {"Authorization": f"Bearer {token}"},
        "json": {
            "auth_algo": headers.get("paypal-auth-algo", ""),
            "cert_url": headers.get("paypal-cert-url", ""),
            "transmission_id": headers.get("paypal-transmission-id", ""),
            "transmission_sig": headers.get("paypal-transmission-sig", ""),
            "transmission_time": headers.get("paypal-transmission-time", ""),
            "webhook_id": settings.get("paypal_webhook_id", ""),
            "webhook_event": _json.loads(payload.decode("utf-8")),
        },
    }


# ── Provider ─────────────────────────────────────────────────────────────


class PayPalProvider(PaymentProvider):
    name = "paypal"
    display_name = "PayPal"
    settings_keys = (
        "paypal_enabled",
        "paypal_environment",
        "paypal_client_id",
        "paypal_client_secret",
        "paypal_webhook_id",
    )
    secret_keys = ("paypal_client_secret",)

    def is_configured(self, settings: Mapping[str, str]) -> bool:
        return bool(
            settings.get("paypal_client_id") and settings.get("paypal_client_secret")
        )

    # -- auth ------------------------------------------------------------

    def _access_token(self, settings: Mapping[str, str]) -> str:
        key = (
            api_base(settings),
            settings["paypal_client_id"],
            hashlib.sha256(settings["paypal_client_secret"].encode()).digest(),
        )
        cached = _token_cache.get(key)
        if cached and cached[1] > time.time() + 60:
            return cached[0]
        resp = _http.send(build_token_request(settings))
        if resp.status_code != 200:
            raise ValueError(f"PayPal auth failed (HTTP {resp.status_code})")
        data = resp.json()
        token = data["access_token"]
        _token_cache[key] = (token, time.time() + int(data.get("expires_in", 0)))
        return token

    # -- checkout --------------------------------------------------------

    def create_checkout(
        self, invoice: Invoice, settings: Mapping[str, str], base_url: str
    ) -> CheckoutSession:
        token = self._access_token(settings)
        resp = _http.send(build_order_request(invoice, settings, base_url, token))
        if resp.status_code not in (200, 201):
            logger.error("PayPal order create failed: HTTP %s", resp.status_code)
            raise ValueError(f"PayPal order creation failed (HTTP {resp.status_code})")
        order = resp.json()
        approve = next(
            (
                link["href"]
                for link in order.get("links", [])
                if link.get("rel") in ("approve", "payer-action")
            ),
            None,
        )
        if not approve:
            raise ValueError("PayPal order response carried no approval link")
        return CheckoutSession(url=approve, external_id=order["id"])

    # -- webhook ---------------------------------------------------------

    def verify_webhook(
        self, payload: bytes, headers: Mapping[str, str], settings: Mapping[str, str]
    ) -> Optional[PaymentResult]:
        if not settings.get("paypal_webhook_id"):
            raise ValueError("PayPal webhook id not configured")
        if not self.is_configured(settings):
            raise ValueError("PayPal is not configured")

        token = self._access_token(settings)
        try:
            request = build_verify_webhook_request(payload, headers, settings, token)
        except Exception as exc:
            raise ValueError("Invalid webhook payload") from exc
        resp = _http.send(request)
        if (
            resp.status_code != 200
            or resp.json().get("verification_status") != "SUCCESS"
        ):
            raise ValueError("Invalid webhook signature")

        event = request["json"]["webhook_event"]
        if (
            not isinstance(event, dict)
            or event.get("event_type") != "PAYMENT.CAPTURE.COMPLETED"
        ):
            return None

        resource = event.get("resource")
        if (
            not isinstance(resource, dict)
            or resource.get("status", "COMPLETED") != "COMPLETED"
        ):
            return None
        amount = _usd_amount(resource.get("amount"))
        invoice_id = named_invoice(resource.get("custom_id"))
        if amount is None or ("custom_id" in resource and invoice_id is None):
            return None
        # The capture id is not the order id stored at checkout.
        data = resource.get("supplementary_data")
        related = data.get("related_ids") if isinstance(data, dict) else None
        order_id = related.get("order_id") if isinstance(related, dict) else None
        if not isinstance(order_id, str) or not order_id:
            return None
        return PaymentResult(
            status="paid",
            external_id=order_id,
            amount=amount,
            invoice_id=invoice_id,
            raw=resource,
        )

    # -- polling ---------------------------------------------------------

    def poll_status(
        self, external_id: str, settings: Mapping[str, str]
    ) -> PaymentResult:
        return self.poll_for_invoice(external_id, settings, None)

    def poll_for_invoice(
        self, external_id: str, settings: Mapping[str, str], invoice_id: int | None
    ) -> PaymentResult:
        unknown = PaymentResult(status="unknown", external_id=external_id)
        token = self._access_token(settings)
        resp = _http.send(build_get_order_request(external_id, settings, token))
        if resp.status_code != 200:
            return unknown
        order = resp.json()
        if not isinstance(order, dict) or order.get("id") != external_id:
            return unknown

        if order.get("status") == "APPROVED":
            # PayPal captures during the poll. Validate the approved order
            # before requesting money, then validate the returned capture.
            unit = _order_unit(order, invoice_id)
            if unit is None or _usd_amount(unit.get("amount")) is None:
                return unknown
            cap = _http.send(build_capture_request(external_id, settings, token))
            if cap.status_code in (200, 201):
                order = cap.json()
                if not isinstance(order, dict) or order.get("id") != external_id:
                    return unknown

        if order.get("status") == "COMPLETED":
            unit = _order_unit(order, invoice_id)
            if unit is None:
                return unknown
            amount = _captured_amount(unit)
            if amount is None:
                return unknown
            return PaymentResult(
                status="paid",
                external_id=external_id,
                amount=amount,
                invoice_id=named_invoice(unit.get("custom_id")),
                raw=order,
            )
        if order.get("status") == "VOIDED":
            return PaymentResult(status="cancelled", external_id=external_id, raw=order)
        return PaymentResult(status="pending", external_id=external_id, raw=order)


def _usd_amount(money) -> Decimal | None:
    """PayPal sends dollar amounts as decimal strings, never fractional cents."""
    if not isinstance(money, dict) or money.get("currency_code") != "USD":
        return None
    value = money.get("value")
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,13}(?:[.][0-9]{1,2})?", value):
        amount = Decimal(value)
        if amount > 0:
            return amount
    return None


def _order_unit(order, invoice_id):
    """A BBRE checkout opens one purchase unit for one invoice."""
    units = order.get("purchase_units")
    if not isinstance(units, list) or len(units) != 1 or not isinstance(units[0], dict):
        return None
    unit = units[0]
    if "custom_id" in unit:
        named = named_invoice(unit["custom_id"])
        if named is None or (invoice_id is not None and named != invoice_id):
            return None
    if "amount" in unit and _usd_amount(unit["amount"]) is None:
        return None
    return unit


def _captured_amount(unit) -> Decimal | None:
    """Use the completed order total only if there is no capture breakdown."""
    payments = unit.get("payments", {})
    if not isinstance(payments, dict):
        return None
    if "captures" not in payments:
        return _usd_amount(unit.get("amount"))
    captures = payments["captures"]
    if not isinstance(captures, list):
        return None
    total = Decimal("0")
    for capture in captures:
        if not isinstance(capture, dict):
            return None
        if capture.get("status") == "COMPLETED":
            amount = _usd_amount(capture.get("amount"))
            if amount is None:
                return None
            total += amount
    return total or None
