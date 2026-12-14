# ============================================================================
# OFX/QFX Import Service — parse bank feeds from OFX/QFX files
# Feature 18: Import, dedup by FITID, preview → confirm → auto-match
# ============================================================================

import logging
import re
from datetime import date
from decimal import Decimal, InvalidOperation
from io import BytesIO

from sqlalchemy.orm import Session

from app.models.banking import BankTransaction
from app.services.bank_rules_engine import apply_bank_rules
from app.services.safe_errors import DataProblem

logger = logging.getLogger(__name__)

UNREADABLE_TEXT = (
    "That file isn't a bank statement this can read: "
    "an OFX, QFX, QBO or CSV export from the bank."
)
EMPTY_TEXT = "The file is empty — there is nothing to import."

# What ofxparse raises on a file that isn't OFX, found by feeding it junk,
# truncations and corrupted statements (SlowBooks-Pro-Testing#101): its own
# OfxParserException, ValueError (a header line without a colon; also
# UnicodeDecodeError), IndexError / LookupError (a cut-off header, an
# unknown CHARSET), TypeError and AttributeError (missing aggregates), and
# UnboundLocalError (no ENCODING). The net is cast only around the library
# call, so a bug in our own code still surfaces as one.
_OFX_FAILURES = (
    ValueError,
    LookupError,
    TypeError,
    AttributeError,
    UnboundLocalError,
    ArithmeticError,  # decimal.InvalidOperation on a mangled amount
)

# A statement amount has to be an ordinary finite number we can store and
# turn into JSON for the preview. NaN, Infinity and an absurd magnitude like
# <TRNAMT>1e999999999 parse into a Decimal ofxparse hands back without
# complaint, but float() of them is inf/nan and the preview's json.dumps
# then 500s (Testing#101). A real bank line is well under this bound.
_MAX_AMOUNT = Decimal("1e12")


class UnreadableStatement(DataProblem):
    """The uploaded bank file can't be read as a statement."""

    def __init__(self, user_text: str = UNREADABLE_TEXT):
        super().__init__(user_text)


def _unreadable(exc: BaseException | None, reason: str = "") -> UnreadableStatement:
    # The exception's class only: its text can quote the file.
    logger.info(
        "bank file unreadable as OFX: %s",
        type(exc).__name__ if exc is not None else reason,
    )
    return UnreadableStatement()


def _clean_amount(raw) -> Decimal:
    """A statement amount as a Decimal, or UnreadableStatement for one that
    can't be stored or turned into JSON: a non-number, NaN, Infinity, or an
    absurd magnitude like <TRNAMT>1e999999999 (Testing#101)."""
    try:
        amount = Decimal(str(raw))
    except InvalidOperation as exc:
        raise _unreadable(exc, "amount is not a number") from None
    if not amount.is_finite() or abs(amount) > _MAX_AMOUNT:
        raise _unreadable(None, "amount is not an ordinary finite number")
    return amount


def _statement_bytes(content):
    """Keep single-byte bank exports in the encoding declared by their OFX header."""
    import codecs

    text = content if isinstance(content, str) else None
    if text is None:
        for marker, codec in (
            (codecs.BOM_UTF8, "utf-8-sig"),
            (codecs.BOM_UTF16_LE, "utf-16"),
            (codecs.BOM_UTF16_BE, "utf-16"),
        ):
            if content.startswith(marker):
                text = content.decode(codec)
                break
    if text is not None:
        content = text.encode("utf-8")
        content = re.sub(rb"(?im)^ENCODING:[^\r\n]*", b"ENCODING:UTF-8", content)
    content = content.rstrip(b"\0")
    if not content.strip():
        raise UnreadableStatement(EMPTY_TEXT)
    if b"\0" in content or content.lstrip().startswith(b"%PDF"):
        raise UnreadableStatement()
    # OFX 2 XML omits the older SGML encoding headers. ofxparse otherwise reads
    # XML as ASCII. Respect a declared XML encoding before passing it UTF-8.
    if content.lstrip().startswith(b"<"):
        xml = re.match(
            rb"""\s*<\?xml[^?]*?encoding=["']([a-zA-Z0-9._-]+)["']""", content, re.I
        )
        encoding = xml[1].decode("ascii") if xml and text is None else "utf-8"
        content = b"ENCODING:UTF-8\n\n" + content.decode(encoding).encode("utf-8")
    return re.sub(rb"<(NAME|MEMO)>\s*</\1>", b"", content, flags=re.I)


def read_statement(content, *, portfolio=False):
    from ofxparse import OfxParser
    from ofxparse.ofxparse import AccountType, OfxParserException
    from bs4 import ParserRejectedMarkup

    class PortfolioParser(OfxParser):
        @classmethod
        def parseTransaction(cls, tag):
            if any(
                tag.find(name) is not None
                for name in (
                    "correctfitid",
                    "correctaction",
                    "currency",
                    "origcurrency",
                )
            ):
                raise UnreadableStatement(
                    "Review OFX corrections and currency overrides separately."
                )
            txn = super().parseTransaction(tag)
            # Preserve the local bank posting day. The library converts to UTC,
            # which can shift an evening or midnight posting across month end.
            from datetime import datetime

            txn.date = datetime.strptime(
                tag.find("dtposted").get_text(strip=True)[:8], "%Y%m%d"
            )
            return txn

    parser = PortfolioParser if portfolio else OfxParser
    try:
        data = _statement_bytes(content)
        parsed = parser.parse(BytesIO(data))
        if not parsed.accounts:
            raise UnreadableStatement()
        if portfolio and len(parsed.accounts) != 1:
            raise UnreadableStatement(
                "Export one bank or credit-card account per statement file."
            )
        txns = []
        identity = {}
        for acct in parsed.accounts:
            if portfolio:
                if (
                    acct.type not in (AccountType.Bank, AccountType.CreditCard)
                    or not acct.account_id
                    or (acct.curdef or "").upper() != "USD"
                    or (getattr(parsed, "status", {}).get("code", 0) != 0)
                ):
                    raise UnreadableStatement(
                        "Choose a successful USD bank or credit-card statement with an account identifier."
                    )
                identity = {
                    "account_id": acct.account_id,
                    "currency": "USD",
                    "account_type": (
                        "bank" if acct.type == AccountType.Bank else "credit_card"
                    ),
                }
            for txn in acct.statement.transactions:
                amount = _clean_amount(txn.amount)
                if txn.date is None:
                    raise UnreadableStatement(
                        "A posted transaction has no usable date."
                    )
                txns.append(
                    {
                        "fitid": txn.id,
                        "date": txn.date.date(),
                        "amount": amount,
                        "payee": txn.payee or txn.memo or "",
                        "memo": txn.memo or "",
                        "check_number": txn.checknum or "",
                        "type": txn.type or "",
                    }
                )
        if (not txns or portfolio) and not re.search(rb"</OFX\s*>", data, re.I):
            raise UnreadableStatement(
                "The OFX statement is incomplete. Export the complete file."
            )
        if portfolio and len(txns) != len(re.findall(rb"<STMTTRN\s*>", data, re.I)):
            raise UnreadableStatement(
                "Some transaction records could not be included in this statement."
            )
        return identity, txns
    except UnreadableStatement:
        raise
    except (OfxParserException, ParserRejectedMarkup, *_OFX_FAILURES) as exc:
        raise _unreadable(exc) from None


def parse_ofx(content):
    """Parse OFX, QFX and QBO bank exports using their declared encoding."""
    try:
        return read_statement(content)[1]
    except ImportError:
        if isinstance(content, bytes):
            content = content.decode("latin-1")
        return _parse_ofx_fallback(content)


def _parse_ofx_fallback(content: str) -> list[dict]:
    """Simple OFX text parser, for a build without ofxparse."""
    transactions = []
    txn_blocks = re.findall(r"<STMTTRN>(.*?)</STMTTRN>", content, re.DOTALL)
    for block in txn_blocks:
        fitid = _extract_tag(block, "FITID")
        dt = _extract_tag(block, "DTPOSTED")
        amt = _extract_tag(block, "TRNAMT")
        name = _extract_tag(block, "NAME")
        memo = _extract_tag(block, "MEMO")

        if dt and amt:
            try:
                txn_date = date(int(dt[:4]), int(dt[4:6]), int(dt[6:8]))
            except (ValueError, InvalidOperation) as exc:
                raise _unreadable(exc) from None
            amount = _clean_amount(amt)
            transactions.append(
                {
                    "fitid": fitid or "",
                    "date": txn_date,
                    "amount": amount,
                    "payee": name or "",
                    "memo": memo or "",
                    "type": "",
                }
            )
    return transactions


def _extract_tag(block: str, tag: str) -> str:
    """Extract value from OFX tag."""
    match = re.search(rf"<{tag}>([^<\n]+)", block)
    return match.group(1).strip() if match else ""


def import_transactions(
    db: Session,
    bank_account_id: int,
    transactions: list[dict],
    import_source: str = "ofx",
) -> dict:
    """Import parsed transactions, deduplicating by FITID.

    Shared by the OFX upload path and the SimpleFIN feed (which passes
    import_source="simplefin" and SimpleFIN transaction ids as fitids).
    """
    imported = 0
    skipped = 0

    for txn in transactions:
        fitid = txn.get("fitid", "")

        # Dedup by FITID
        if fitid:
            existing = (
                db.query(BankTransaction)
                .filter(
                    BankTransaction.bank_account_id == bank_account_id,
                    BankTransaction.import_id == fitid,
                )
                .first()
            )
            if existing:
                skipped += 1
                continue

        bt = BankTransaction(
            bank_account_id=bank_account_id,
            date=txn["date"],
            amount=txn["amount"],
            payee=txn.get("payee", ""),
            description=txn.get("memo", ""),
            check_number=txn.get("check_number") or None,
            import_id=fitid,
            import_source=import_source,
            match_status="unmatched",
        )
        db.add(bt)
        imported += 1

    db.commit()

    matched = 0
    if imported > 0:
        # rules suggest a category; then each new line looks for the one
        # posting the ledger already has for it (issue #114)
        apply_bank_rules(db, bank_account_id)
        matched = _auto_match_new(db, bank_account_id)

    return {
        "imported": imported,
        "skipped": skipped,
        "matched": matched,
        "total": len(transactions),
    }


def _auto_match_new(db: Session, bank_account_id: int) -> int:
    from app.models.banking import BankAccount
    from app.services.bank_matching import auto_match

    ba = db.query(BankAccount).filter(BankAccount.id == bank_account_id).first()
    if not ba:
        return 0
    rows = (
        db.query(BankTransaction)
        .filter(
            BankTransaction.bank_account_id == bank_account_id,
            BankTransaction.match_status == "unmatched",
        )
        .all()
    )
    n = auto_match(db, ba, rows)
    if n:
        db.commit()
    return n
