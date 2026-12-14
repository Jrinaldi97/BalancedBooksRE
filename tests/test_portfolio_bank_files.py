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
    next_page = preview_bank_file(
        f, {}, "%Y-%m-%d", None, 1, 1, first["preview_digest"]
    )
    assert (
        next_page["rows"][0]["external_id"] == "bank-b"
        and next_page["next_offset"] is None
    )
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
