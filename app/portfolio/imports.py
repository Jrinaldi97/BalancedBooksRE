"""Deterministic bank export normalization; no guessed dates or account identities."""

import codecs
import csv
import hashlib
import io
import json
import re
from datetime import datetime, date
from decimal import Decimal
from app.portfolio.service import fail, Problem


def _delimited_reader(text, *, tsv):
    """Read one explicit Excel separator or one unambiguous header separator.

    The original text stays intact, including physical line numbers and
    embedded newlines inside quoted bank descriptions.
    """
    stream = io.StringIO(text, newline="")
    skipped = 0
    while True:
        start = stream.tell()
        line = stream.readline()
        if not line:
            fail("empty_file", "The statement has no header row")
        if line.strip():
            break
        skipped += 1
    marker = line.strip(" \r\n")
    if marker.startswith('"') and marker.endswith('"'):
        marker = marker[1:-1]
    if marker[:4].lower() == "sep=":
        delimiter = marker[4:]
        if delimiter not in (",", ";", "\t"):
            fail("invalid_header", "Use comma, semicolon or tab after sep=")
        skipped += 1
    else:
        separators = set()
        quoted = False
        for char in line:
            if char == '"':
                quoted = not quoted
            elif not quoted and char in ",;\t":
                separators.add(char)
        if len(separators) != 1:
            fail(
                "invalid_header",
                "Use one unambiguous header separator (comma, semicolon or tab), or add sep=",
            )
        delimiter = separators.pop()
        stream.seek(start)
    if tsv and delimiter != "\t":
        fail("file_type", "A .tsv statement needs a tab-separated header")
    return csv.reader(stream, delimiter=delimiter, strict=True), skipped


def _money(value, row_number):
    """Require explicit USD formatting. Never read decimal comma 12,34 as $1,234."""
    text = str(value if value is not None else "").strip()
    if not text:
        return 0  # unused side of a separate credit/debit pair
    if text.startswith("(") and text.endswith(")"):
        text = "-" + text[1:-1]
    text = re.sub(r"^([+-]?)\$\s*", r"\1", text)
    if not re.fullmatch(
        r"[+-]?(?:(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)(?:\.[0-9]*)?|\.[0-9]+)",
        text,
    ):
        fail(
            "invalid_amount",
            f"Row {row_number}: use a decimal point and only thousands-grouping commas",
        )
    number = Decimal(text.replace(",", ""))
    if (
        number.copy_abs() > Decimal("999999999999.99")
        or len(text.partition(".")[2].rstrip("0")) > 2
    ):
        fail(
            "invalid_amount",
            f"Row {row_number}: USD amount must be in range and exact to cents",
        )
    return int(number * 100)


def parse_bank(content, filename, mapping, date_format="%Y-%m-%d", sheet=None):
    if len(content) > 25 * 1024 * 1024:
        fail("file_size", "Bank import limit is 25 MB per file")
    if filename.lower().endswith((".ofx", ".qfx", ".qbo")):
        if mapping or sheet:
            fail(
                "invalid_mapping",
                "OFX fields are named by the bank. Omit sheet and column mapping.",
            )
        return _portfolio_ofx(content, filename)
    if (
        not isinstance(mapping, dict)
        or not mapping.get("date")
        or not (mapping.get("amount") or mapping.get("credit") or mapping.get("debit"))
        or (mapping.get("amount") and (mapping.get("credit") or mapping.get("debit")))
    ):
        fail(
            "invalid_mapping",
            "Map a date and an amount or debit/credit column explicitly",
        )
    if any(
        key
        not in {
            "date",
            "amount",
            "debit",
            "credit",
            "description",
            "reference",
            "external_id",
            "payment_rail",
        }
        or not isinstance(column, str)
        or not column
        for key, column in mapping.items()
    ):
        fail("invalid_mapping", "Use supported fields and explicit column names")
    source_sheet = None
    physical_rows = []
    if filename.lower().endswith(".xls"):
        from app.portfolio.legacy_xls import xls_rows

        source_sheet, raw_rows = xls_rows(content, sheet)
        headers = raw_rows[0] if raw_rows else []
        rows = [dict(zip([str(h or "") for h in headers], row)) for row in raw_rows[1:]]
        physical_rows = list(range(2, len(rows) + 2))
    elif filename.lower().endswith(".xlsx"):
        from openpyxl import load_workbook

        if not content.startswith(b"PK\x03\x04"):
            fail("file_type", "The .xlsx filename must contain an XLSX ZIP workbook")
        from zipfile import BadZipFile, ZipFile
        from openpyxl.utils.exceptions import InvalidFileException

        try:
            with ZipFile(io.BytesIO(content)) as archive:
                if (
                    sum(item.file_size for item in archive.infolist())
                    > 100 * 1024 * 1024
                ):
                    fail("file_size", "Split workbooks larger than 100 MB uncompressed")
                if any(item.flag_bits & 1 for item in archive.infolist()):
                    fail("encrypted_workbook", "Export unencrypted workbook values")
            book = load_workbook(io.BytesIO(content), read_only=True, data_only=False)
        except Problem:
            raise
        except (
            BadZipFile,
            InvalidFileException,
            KeyError,
            ValueError,
            OSError,
            SyntaxError,
        ):
            fail("invalid_workbook", "The XLSX workbook is corrupt or unsupported")
        try:
            if sheet is None and len(book.sheetnames) != 1:
                fail(
                    "sheet_required",
                    "Select an explicit sheet from a multi-sheet export",
                )
            ws = book[sheet] if sheet else book.active
            iterator = ws.iter_rows(values_only=True)
            headers = next(iterator, None)
            if not headers:
                fail("empty_file", "Spreadsheet has no header row")
            rows = []
            for row in iterator:
                if len(rows) >= 20000:
                    fail(
                        "row_limit",
                        "Split exports into files of at most 20,000 data rows",
                    )
                if any(
                    isinstance(value, str) and value.startswith("=") for value in row
                ):
                    fail(
                        "formula_cell", "XLSX contains formulas; export values instead"
                    )
                rows.append(dict(zip([str(h or "") for h in headers], row)))
            physical_rows = list(range(2, len(rows) + 2))
            source_sheet = ws.title
        except Problem:
            raise
        except (
            BadZipFile,
            InvalidFileException,
            KeyError,
            ValueError,
            OSError,
            SyntaxError,
        ):
            fail(
                "invalid_workbook",
                "The XLSX workbook is corrupt or has no selected sheet",
            )
        finally:
            book.close()
    elif filename.lower().endswith((".csv", ".tsv")):
        if content.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
            try:
                text = content.decode("utf-16")
            except UnicodeDecodeError:
                fail("file_type", "The UTF-16 CSV encoding is incomplete")
        else:
            try:
                text = content.decode("utf-8-sig")
            except UnicodeDecodeError:
                try:
                    text = content.decode("cp1252")
                except UnicodeDecodeError:
                    fail("file_type", "Use a UTF-8, UTF-16 or Windows-1252 CSV export")
        if (
            content.startswith((b"PK\x03\x04", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"))
            or "\0" in text
        ):
            fail("file_type", "Use a plain text CSV or TSV bank export")
        reader, preamble = _delimited_reader(
            text, tsv=filename.lower().endswith(".tsv")
        )
        try:
            headers = next(reader, [])
        except csv.Error:
            fail("invalid_row", "The CSV header could not be read")
        rows = []
        while True:
            physical_start = preamble + reader.line_num + 1
            try:
                row = next(reader, None)
            except csv.Error:
                fail("invalid_row", f"CSV row {physical_start} could not be read")
            if row is None:
                break
            if not row:
                continue
            if len(row) > len(headers):
                fail(
                    "invalid_row",
                    f"CSV row {physical_start} has more values than headers",
                )
            if len(rows) >= 20000:
                fail(
                    "row_limit", "Split exports into files of at most 20,000 data rows"
                )
            rows.append(dict(zip(headers, row)))
            physical_rows.append(physical_start)
    else:
        fail(
            "file_type",
            "Import CSV, TSV, XLSX, BIFF XLS, OFX, QFX or QBO exports; link PDF statements as supporting documents",
        )
    header_names = [str(h or "") for h in headers]
    named_headers = [h for h in header_names if h]
    if not headers or len(named_headers) != len(set(named_headers)):
        fail("invalid_header", "Use one header row with unique column names")
    if any(column not in header_names for column in mapping.values()):
        fail("missing_column", "A mapped column is missing from the header row")
    if len(rows) > 20000:
        fail("row_limit", "Split exports into files of at most 20,000 rows")

    result = []
    seen_ids = set()
    for number, row in zip(physical_rows, rows, strict=True):
        if all(v is None or str(v).strip() == "" for v in row.values()):
            continue

        def cell(key, default=""):
            column = mapping.get(key)
            if column and column not in row:
                fail("missing_column", f"Column {column} is missing")
            value = row.get(column, default)
            if isinstance(value, str) and value.startswith("="):
                fail(
                    "formula_cell",
                    f"Row {number} contains an unevaluated formula; export values instead",
                )
            return value

        raw = cell("date")
        try:
            day = (
                raw.date()
                if isinstance(raw, datetime)
                else (
                    raw
                    if isinstance(raw, date)
                    else datetime.strptime(str(raw).strip(), date_format).date()
                )
            )
        except ValueError:
            fail("invalid_date", f"Row {number}: date does not match {date_format}")
        if mapping.get("amount"):
            amount = _money(cell("amount"), number)
        else:
            credit = _money(cell("credit"), number)
            debit = _money(cell("debit"), number)
            if credit < 0 or debit < 0:
                fail(
                    "invalid_amount",
                    f"Row {number}: use nonnegative debit and credit columns "
                    "or map a single signed amount column",
                )
            if credit and debit:
                fail("invalid_amount", f"Row {number} has both a credit and a debit")
            amount = credit - debit
        if not amount:
            fail("zero_amount", f"Row {number} has no movement")
        external_id = cell("external_id")
        if external_id not in ("", None):
            external_id = str(external_id)
            if external_id != external_id.strip() or external_id in seen_ids:
                fail(
                    "bank_identity",
                    f"Row {number}: use unique transaction IDs without surrounding spaces",
                )
            seen_ids.add(external_id)
        else:
            external_id = None
        rail = str(cell("payment_rail") or "").strip() or None
        if rail is not None:
            from app.portfolio.payment_rails import PAYMENT_RAILS

            if rail not in PAYMENT_RAILS:
                fail(
                    "invalid_payment_rail",
                    f"Row {number}: use an exact Payment Rail option",
                )
        result.append(
            {
                **({"payment_rail": rail} if rail is not None else {}),
                "physical_row": number,
                "source_sheet": source_sheet,
                "date": day.isoformat(),
                "amount_cents": amount,
                "description": str(cell("description") or ""),
                "reference": str(cell("reference") or ""),
                "external_id": external_id,
            }
        )
    if not result:
        fail("empty_file", "No bank transactions found")
    return {
        "source_name": filename,
        "source_sha256": hashlib.sha256(content).hexdigest(),
        "rows": result,
    }


def _portfolio_ofx(content, filename):
    from app.services.ofx_import import UnreadableStatement, read_statement

    try:
        account, transactions = read_statement(content, portfolio=True)
    except UnreadableStatement as exc:
        fail("invalid_statement", exc.user_text)
    if not transactions:
        fail("empty_file", "No bank transactions found")
    if len(transactions) > 20000:
        fail("row_limit", "Split exports into files of at most 20,000 transactions")
    rows = []
    seen = set()
    for txn in transactions:
        amount = txn["amount"]
        cents = int(amount * 100)
        if (
            amount != Decimal(cents).scaleb(-2)
            or abs(cents) > 99999999999999
            or not cents
        ):
            fail(
                "invalid_amount",
                "Each OFX movement must be nonzero and exactly representable in USD cents",
            )
        ident = txn["fitid"]
        if not ident or ident in seen:
            fail(
                "bank_identity",
                "Each transaction in one OFX statement needs a unique FITID",
            )
        seen.add(ident)
        description = " · ".join(
            dict.fromkeys(v for v in (txn["payee"], txn["memo"]) if v)
        )
        rows.append(
            {
                "date": txn["date"].isoformat(),
                "amount_cents": cents,
                "description": description,
                "reference": txn["check_number"],
                "external_id": ident,
                "external_id_kind": "ofx_fitid",
            }
        )
    return {
        "source_name": filename,
        "source_sha256": hashlib.sha256(content).hexdigest(),
        "statement_account": account,
        "rows": rows,
    }


def preview_bank_file(
    path, mapping, date_format, sheet, offset, limit, expected_preview_digest
):
    """Read a caller-selected regular file and return one page without opening company books."""
    if offset < 0 or not 1 <= limit <= 200:
        fail("page_bounds", "Use a nonnegative offset and a limit of 1 to 200")
    if not path.is_file():
        fail("file_type", "Select a regular bank export file")
    with path.open("rb") as stream:
        content = stream.read(25 * 1024 * 1024 + 1)
    packet = parse_bank(content, path.name, mapping, date_format, sheet)
    # A workbook may contain several sheets with identical bytes and distinct
    # activity. The same CSV can also be normalized under different mappings.
    settings = [packet["source_sha256"], path.name, mapping, date_format, sheet]
    preview_digest = hashlib.sha256(
        json.dumps(settings, sort_keys=True).encode()
    ).hexdigest()
    if (
        offset or expected_preview_digest is not None
    ) and preview_digest != expected_preview_digest:
        fail(
            "source_changed",
            "Continue with the first page's preview digest, source file and parsing options",
        )
    rows = packet["rows"]
    amounts = [row["amount_cents"] for row in rows]
    return {
        **packet,
        "rows": rows[offset : offset + limit],
        "offset": offset,
        "preview_digest": preview_digest,
        "row_count": len(rows),
        "totals": {
            "positive_rows": sum(n > 0 for n in amounts),
            "negative_rows": sum(n < 0 for n in amounts),
            "positive_cents": sum(n for n in amounts if n > 0),
            "negative_cents": sum(n for n in amounts if n < 0),
            "net_cents": sum(amounts),
        },
        "next_offset": offset + limit if offset + limit < len(rows) else None,
    }
