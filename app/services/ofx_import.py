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
from app.services.bank_identity import check_key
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


class ConflictingBankIdentity(DataProblem):
    """A known transaction identifier contradicts the bank's other facts."""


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
    if not amount.is_finite() or amount.copy_abs() > _MAX_AMOUNT:
        raise _unreadable(None, "amount is not an ordinary finite number")
    if not amount or amount != amount.quantize(Decimal("0.01")):
        raise UnreadableStatement(
            "Each bank movement must be nonzero and exactly representable in cents."
        )
    return amount


def _ofx_amount(raw: str) -> Decimal:
    """Validate the original TRNAMT before ofxparse can reinterpret punctuation.

    A comma without a decimal point can mean either grouping or a decimal
    separator. For instance, ofxparse reads 1,250 as 1.250. Require an
    explicit decimal point for grouped amounts instead of guessing a scale.
    """
    text = raw.strip()
    if not re.fullmatch(
        r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+|"
        r"[0-9]{1,3}(?:(?:,[0-9]{3})+|(?: [0-9]{3})+)\.[0-9]+)",
        text,
    ):
        raise UnreadableStatement(
            "An OFX transaction amount is ambiguous or malformed. "
            "Use a decimal point and complete groups of thousands."
        )
    return _clean_amount(text.replace(",", "").replace(" ", ""))


def legacy_check_number(value):
    """The legacy bank feed has a 50-character field. Never truncate a number."""
    text = str(value or "").strip()
    return text if 0 < len(text) <= 50 else None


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
    content = content.rstrip(b"\0")
    if not content.strip():
        raise UnreadableStatement(EMPTY_TEXT)
    if b"\0" in content or content.lstrip().startswith(b"%PDF"):
        raise UnreadableStatement()
    # Some Web Connect files concatenate all OFX 1.x header fields. Split
    # only the header, before ofxparse selects the bank's byte encoding.
    # This must never rewrite a transaction memo or an OFX 2 XML document.
    start = content.find(b"<")
    if start > 0:
        header = content[:start]
        if (
            header.lstrip().upper().startswith(b"OFXHEADER:")
            and b"\r" not in header
            and b"\n" not in header
        ):
            header = (
                re.sub(
                    rb"(?=DATA:|VERSION:|SECURITY:|ENCODING:|CHARSET:|COMPRESSION:|OLDFILEUID:|NEWFILEUID:)",
                    b"\n",
                    header.strip(),
                    flags=re.I,
                )
                + b"\n\n"
            )
        if text is not None:
            header = re.sub(rb"(?im)^ENCODING:[^\r\n]*", b"ENCODING:UTF-8", header)
        content = header + content[start:]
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

    class StatementParser(OfxParser):
        @classmethod
        def toDecimal(cls, tag):
            if tag.name == "trnamt":
                return _ofx_amount(tag.get_text())
            return super().toDecimal(tag)  # balances can be zero

        @classmethod
        def parseTransaction(cls, tag):
            amounts = tag.find_all("trnamt", limit=2)
            if len(amounts) != 1 or amounts[0].string is None:
                raise UnreadableStatement("Each OFX transaction needs one amount.")
            dates = tag.find_all("dtposted", limit=2)
            if len(dates) != 1 or not re.match(
                r"^[0-9]{8}", dates[0].get_text(strip=True)
            ):
                raise UnreadableStatement(
                    "Each OFX transaction needs one posting date."
                )
            if len(tag.find_all("fitid", limit=2)) > 1:
                raise UnreadableStatement("An OFX transaction has multiple bank IDs.")
            if portfolio and any(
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
            if not portfolio:
                return txn
            # Preserve the local bank posting day. The library converts to UTC,
            # which can shift an evening or midnight posting across month end.
            from datetime import datetime

            txn.date = datetime.strptime(dates[0].get_text(strip=True)[:8], "%Y%m%d")
            return txn

    try:
        data = _statement_bytes(content)
        parsed = StatementParser.parse(BytesIO(data))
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
                        "check_number": (
                            (txn.checknum or "")
                            if portfolio
                            else legacy_check_number(txn.checknum)
                        ),
                        "type": txn.type or "",
                    }
                )
        if (not txns or portfolio) and not re.search(rb"</OFX\s*>", data, re.I):
            raise UnreadableStatement(
                "The OFX statement is incomplete. Export the complete file."
            )
        if portfolio and any(
            len(txns) != len(re.findall(token, data, re.I))
            for token in (rb"<STMTTRN\s*>", rb"</STMTTRN\s*>")
        ):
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
    txn_blocks = re.findall(r"<STMTTRN>(.*?)</STMTTRN>", content, re.DOTALL | re.I)
    if len(txn_blocks) != len(re.findall(r"<STMTTRN\s*>", content, re.I)):
        raise UnreadableStatement("An OFX transaction is incomplete.")
    for block in txn_blocks:
        if len(re.findall(r"<DTPOSTED>", block, re.I)) != 1:
            raise UnreadableStatement("Each OFX transaction needs one posting date.")
        if len(re.findall(r"<FITID>", block, re.I)) > 1:
            raise UnreadableStatement("An OFX transaction has multiple bank IDs.")
        fitid = _extract_tag(block, "FITID")
        dt = _extract_tag(block, "DTPOSTED")
        amounts = re.findall(r"<TRNAMT>([^<]*)", block, flags=re.I)
        if len(amounts) != 1:
            raise UnreadableStatement("Each OFX transaction needs one amount.")
        amount = _ofx_amount(amounts[0])
        name = _extract_tag(block, "NAME")
        memo = _extract_tag(block, "MEMO")

        if not re.match(r"^[0-9]{8}", dt):
            raise UnreadableStatement("Each OFX transaction needs one posting date.")
        try:
            txn_date = date(int(dt[:4]), int(dt[4:6]), int(dt[6:8]))
        except (ValueError, InvalidOperation) as exc:
            raise _unreadable(exc) from None
        transactions.append(
            {
                "fitid": fitid or "",
                "date": txn_date,
                "amount": amount,
                "payee": name or memo or "",
                "memo": memo or "",
                "check_number": legacy_check_number(_extract_tag(block, "CHECKNUM")),
                "type": "",
            }
        )
    return transactions


def _extract_tag(block: str, tag: str) -> str:
    """Extract value from OFX tag."""
    match = re.search(rf"<{tag}>([^<\n]+)", block, flags=re.I)
    return match.group(1).strip() if match else ""


def import_transactions(
    db: Session,
    bank_account_id: int,
    transactions: list[dict],
    import_source: str = "ofx",
    *,
    commit: bool = True,
) -> dict:
    """Import parsed transactions, deduplicating by FITID.

    Shared by the OFX upload path and the SimpleFIN feed (which passes
    import_source="simplefin" and SimpleFIN transaction ids as fitids).
    """
    new_rows = []
    skipped = 0
    ids = {txn.get("fitid") for txn in transactions}
    if any(
        not isinstance(ident, str) or not ident or ident != ident.strip()
        for ident in ids
    ):
        raise ConflictingBankIdentity(
            "Each posted transaction needs a stable ID without surrounding spaces."
        )
    ids = sorted(ids)
    known = {}
    for start in range(0, len(ids), 500):
        existing = db.query(BankTransaction).filter(
            BankTransaction.bank_account_id == bank_account_id,
            BankTransaction.import_id.in_(ids[start : start + 500]),
        )
        for row in existing:
            if row.import_id in known:
                raise ConflictingBankIdentity(
                    "A bank transaction ID already identifies several historical rows. "
                    "Review the existing records before retrying."
                )
            known[row.import_id] = row

    for txn in transactions:
        fitid = txn["fitid"]
        try:
            amount = _clean_amount(txn["amount"])
        except UnreadableStatement as problem:
            raise ConflictingBankIdentity(problem.user_text) from None
        number = legacy_check_number(txn.get("check_number"))
        prior = known.get(fitid)
        if prior:
            if (
                prior.date != txn["date"]
                or prior.amount != amount
                or (prior.payee or "").strip() != (txn.get("payee") or "").strip()
                or (prior.description or "").strip() != (txn.get("memo") or "").strip()
                or (
                    number
                    and prior.check_number
                    and check_key(number) != check_key(prior.check_number)
                )
            ):
                raise ConflictingBankIdentity(
                    "One bank transaction ID has conflicting dates, amounts, payees, memos or check numbers. "
                    "Verify the account and source before retrying."
                )
            skipped += 1
            continue

        bt = BankTransaction(
            bank_account_id=bank_account_id,
            date=txn["date"],
            amount=amount,
            payee=txn.get("payee", ""),
            description=txn.get("memo", ""),
            check_number=number,
            import_id=fitid,
            import_source=import_source,
            match_status="unmatched",
        )
        new_rows.append(bt)
        known[fitid] = bt

    matched = finish_statement_import(db, bank_account_id, new_rows, commit=commit)
    return {
        "imported": len(new_rows),
        "skipped": skipped,
        "matched": matched,
        "total": len(transactions),
    }


def finish_statement_import(db, bank_account_id, new_rows, *, commit=True):
    """Stage a whole statement, including rules and matches, in one transaction.

    A late failure must not leave imported rows behind a failed upload or
    clear the corresponding ledger lines. Feed sync commits all its accounts
    together with its sync timestamp.
    """
    if not new_rows:
        return 0
    try:
        db.add_all(new_rows)
        db.flush()
        apply_bank_rules(db, bank_account_id, commit=False)
        matched = _auto_match_new(db, bank_account_id)
        if commit:
            db.commit()
        else:
            db.flush()
        return matched
    except Exception:
        db.rollback()
        raise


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
    return auto_match(db, ba, rows)
