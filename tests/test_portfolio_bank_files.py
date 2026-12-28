"""Shared bank-statement reader and offline native preview."""

import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

from app.portfolio.imports import parse_bank, preview_bank_file
from app.portfolio.service import Problem
from app.services.ofx_import import parse_ofx

HEADER = b"OFXHEADER:100\nDATA:OFXSGML\nVERSION:102\nSECURITY:NONE\nENCODING:USASCII\nCHARSET:1252\n\n"
BANK = b"""<STMTRS><CURDEF>USD<BANKACCTFROM><BANKID>000000000<ACCTID>fixture-1234<ACCTTYPE>CHECKING</BANKACCTFROM>
<BANKTRANLIST><DTSTART>20260101<DTEND>20260131
<STMTTRN><TRNTYPE>DEBIT<DTPOSTED>20260131233000[-5:EST]<TRNAMT>-11.25<FITID>bank-a<NAME></NAME><MEMO>Caf\xe9<checknum>0004</STMTTRN>
<STMTTRN><TRNTYPE>CREDIT<DTPOSTED>20260105<TRNAMT>500.00<FITID>bank-b<NAME>Deposit<MEMO></MEMO></STMTTRN>
</BANKTRANLIST></STMTRS>"""


def statement(bank=BANK):
    return (
        HEADER
        + b"<OFX><BANKMSGSRSV1><STMTTRNRS>"
        + bank
        + b"</STMTTRNRS></BANKMSGSRSV1></OFX>"
    )


@pytest.mark.parametrize("ext", ["ofx", "qfx", "qbo"])
def test_native_statement_preview_preserves_date_encoding_and_identity(ext):
    content = statement()
    result = parse_bank(content, "sample." + ext, {})
    assert result["source_sha256"] == hashlib.sha256(content).hexdigest()
    assert result["statement_account"] == {
        "account_id": "fixture-1234",
        "currency": "USD",
        "account_type": "bank",
    }
    assert result["rows"][0] == {
        "date": "2026-01-31",
        "amount_cents": -1125,
        "external_id": "bank-a",
        "external_id_kind": "ofx_fitid",
        "reference": "0004",
        "description": "Café",
    }
    assert result["rows"][1]["description"] == "Deposit"
    assert parse_ofx(content)[0]["payee"] == "Café"


@pytest.mark.parametrize(
    "content",
    [
        statement(BANK + BANK),
        statement(BANK.replace(b"USD", b"CAD")),
        statement(BANK.replace(b"bank-b", b"bank-a")),
        statement(BANK.replace(b"-11.25", b"-11.255")),
        statement(
            BANK.replace(b"<TRNTYPE>DEBIT", b"<CORRECTACTION>DELETE<TRNTYPE>DEBIT")
        ),
        statement()[:-6],
    ],
)
def test_ambiguous_or_incomplete_statements_do_not_produce_import_rows(content):
    with pytest.raises(Problem):
        parse_bank(content, "statement.qfx", {})


def test_offline_preview_and_digest_continuation(tmp_path):
    f = tmp_path / "bank.qbo"
    f.write_bytes(statement())
    exe = Path(__file__).resolve().parents[1] / "balancedbooks_launcher.py"
    command = [
        sys.executable,
        str(exe),
        "--data-dir",
        str(tmp_path / "unused-books"),
        "--preview-bank-file",
        str(f),
        "--limit",
        "1",
    ]
    first = json.loads(subprocess.check_output(command))
    assert not (tmp_path / "unused-books").exists()
    assert (
        first["row_count"] == 2
        and first["next_offset"] == 1
        and len(first["rows"]) == 1
    )
    assert first["totals"] == {
        "positive_rows": 1,
        "negative_rows": 1,
        "positive_cents": 50000,
        "negative_cents": -1125,
        "net_cents": 48875,
    }
    next_page = preview_bank_file(
        f, {}, "%Y-%m-%d", None, 1, 1, first["preview_digest"]
    )
    assert (
        next_page["rows"][0]["external_id"] == "bank-b"
        and next_page["next_offset"] is None
    )
    assert next_page["totals"] == first["totals"]
    f.write_bytes(statement(BANK.replace(b"500.00", b"550.00")))
    with pytest.raises(Problem, match="preview digest"):
        preview_bank_file(f, {}, "%Y-%m-%d", None, 1, 1, first["preview_digest"])


def test_preview_routes_accept_qbo_without_column_mapping(client):
    files = {"file": ("source.qbo", statement(), "application/octet-stream")}
    response = client.post("/api/portfolio/imports/preview", files=files)
    assert response.status_code == 200, response.text
    assert response.json()["rows"][0]["description"] == "Café"
    preview = client.post("/api/bank-import/preview", files=files)
    assert preview.status_code == 200 and preview.json()["count"] == 2
    assert [t["check_number"] for t in preview.json()["transactions"]] == ["0004", None]
    bad = client.post("/api/bank-import/preview", files={"file": ("empty.qbo", b"")})
    assert bad.status_code == 400 and "empty" in bad.json()["detail"]


def test_native_utf16_csv_with_explicit_mapping():
    raw = "Posting,Change,Memo\r\n2026-02-01,-4.75,Café\r\n".encode("utf-16")
    r = parse_bank(
        raw,
        "transactions.csv",
        {"date": "Posting", "amount": "Change", "description": "Memo"},
    )
    assert (
        r["rows"][0]["description"] == "Café" and r["rows"][0]["amount_cents"] == -475
    )


def test_utf16_xml_declared_encoding_is_decoded_once():
    from xml.sax.saxutils import escape

    memo = escape("Café & décor")
    xml = f"""<?xml version="1.0" encoding="UTF-16"?>
    <OFX><BANKMSGSRSV1><STMTTRNRS><STMTRS><CURDEF>USD</CURDEF>
    <BANKACCTFROM><BANKID>123</BANKID><ACCTID>456</ACCTID><ACCTTYPE>CHECKING</ACCTTYPE></BANKACCTFROM>
    <BANKTRANLIST><DTSTART>20260101</DTSTART><DTEND>20260131</DTEND>
    <STMTTRN><TRNTYPE>DEBIT</TRNTYPE><DTPOSTED>20260107</DTPOSTED><TRNAMT>-1.23</TRNAMT>
    <FITID>one</FITID><MEMO>{memo}</MEMO></STMTTRN></BANKTRANLIST>
    </STMTRS></STMTTRNRS></BANKMSGSRSV1></OFX>"""
    preview = parse_bank(xml.encode("utf-16"), "source.qbo", {})
    assert preview["rows"][0]["description"] == "Café & décor"


@pytest.mark.parametrize("encoding", ["cp1252", "utf-8-sig", "utf-16"])
def test_web_connect_single_line_header_preserves_encoding_and_raw_hash(encoding):
    text = (
        statement().decode("cp1252").replace("\n", "").replace("Café", "Café DATA:123")
    )
    source = text.encode(encoding)
    packet = parse_bank(source, "bank.QBO", {})
    assert packet["source_sha256"] == hashlib.sha256(source).hexdigest()
    assert packet["rows"][0]["description"] == "Café DATA:123"
    assert packet["rows"][0]["reference"] == "0004"
    assert parse_ofx(source)[0]["payee"] == "Café DATA:123"


@pytest.mark.parametrize(
    "filename,delimiter,directive,encoding",
    [
        ("first.csv", ";", "", "utf-8-sig"),
        ("second.csv", ";", '"sep=;"\r\n', "utf-16"),
        ("third.csv", "\t", "sep=\t\r\n", "utf-8"),
        ("fourth.TSV", "\t", "", "cp1252"),
    ],
)
def test_delimited_statement_preserves_rows_and_exact_usd_amounts(
    filename, delimiter, directive, encoding
):
    text = directive + "\r\n".join(
        delimiter.join(row)
        for row in [
            ["Date", "Change", '"Memo, notes"', "Ref"],
            ["2026-03-01", "($1,200.00)", '"Café; details\r\ncontinued"', "0004"],
            ["2026-03-02", "+.25", "Refund", ""],
        ]
    )
    source = text.encode(encoding)
    result = parse_bank(
        source,
        filename,
        dict(date="Date", amount="Change", description="Memo, notes", reference="Ref"),
    )
    assert result["source_sha256"] == hashlib.sha256(source).hexdigest()
    a, b = result["rows"]
    assert (a["amount_cents"], b["amount_cents"]) == (-120000, 25)
    assert a["description"] == "Café; details\r\ncontinued"
    assert a["reference"] == "0004"
    assert a["physical_row"] == (3 if directive else 2)
    assert b["physical_row"] == a["physical_row"] + 2


@pytest.mark.parametrize(
    "name,raw,code",
    [
        ("a.tsv", b"Date,Change\n2026-01-01,1", "file_type"),
        ("b.csv", b"Date;Change,Memo\n2026-01-01;1,name", "invalid_header"),
        ("c.csv", b"sep=|\nDate|Change\n2026-01-01|1", "invalid_header"),
        ("d.csv", b"Date;Change\n2026-01-01;12,34", "invalid_amount"),
        ("e.csv", b"Date;Change\n2026-01-01;NaN", "invalid_amount"),
        ("f.csv", b"Date;Change\n2026-01-01;0", "zero_amount"),
        (
            "g.csv",
            b"Date;Change\n2026-01-01;1.000000000000000000000000000001",
            "invalid_amount",
        ),
        ("h.tsv", b'Date\tChange\n2026-01-01\t"1', "invalid_row"),
    ],
)
def test_ambiguous_delimiters_and_values_stop_before_import(name, raw, code):
    with pytest.raises(Problem) as refusal:
        parse_bank(raw, name, dict(date="Date", amount="Change"))
    assert refusal.value.code == code


def test_bank_preview_rejects_repeated_id_and_ambiguous_amount_columns():
    data = b"Date;Out;In;ID\n2026-01-01;12.20;;A\n2026-01-02;;12.20;A\n"
    mapping = dict(date="Date", debit="Out", credit="In", external_id="ID")
    with pytest.raises(Problem) as refusal:
        parse_bank(data, "bank.csv", mapping)
    assert refusal.value.code == "bank_identity"
    with pytest.raises(Problem) as refusal:
        parse_bank(data, "bank.csv", dict(mapping, amount="In"))
    assert refusal.value.code == "invalid_mapping"
    with pytest.raises(Problem) as refusal:
        parse_bank(data.replace(b"12.20;;", b"12.20;42;"), "bank.csv", mapping)
    assert refusal.value.code == "invalid_amount"


@pytest.mark.parametrize("extension", ["csv", "xlsx"])
def test_split_amounts_cannot_reverse_a_negative_debit_or_credit(extension):
    from io import BytesIO

    from openpyxl import Workbook

    def read(outgoing, incoming, **mapping):
        if extension == "csv":
            content = f"Date,Out,In\n2026-01-01,{outgoing},{incoming}\n".encode()
        else:
            book = Workbook()
            book.active.append(["Date", "Out", "In"])
            book.active.append(["2026-01-01", outgoing, incoming])
            stream = BytesIO()
            book.save(stream)
            content = stream.getvalue()
        data = parse_bank(content, f"bank.{extension}", dict(date="Date", **mapping))
        return data["rows"][0]["amount_cents"]

    split = dict(debit="Out", credit="In")
    assert read(12, 0, **split) == -1200
    assert read(0, 12, **split) == 1200
    assert read(-12, 0, amount="Out") == -1200
    assert read(0, -12, amount="In") == -1200
    for figures in ((-12, 0), (0, -12)):
        with pytest.raises(Problem, match="signed amount") as refusal:
            read(*figures, **split)
        assert refusal.value.code == "invalid_amount"


def _amount_statement(raw, card):
    data = statement().replace(b"-11.25", raw)
    if card:
        data = (
            data.replace(b"BANKMSGSRSV1", b"CREDITCARDMSGSRSV1")
            .replace(b"STMTTRNRS", b"CCSTMTTRNRS")
            .replace(b"STMTRS", b"CCSTMTRS")
            .replace(b"BANKACCTFROM", b"CCACCTFROM")
        )
    return data


@pytest.mark.parametrize("card", [False, True])
@pytest.mark.parametrize(
    "raw",
    [
        b"-1,250",
        b"-12,34.56",
        b"-1+2.34",
        b"-1 2.34",
        b"-1_2.34",
        b"-1\n2.34",
        b"-1.25e3",
        b"-1.25<TRNAMT>-1250.00",
    ],
)
def test_bank_and_card_amounts_cannot_be_silently_rewritten(raw, card):
    from app.services.ofx_import import UnreadableStatement, _parse_ofx_fallback

    data = _amount_statement(raw, card)
    with pytest.raises(Problem) as refusal:
        parse_bank(data, "amount.qfx", {})
    assert refusal.value.code == "invalid_statement"
    assert raw.decode() not in str(refusal.value)
    with pytest.raises(UnreadableStatement):
        parse_ofx(data)
    with pytest.raises(UnreadableStatement):
        _parse_ofx_fallback(data.decode("cp1252"))


@pytest.mark.parametrize("card", [False, True])
@pytest.mark.parametrize(
    "raw,expected",
    [
        (b"-1,250.00", -125000),
        (b"-1 250.50", -125050),
        (b"+.50", 50),
        (b"-1250", -125000),
        (b"-1250.0000", -125000),
    ],
)
def test_exact_ofx_amounts_reach_the_preview_and_legacy_reader(raw, expected, card):
    from app.services.ofx_import import _parse_ofx_fallback

    data = _amount_statement(raw, card)
    packet = parse_bank(data, "amount.qbo", {})
    assert packet["source_sha256"] == hashlib.sha256(data).hexdigest()
    assert packet["statement_account"]["account_type"] == (
        "credit_card" if card else "bank"
    )
    assert packet["rows"][0]["amount_cents"] == expected
    assert parse_ofx(data)[0]["amount"] * 100 == expected
    assert _parse_ofx_fallback(data.decode("cp1252"))[0]["amount"] * 100 == expected


def test_malformed_second_amount_cannot_import_a_partial_statement(client, db_session):
    from app.models.banking import BankAccount, BankTransaction

    account = BankAccount(name="Synthetic checking")
    db_session.add(account)
    db_session.flush()
    data = statement().replace(b"500.00", b"1,250")
    for path in ("preview", f"import/{account.id}"):
        result = client.post(
            f"/api/bank-import/{path}",
            files={"file": ("amount.ofx", data, "application/x-ofx")},
        )
        assert result.status_code == 400, result.text
        assert "1,250" not in result.text
    assert db_session.query(BankTransaction).count() == 0


@pytest.mark.parametrize(
    "source",
    [
        BANK.replace(b"<DTPOSTED>20260105", b""),
        BANK.replace(b"20260105", b"20260105<DTPOSTED>20260106"),
        BANK.replace(b"bank-b", b"bank-b<FITID>bank-c"),
        BANK.replace(b"20260105", b"2026015"),
    ],
)
def test_no_partial_or_ambiguous_ofx_transaction_metadata(source):
    from app.services.ofx_import import UnreadableStatement, _parse_ofx_fallback

    data = statement(source)
    with pytest.raises(Problem):
        parse_bank(data, "ambiguous.ofx", {})
    with pytest.raises(UnreadableStatement):
        parse_ofx(data)
    with pytest.raises(UnreadableStatement):
        _parse_ofx_fallback(data.decode("cp1252"))


def test_partial_ofx_transaction_is_not_skipped_or_repaired():
    from app.services.ofx_import import UnreadableStatement, _parse_ofx_fallback

    data = statement(BANK.replace(b"</STMTTRN>\n</BANKTRANLIST>", b"</BANKTRANLIST>"))
    with pytest.raises(Problem):
        parse_bank(data, "incomplete.qbo", {})
    with pytest.raises(UnreadableStatement):
        _parse_ofx_fallback(data.decode("cp1252"))
