"""Value-only bank previews preserve worksheet positions and all movements."""

import hashlib
from io import BytesIO
import json
import re
from zipfile import ZIP_DEFLATED, ZipFile

import pytest
from openpyxl import Workbook

from app.portfolio import bank_workbook
from app.portfolio.imports import parse_bank, preview_bank_file
from app.portfolio.models import BankObservation
from app.portfolio.service import Problem
from tests.test_balancedbooks_portfolio import portfolio as _portfolio, run

portfolio = _portfolio

MAPPING = dict(date="Date", debit="Withdrawal", credit="Deposit", reference="Check")
SHEET = "xl/worksheets/sheet1.xml"


def _book():
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Checking"
    sheet.append(["Date", "Withdrawal", "Check", "Deposit"])
    sheet.append(["2026-01-03", 14.50, "0004"])
    sheet.append([])
    sheet.append(["2026-01-04", None, None, 23.10])
    stream = BytesIO()
    workbook.save(stream)
    return stream.getvalue()


def _change(raw, transform, part=SHEET):
    stream = BytesIO()
    with ZipFile(BytesIO(raw)) as original, ZipFile(
        stream, "w", ZIP_DEFLATED
    ) as target:
        for name in original.namelist():
            data = original.read(name)
            target.writestr(name, transform(data) if name == part else data)
    return stream.getvalue()


def _dimension(reference):
    replacement = b'<dimension ref="' + reference + b'"/>' if reference else b""
    return _change(
        _book(), lambda data: re.sub(rb"<dimension [^>]+/>", replacement, data)
    )


@pytest.mark.parametrize(
    "reference", [None, b"A1", b"A1:D2", b"A1:B4", b"A1:XFD1048576"]
)
def test_preview_reads_actual_rows_and_columns_with_missing_short_or_stale_dimensions(
    tmp_path, reference
):
    source = _dimension(reference)
    path = tmp_path / "bank.XLSX"
    path.write_bytes(source)
    first = preview_bank_file(path, MAPPING, "%Y-%m-%d", None, 0, 1, None)
    assert first["source_sha256"] == hashlib.sha256(source).hexdigest()
    assert first["row_count"] == 2 and first["next_offset"] == 1
    second = preview_bank_file(
        path, MAPPING, "%Y-%m-%d", None, 1, 1, first["preview_digest"]
    )
    assert second["next_offset"] is None
    assert (
        first["totals"]
        == second["totals"]
        == dict(
            positive_rows=1,
            negative_rows=1,
            positive_cents=2310,
            negative_cents=-1450,
            net_cents=860,
        )
    )
    assert [
        (
            row["physical_row"],
            row["source_sheet"],
            row["amount_cents"],
            row["reference"],
        )
        for row in first["rows"] + second["rows"]
    ] == [(2, "Checking", -1450, "0004"), (4, "Checking", 2310, "")]


def test_older_dimension_based_preview_must_restart(tmp_path):
    source = _book()
    path = tmp_path / "bank.xlsx"
    path.write_bytes(source)
    old_settings = [
        hashlib.sha256(source).hexdigest(),
        path.name,
        MAPPING,
        "%Y-%m-%d",
        None,
    ]
    old_digest = hashlib.sha256(
        json.dumps(old_settings, sort_keys=True).encode()
    ).hexdigest()
    with pytest.raises(Problem) as error:
        preview_bank_file(path, MAPPING, "%Y-%m-%d", None, 1, 1, old_digest)
    assert error.value.code == "source_changed"


@pytest.mark.parametrize(
    "edit, code",
    [
        (
            lambda raw: raw.replace(
                b"</row>", b'<c r="E1"><f>1+1</f><v>2</v></c></row>', 1
            ),
            "formula_cell",
        ),
        (
            lambda raw: raw.replace(b"<v>23.1</v>", b"<f>22+1.1</f><v>23.1</v>"),
            "formula_cell",
        ),
        (
            lambda raw: raw.replace(
                b"<v>23.1</v>", b'<f t="array" ref="D4">1+2</f><v>3</v>'
            ),
            "formula_cell",
        ),
        (lambda raw: raw.replace(b'r="D4"', b'r="E4"'), "invalid_row"),
        (lambda raw: raw.replace(b'r="D4"', b'r="A4"'), "invalid_row"),
        (lambda raw: raw.replace(b'r="D4"', b'r="D3"'), "invalid_row"),
        (lambda raw: raw.replace(b'<row r="4">', b'<row r="2">'), "invalid_row"),
        (
            lambda raw: raw.replace(b'<row r="4">', b'<row r="20002">').replace(
                b'4" t=', b'20002" t='
            ),
            "row_limit",
        ),
        (lambda raw: b"<!DOCTYPE worksheet>" + raw, "invalid_workbook"),
    ],
)
def test_no_partial_preview_or_formula_cache_after_understated_dimensions(edit, code):
    source = _change(_dimension(b"A1:D2"), edit)
    with pytest.raises(Problem) as error:
        parse_bank(source, "bank.xlsx", MAPPING)
    assert error.value.code == code


@pytest.mark.parametrize(
    "limit, value",
    [
        ("MAX_EXPANDED_BYTES", 5_000),
        ("MAX_WHOLE_PART_BYTES", 100),
        ("MAX_MEMBERS", 3),
        ("MAX_RECORD_BYTES", 40),
        ("MAX_RECORD_ELEMENTS", 3),
        ("MAX_SHEET_ROWS", 2),
        ("MAX_METADATA_ELEMENTS", 5),
        # Four rows of four columns including the empty third row.
        ("MAX_CELLS", 15),
        ("MAX_TEXT_CHARS", 30),
    ],
)
def test_bank_workbook_limits_are_checked_before_accepting_any_rows(
    monkeypatch, limit, value
):
    source = _book()
    assert len(parse_bank(source, "bank.xlsx", MAPPING)["rows"]) == 2
    monkeypatch.setattr(bank_workbook, limit, value)
    with pytest.raises(Problem) as error:
        parse_bank(source, "bank.xlsx", MAPPING)
    assert error.value.code == "file_size"


def test_shared_string_count_and_repeated_expansion_are_bounded(monkeypatch):
    # A sheet can refer repeatedly to a single text record.
    source = _change(
        _book(),
        lambda data: data.replace(
            b"</Types>",
            b'<Override PartName="/xl/sharedStrings.xml" '
            b'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sharedStrings+xml"/></Types>',
        ),
        "[Content_Types].xml",
    )
    source = _change(
        source,
        lambda data: re.sub(
            rb't="inlineStr"><is><t>2026-01-0[34]</t></is>',
            b't="s"><v>0</v>',
            data,
        ),
    )
    stream = BytesIO(source)
    with ZipFile(stream, "a", ZIP_DEFLATED) as target:
        target.writestr(
            "xl/sharedStrings.xml",
            b'<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            b"<si><t>2026-01-05</t></si><si><t>Other</t></si></sst>",
        )
    source = stream.getvalue()
    rows = parse_bank(source, "bank.xlsx", MAPPING)["rows"]
    assert [r["date"] for r in rows] == ["2026-01-05", "2026-01-05"]
    monkeypatch.setattr(bank_workbook, "MAX_SHARED_STRINGS", 1)
    with pytest.raises(Problem) as error:
        parse_bank(source, "bank.xlsx", MAPPING)
    assert error.value.code == "file_size"
    monkeypatch.setattr(bank_workbook, "MAX_SHARED_STRINGS", 2)
    monkeypatch.setattr(
        bank_workbook, "MAX_TEXT_CHARS", sum(map(len, MAPPING.values())) + 14
    )
    with pytest.raises(Problem) as error:
        parse_bank(source, "bank.xlsx", MAPPING)
    assert error.value.code == "file_size"


def test_repreview_adds_only_the_missing_row_on_a_previously_truncated_import(
    client, portfolio
):
    db, _, account_id, _, _ = portfolio
    source = _dimension(b"A1:D2")
    response = client.post(
        "/api/portfolio/imports/preview",
        files={"file": ("export.xlsx", source)},
        data={"mapping": json.dumps(MAPPING)},
    )
    assert response.status_code == 200, response.text
    packet = response.json()
    assert packet == parse_bank(source, "export.xlsx", MAPPING)
    assert db.query(BankObservation).count() == 0
    prior = dict(packet, rows=packet["rows"][:1])
    original = run(db, "import_bank", account_id=account_id, **prior)
    complete = run(db, "import_bank", account_id=account_id, **packet)
    assert complete["duplicate_ids"] == original["observation_ids"]
    assert len(complete["observation_ids"]) == 1
    observed = db.get(BankObservation, complete["observation_ids"][0])
    assert observed.amount_cents == 2310
    assert observed.source["physical_row"] == 4
    assert observed.source["sheet"] == "Checking"
    assert observed.event_id is None
    repeat = run(db, "import_bank", account_id=account_id, **packet)
    assert repeat["observation_ids"] == []
    assert db.query(BankObservation).count() == 2


def test_workbook_zero_references_present_in_both_spreadsheet_formats():
    import xlwt

    for ext in ("xlsx", "xls"):
        stream = BytesIO()
        rows = [["Date", "Amount", "Ref", "Memo"], ["2026-01-01", 1.45, 0, 0]]
        if ext == "xlsx":
            book = Workbook()
            for row in rows:
                book.active.append(row)
        else:
            book = xlwt.Workbook()
            sheet = book.add_sheet("Bank")
            for i, row in enumerate(rows):
                for j, value in enumerate(row):
                    sheet.write(i, j, value)
        book.save(stream)
        entry = parse_bank(
            stream.getvalue(),
            "sample." + ext,
            dict(date="Date", amount="Amount", reference="Ref", description="Memo"),
        )["rows"][0]
        assert entry["reference"] == entry["description"] == "0"
