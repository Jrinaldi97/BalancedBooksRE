"""Registered evidence checks never approve spreadsheet formula results."""

import asyncio
from datetime import date
from hashlib import sha256
from io import BytesIO
import json
import re

from openpyxl import Workbook
import pytest

from app.portfolio import mcp_server
from app.portfolio.bank_sources import audit
from app.portfolio.bank_workbook import xlsx_rows
from app.portfolio.service import Problem
from app.portfolio.workbook_check import check
from tests.test_balancedbooks_portfolio import portfolio as _portfolio, run
from tests.test_portfolio_bank_workbook import _change

portfolio = _portfolio


@pytest.fixture
def evidence(portfolio, tmp_path):
    db, _, bank, *_ = portfolio
    wb = Workbook()
    sheet = wb.active
    sheet.title = "Activity"
    sheet.append(["Private workpaper"])
    sheet.append(["Day", "Out", "In", "Net", "Memo"])
    sheet.append([date(2026, 1, 7), 10.25, 0, "=C3-B3", "Private memo"])
    sheet.append([])
    sheet.append(["2026-01-08", None, "=50+3", "=C5-B5"])
    sheet.append(["2026-01-09", None, 22.01, "=C6-B6"])
    sheet.append(["2026-01-10", None, 63.25, "=C7-B7"])
    sheet.append(["Adjustment", None, "=C7", None])
    buf = BytesIO()
    wb.save(buf)
    # Even a formula with a matching numeric cache cannot count as evidence.
    raw = _change(
        buf.getvalue(),
        lambda x: re.sub(
            rb"<dimension [^>]+/>", b'<dimension ref="A1:D3"/>', x
        ).replace(b"<f>50+3</f><v></v>", b"<f>50+3</f><v>53</v>"),
    )
    path = tmp_path / "private-source.xlsx"
    path.write_bytes(raw)
    digest = sha256(raw).hexdigest()
    run(
        db,
        "attach_document",
        code="S",
        title="Private",
        locator=str(path),
        sha256=digest,
    )
    run(
        db,
        "import_bank",
        account_id=bank,
        source_name=path.name,
        source_sha256=digest,
        rows=[
            dict(
                date=f"2026-01-{day:02d}",
                source_sheet="Activity",
                physical_row=number,
                amount_cents=amount,
            )
            for number, day, amount in [
                (3, 7, -1025),
                (5, 8, 5300),
                (6, 9, 2202),
                (7, 9, 6325),
                (9, 11, 201),
            ]
        ],
    )
    inventory = audit(db, account_id=bank)
    loc = inventory["rows"][0]["registered_locations"][0]
    kw = dict(
        account_id=bank,
        location_id=loc["location_id"],
        source_sheet="Activity",
        source_sha256=digest,
        header_row=2,
        date_column="Day",
        debit_column="Out",
        credit_column="In",
        expected_book_digest=inventory["book_digest"],
    )
    return db, path, kw


def test_check_only_literal_mapped_values_and_preserve_source(evidence):
    db, path, kw = evidence
    with pytest.raises(Problem, match="formula"):
        xlsx_rows(path.read_bytes(), "Activity")
    result = check(db, **kw)
    assert result["stored_rows"] == 5 and result["worksheet_data_rows"] == 5
    assert result["classification_counts"] == dict(
        date_and_amount_match=1, review=3, worksheet_only=1, no_data_row=1
    )
    assert result["reason_counts"] == dict(
        amount_formula_or_nonliteral=1, amount_difference=1, date_difference=1
    )
    assert [r["physical_row"] for r in result["rows"]] == [5, 6, 7, 8, 9]
    assert result["amounts_matched"] == 2 and result["dates_matched"] == 3
    assert sha256(path.read_bytes()).hexdigest() == kw["source_sha256"]
    assert all(
        term not in json.dumps(result)
        for term in ("Private", "50+3", path.name, "5300")
    )
    result = check(db, **kw, view="all", limit=2)
    assert result["next_offset"] == 2 and result["rows"][0]["physical_row"] == 3
    assert check(db, **kw, view="all", offset=2)["rows"][0]["physical_row"] == 6


@pytest.mark.parametrize(
    "overrides",
    [
        dict(date_column="Unlisted"),
        dict(header_row=1),
        dict(debit_column="Day"),
        dict(credit_column=None),
        dict(amount_column="Net"),
        dict(expected_book_digest="old"),
        dict(source_sheet="Elsewhere"),
        dict(source_sha256="0" * 64),
    ],
)
def test_refuses_unverified_scope_and_mapping(evidence, overrides):
    db, _, kw = evidence
    with pytest.raises(Problem):
        check(db, **{**kw, **overrides})


@pytest.mark.parametrize("change", ["bytes", "symlink", "removed"])
def test_read_requires_exact_registered_bytes(evidence, change):
    db, path, kw = evidence
    saved = path.rename(path.with_suffix(".backup"))
    if change == "bytes":
        path.write_bytes(b"changed")
    if change == "symlink":
        path.symlink_to(saved)
    with pytest.raises(Problem, match="unavailable"):
        check(db, **kw)


def test_registered_workbook_mcp_desktop_only(evidence, client, monkeypatch):
    db, path, kw = evidence
    url = "/api/portfolio/bank-workbook-check"
    monkeypatch.delenv("SLOWBOOKS_DESKTOP", raising=False)
    assert client.get(url, params=kw).status_code == 409
    monkeypatch.setenv("SLOWBOOKS_DESKTOP", "1")

    async def request(method, path, params):
        assert method == "GET" and path == "/bank-workbook-check"
        response = client.get(url, params=params)
        assert response.status_code == 200, response.text
        return response.json()

    monkeypatch.setattr(mcp_server, "request", request)
    assert asyncio.run(mcp_server.bank_workbook_check(**kw)) == check(db, **kw)
    mapped = dict(kw, amount_column="Net")
    del mapped["debit_column"], mapped["credit_column"]
    assert check(db, **mapped)["reason_counts"]["amount_formula_or_nonliteral"] == 4


@pytest.mark.parametrize("kind", ["array", "dataTable"])
def test_multi_cell_results_cannot_masquerade_as_literals(evidence, kind):
    from app.portfolio.bank_workbook import read_selected

    _, path, _ = evidence
    # C5 is the anchor but an ordinary reader sees C6 and C7 as literals.
    xml = f'<f t="{kind}" ref="C5:C7">50+3</f>'.encode()
    raw = _change(path.read_bytes(), lambda x: x.replace(b"<f>50+3</f>", xml))
    with pytest.raises(Problem, match="formula ranges"):
        read_selected(raw, "Activity", lambda s: list(s.iter_rows()), inspect=True)
    with pytest.raises(Problem, match="formulas"):
        xlsx_rows(raw, "Activity")
