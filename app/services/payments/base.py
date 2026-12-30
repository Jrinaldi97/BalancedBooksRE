# ============================================================================
# Payment provider abstraction — the seam every online-payment integration
# implements. Stripe is the reference implementation; PayPal and Square
# plug in beside it without touching the accounting path (recorder.py).
#
# Design rules:
#   - Providers are stateless singletons (registry in __init__.py), fed the
#     settings dict per call — same shape as the state_tax engine registry.
#   - create_checkout returns a hosted-page URL; we never touch card data.
#   - verify_webhook is the ONLY authentication a webhook request gets, so
#     an unverifiable payload must raise, never "best effort".
#   - poll_status exists because desktop installs (127.0.0.1) can never
#     receive a webhook; polling by the stored external id is their only
#     path to recording a payment.
# ============================================================================

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from decimal import Decimal
from typing import ClassVar, Literal, Mapping, Optional

from app.models.invoices import Invoice


def named_invoice(value) -> int | None:
    """Parse a provider invoice ID without rounding or coercing booleans."""
    if (
        isinstance(value, str)
        and 0 < len(value) <= 10
        and value.isascii()
        and value.isdecimal()
    ):
        value = int(value)
    if type(value) is int and 0 < value <= 2**31 - 1:
        return value
    return None


def captured_cents(value) -> Decimal | None:
    """Stripe and Square report whole cents. The ledger stores Numeric(15,2)."""
    if type(value) is int and 0 < value < 10**15:
        return Decimal(value).scaleb(-2)
    return None


@dataclass
class CheckoutSession:
    url: str  # customer redirect URL (provider-hosted page)
    external_id: str  # provider session/order id — stored, used for idempotency


@dataclass
class PaymentResult:
    status: Literal["paid", "pending", "cancelled", "unknown"]
    external_id: str  # idempotency key (session id / order id)
    amount: Optional[Decimal] = None  # gross amount actually captured
    invoice_id: Optional[int] = None  # set when the provider payload carries it
    raw: dict = field(default_factory=dict)


class PaymentProvider(ABC):
    name: ClassVar[str]  # "stripe" | "paypal" | "square"
    display_name: ClassVar[str]
    settings_keys: ClassVar[tuple[str, ...]]  # all settings this provider reads
    secret_keys: ClassVar[tuple[str, ...]]  # subset that must be masked on GET

    def is_enabled(self, settings: Mapping[str, str]) -> bool:
        return settings.get(f"{self.name}_enabled") == "true"

    @abstractmethod
    def is_configured(self, settings: Mapping[str, str]) -> bool:
        """Are the credentials present (regardless of the enabled flag)?"""

    @abstractmethod
    def create_checkout(
        self, invoice: Invoice, settings: Mapping[str, str], base_url: str
    ) -> CheckoutSession:
        """Create a hosted checkout for the invoice's balance due."""

    @abstractmethod
    def verify_webhook(
        self, payload: bytes, headers: Mapping[str, str], settings: Mapping[str, str]
    ) -> Optional[PaymentResult]:
        """Verify a webhook delivery and translate it to a PaymentResult.

        Returns None for event types this provider deliberately ignores.
        Raises ValueError when the signature/payload cannot be verified —
        the route turns that into a 400 and records nothing.
        """

    @abstractmethod
    def poll_status(
        self, external_id: str, settings: Mapping[str, str]
    ) -> PaymentResult:
        """Query the provider for the current state of a checkout.

        The desktop-mode fallback: no webhook can reach 127.0.0.1, so the
        invoice page's "Check payment status" button lands here.
        """

    def poll_for_invoice(
        self, external_id: str, settings: Mapping[str, str], invoice_id: int
    ) -> PaymentResult:
        """Providers that capture during a poll can check the invoice first."""
        return self.poll_status(external_id, settings)

    def refund(self, external_id: str, settings: Mapping[str, str]):
        raise NotImplementedError(
            f"{self.display_name} refunds are not supported yet; "
            "refund from the provider dashboard and record a credit memo."
        )
