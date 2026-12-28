"""Legacy vendor worksheets, separate from the portfolio payee register.

SlowBooks #1756, #1801, #1814: use the same payment population for the
summary and both worksheets. One row per vendor is retained even when
two NEC records share an exact identifier for the threshold screen.
"""

from collections import defaultdict
from datetime import date
from decimal import Decimal
from itertools import groupby
import re

from fastapi import HTTPException
from sqlalchemy import or_, select
from sqlalchemy.orm import Session, aliased

from app.models.accounts import Account, AccountType
from app.models.bills import BillPayment
from app.models.contacts import Vendor
from app.models.transactions import Transaction, TransactionLine
from app.services.accounting import _q
from app.services.currency import home_currency, to_home
from app.services.pdf_service import _jinja_env, render_pdf
from app.services.voids import not_voided

# General NEC amount screen only. Backup withholding can apply at any amount.
# IRS instructions for 1099-NEC, box 1a: https://www.irs.gov/instructions/i1099mec
# Rev. Proc. 2026-35, section 3.52: https://www.irs.gov/irb/2026-48_irb
NEC_THRESHOLD = Decimal("600.00")
NEC_THRESHOLDS = {2026: Decimal("2000.00"), 2027: Decimal("2100.00")}


def nec_threshold(year: int) -> Decimal | None:
    """Do not carry a stale threshold into another inflation-adjusted year."""
    return NEC_THRESHOLD if year <= 2025 else NEC_THRESHOLDS.get(year)


def is_1099_vendor():
    """Vendors flagged for 1099 reporting — one rule for the 1099 Summary
    report and the 1099-NEC / 1096. The vendor form's "1099 Vendor: Yes"
    sets is_1099_vendor; this service read is_1099_eligible, which nothing
    sets, so the 1099-NEC listed no vendors (2.17.3, macbase1 F19). The old
    column is still read, so a vendor flagged through it is not dropped."""
    return or_(Vendor.is_1099_vendor.is_(True), Vendor.is_1099_eligible.is_(True))


def clear_type_unless_1099(vendor: Vendor) -> None:
    """A 1099 type describes a 1099 vendor; on any other vendor it is
    cleared rather than kept as a type the forms would never use."""
    if not vendor.is_1099_vendor:
        vendor.vendor_1099_type = None


def _files_nec(vendor: Vendor) -> bool:
    """A 1099-NEC is for nonemployee compensation: NEC vendors, and 1099
    vendors with no type (the default the 1099 Summary shows). MISC, INT
    and DIV payments go on other forms."""
    return (vendor.vendor_1099_type or "NEC").strip().upper() == "NEC"


def _vendor_address(vendor: Vendor) -> str:
    """Format a vendor's mailing address as a single string."""
    parts = []
    if vendor.address1:
        parts.append(vendor.address1)
    if vendor.address2:
        parts.append(vendor.address2)
    locality = " ".join(
        p
        for p in [
            f"{vendor.city}," if vendor.city else "",
            vendor.state or "",
            vendor.zip or "",
        ]
        if p
    ).strip()
    if locality:
        parts.append(locality)
    return ", ".join(parts)


def _bill_paid(lines, home):
    """Read one payment's actual home-currency outflow, excluding card activity."""
    payment = lines[0]
    conflict = HTTPException(
        status_code=422,
        detail=f"Verify the funding account and journal for bill payment {payment.payment_id} before reviewing vendor totals.",
    )
    if payment.transaction_id is None:
        # Some older payments were recorded before journals were required.
        if payment.pay_from_account_id is not None and not payment.pay_from_kind:
            raise conflict
        if payment.pay_from_kind == "credit_card":
            return None
    else:
        # An FX gain is another credit in this entry. Only the funding lines
        # are money sent. A split across classes can credit one bank twice.
        funding = [row for row in lines if row.bank_kind in ("bank", "credit_card")]
        if (
            payment.source_type != "bill_payment"
            or payment.source_id != payment.payment_id
            or payment.date != payment.journal_date
            or len({row.account_id for row in funding}) != 1
            or any(row.credit <= 0 for row in funding)
            or (
                payment.pay_from_account_id is not None
                and payment.pay_from_account_id != funding[0].account_id
            )
        ):
            raise conflict
        if funding[0].bank_kind == "credit_card":
            return None

    rate = payment.exchange_rate
    if rate is None and (payment.currency or home).upper() == home:
        rate = Decimal("1")
    if rate is None or rate <= 0:
        raise HTTPException(
            status_code=422,
            detail=f"Verify the booked exchange rate on bill payment {payment.payment_id} before reviewing vendor totals.",
        )
    if payment.transaction_id is None:
        return to_home(payment.amount, rate)

    # The journal uses the original inputs. The document stores only two
    # places for amount and eight for rate. Check what those rounded values
    # can explain, then use the exact posted cents at threshold boundaries.
    paid = sum(row.credit for row in funding)
    amount_step = Decimal("0.005")
    rate_step = Decimal("0.000000005")
    low = to_home(payment.amount - amount_step, rate - rate_step)
    high = to_home(payment.amount + amount_step, rate + rate_step)
    if not low <= paid <= high:
        raise conflict
    return paid


def _vendor_payment_totals(
    db: Session, year: int, home: str | None = None
) -> dict[int, Decimal]:
    """Home-currency amounts paid, including unapplied portions, once per source.

    The pay-from account and posted card line take precedence over a method
    label. A blank pay-from field uses the default bank. Enter Expense stores
    the vendor as source_id. Bare journals and register descriptions carry
    no such verified vendor key on this branch.
    """
    home = home or home_currency(db)
    start, end = date(year, 1, 1), date(year, 12, 31)
    eligible = select(Vendor.id).where(is_1099_vendor())
    card_accounts = select(Account.id).where(Account.bank_kind == "credit_card")
    card_entries = select(TransactionLine.transaction_id).where(
        TransactionLine.account_id.in_(card_accounts)
    )
    p, t, line = BillPayment, Transaction, TransactionLine
    payer = aliased(Account)
    paid = (
        db.query(
            p.id.label("payment_id"),
            p.vendor_id,
            p.amount,
            p.currency,
            p.exchange_rate,
            p.date,
            p.pay_from_account_id,
            payer.bank_kind.label("pay_from_kind"),
            p.transaction_id,
            t.source_type,
            t.source_id,
            t.date.label("journal_date"),
            line.account_id,
            Account.bank_kind,
            line.credit,
        )
        .select_from(p)
        .outerjoin(payer, payer.id == p.pay_from_account_id)
        .outerjoin(t, t.id == p.transaction_id)
        .outerjoin(line, line.transaction_id == t.id)
        .outerjoin(Account, Account.id == line.account_id)
        .filter(
            p.date.between(start, end),
            p.vendor_id.in_(eligible),
            p.is_voided.is_not(True),
            or_(p.transaction_id.is_(None), not_voided(p.transaction_id)),
        )
        .order_by(p.id)
    )
    totals = defaultdict(Decimal)
    for _, group in groupby(paid.yield_per(500), key=lambda row: row.payment_id):
        lines = list(group)
        amount = _bill_paid(lines, home)
        if amount is not None:
            totals[lines[0].vendor_id] += amount

    expenses = (
        db.query(t.source_id, line.debit, line.credit)
        .select_from(t)
        .join(line, line.transaction_id == t.id)
        .join(Account, Account.id == line.account_id)
        .filter(
            t.source_type == "expense",
            t.source_id.in_(eligible),
            t.date.between(start, end),
            not_voided(t.id),
            ~t.id.in_(card_entries),
            Account.account_type.in_([AccountType.EXPENSE, AccountType.COGS]),
        )
    )
    for vendor_id, debit, credit in expenses.yield_per(500):
        totals[vendor_id] += debit - credit
    return dict(totals)


def _tin(value: str | None) -> str | None:
    """No matches on a mask, free text, incomplete ID or repeated digit."""
    raw = (value or "").strip()
    if not re.fullmatch(r"[0-9]{9}|[0-9]{2}-[0-9]{7}|[0-9]{3}-[0-9]{2}-[0-9]{4}", raw):
        return None
    digits = raw.replace("-", "")
    return digits if len(set(digits)) > 1 else None


def _nec_groups(vendors, totals):
    """Match only full NEC IDs. Conflicting EIN and SSN formats need review."""
    members, formats = defaultdict(list), defaultdict(set)
    for vendor in vendors:
        key = _tin(vendor.tax_id)
        if not key or not _files_nec(vendor) or not totals.get(vendor.id):
            continue
        members[key].append(vendor.id)
        hyphens = vendor.tax_id.count("-")
        if hyphens:
            formats[key].add(hyphens)
    result = {}
    for key, ids in members.items():
        if len(ids) > 1 and len(formats[key]) <= 1:
            combined = sum(totals[i] for i in ids)
            for vendor_id in ids:
                result[vendor_id] = (len(ids), combined)
    return result


def annual_review(db: Session, year: int, *, for_pdf=False) -> dict:
    """One read for all outputs, with a separate screen for NEC vendors only."""
    from app.portfolio.reports import read_snapshot

    read_snapshot(db)
    currency = home_currency(db)
    threshold = nec_threshold(year) if currency == "USD" else None
    totals = _vendor_payment_totals(db, year, currency)
    vendors = (
        db.query(Vendor).filter(is_1099_vendor()).order_by(Vendor.name, Vendor.id).all()
    )
    groups = _nec_groups(vendors, totals)
    rows = []
    for vendor in vendors:
        total = totals.get(vendor.id, Decimal("0.00"))
        records, combined = groups.get(vendor.id, (1, total))
        limit = threshold if _files_nec(vendor) else None
        digits = _tin(vendor.tax_id)
        rows.append(
            dict(
                vendor_id=vendor.id,
                name=vendor.name,
                company=vendor.company,
                address=_vendor_address(vendor),
                tax_id=(
                    vendor.tax_id
                    if for_pdf
                    else ("*****" + digits[-4:] if digits else "")
                ),
                vendor_1099_type=(vendor.vendor_1099_type or "NEC").strip().upper(),
                total_paid=total,
                threshold=limit,
                threshold_records=records,
                combined_paid=combined,
                reportable=(
                    (total > 0 and combined >= limit) if limit is not None else None
                ),
                w9_on_file=bool(vendor.w9_on_file),
                year=year,
            )
        )
    flagged = [r for r in rows if r["reportable"]]
    return dict(
        year=year,
        currency=currency,
        threshold=threshold,
        vendors=rows,
        transmittal=dict(
            year=year,
            form_count=len(flagged) if threshold is not None else None,
            total_amount=(
                _q(sum(r["total_paid"] for r in flagged))
                if threshold is not None
                else None
            ),
        ),
        scope=(
            "Review only. Includes nonvoid bill payments and vendor-linked expense or cost-of-goods "
            "entries. Excludes payments booked to credit cards. Check other payment networks, "
            "eligibility, reimbursements and backup withholding at any amount. Exact matching "
            "tax IDs count together for the NEC screen. Verify separate records before filing. "
            "Other forms require box-specific review."
        ),
    )


def compute_1099_data(db: Session, year: int) -> list[dict]:
    """NEC vendors in the general payment screen, including those below it."""
    return [
        v for v in annual_review(db, year)["vendors"] if v["vendor_1099_type"] == "NEC"
    ]


def compute_1096(db: Session, year: int) -> dict:
    return annual_review(db, year)["transmittal"]


def generate_1099_nec_pdf(db: Session, year: int, vendor_id: int, payer: dict) -> bytes:
    review = annual_review(db, year, for_pdf=True)
    record = next(
        (
            r
            for r in review["vendors"]
            if r["vendor_id"] == vendor_id and r["vendor_1099_type"] == "NEC"
        ),
        None,
    )
    if record is None:
        raise ValueError("Vendor is not 1099-eligible or does not exist")
    template = _jinja_env.get_template("form_1099nec.html")
    return render_pdf(
        template.render(rec=record, payer=payer, year=year, review=review)
    )


def generate_1096_pdf(db: Session, year: int, payer: dict) -> bytes:
    review = annual_review(db, year, for_pdf=True)
    template = _jinja_env.get_template("form_1096.html")
    html_str = template.render(
        summary=review["transmittal"],
        vendors=[r for r in review["vendors"] if r["reportable"]],
        payer=payer,
        year=year,
        review=review,
    )
    return render_pdf(html_str)
