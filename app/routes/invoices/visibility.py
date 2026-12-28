"""A payment token grants the same access as the invoice's payment URL."""

from types import SimpleNamespace

from fastapi import HTTPException, Request

from app.models.users import ROLE_ADMIN, ROLE_BOOKKEEPER
from app.routes._roles import current_role
from app.schemas.invoices import InvoiceResponse


def can_share_link(request: Request) -> bool:
    return current_role(request) in (ROLE_ADMIN, ROLE_BOOKKEEPER)


def require_sender(request: Request) -> None:
    if not can_share_link(request):
        raise HTTPException(
            status_code=403,
            detail="Payment links are unavailable to read-only users.",
        )


def invoice_response(invoice, *, share_link: bool) -> InvoiceResponse:
    """Redact the response copy without changing the stored invoice."""
    result = InvoiceResponse.model_validate(invoice)
    if invoice.customer:
        result.customer_name = invoice.customer.name
    if not share_link:
        result.payment_token = None
    return result


def printable_invoice(invoice, request):
    """Keep credentials and ORM back-references out of a reader's template."""
    if request is not None and can_share_link(request):
        return invoice
    result = invoice_response(invoice, share_link=False)
    customer = invoice.customer
    if customer:
        customer = SimpleNamespace(
            name=customer.name,
            bill_country=customer.bill_country,
            ship_country=customer.ship_country,
        )
    # Preserve typed dates, amounts and lines for the document formatters.
    return SimpleNamespace(**dict(result), customer=customer)
