"""Check the complete local preview without exposing private source narratives."""

import asyncio
import json

import pytest

from app.portfolio import mcp_server, models as m
from app.portfolio.bank_sources import audit, movement_digest
from app.portfolio.imports import preview_bank_file
from app.portfolio.service import Problem
from tests.test_balancedbooks_portfolio import portfolio as _portfolio, run, bank_rows
from tests.test_portfolio_bank_files import statement

portfolio = _portfolio


def preview(path, offset=0, digest=None):
    mapping = (
        {}
        if path.suffix == ".qbo"
        else dict(date="Date", amount="USD", reference="Ref", description="Memo")
    )
    return preview_bank_file(path, mapping, "%Y-%m-%d", None, offset, 1, digest)


@pytest.mark.parametrize("ext", [".csv", ".qbo"])
def test_tie_out_the_entire_source_without_resubmission(
    portfolio, tmp_path, ext, client, monkeypatch
):
    db, _, bank, *_ = portfolio
    path = tmp_path / ("private-bank" + ext)
    path.write_bytes(
        statement()
        if ext == ".qbo"
        else b"Date,USD,Ref,Memo\n2026-02-02,-80.22,003,Private Text\n\n2026-02-25,300.82,004,Private Text\n"
    )
    first = preview(path)
    second = preview(path, 1, first["preview_digest"])
    assert (
        first["movement_digest"]
        == second["movement_digest"]
        == movement_digest(first["row_digests"] + second["row_digests"])
    )
    args = dict(
        account_id=bank,
        source_sha256=first["source_sha256"],
        expected_movement_digest=first["movement_digest"],
    )
    assert audit(db, **args)["comparison"] == "no_stored_source"
    payload = dict(
        account_id=bank, source_name=path.name, source_sha256=first["source_sha256"]
    )
    run(db, "import_bank", **payload, rows=first["rows"])
    assert audit(db, **args)["comparison"] == "difference"
    result = run(db, "import_bank", **payload, rows=first["rows"] + second["rows"])
    assert len(result["duplicate_ids"]) == 1 and result["count"] == 1

    async def request(method, path, params):
        assert method == "GET"
        response = client.get("/api/portfolio" + path, params=params)
        assert response.status_code == 200, response.text
        return response.json()

    monkeypatch.setattr(mcp_server, "request", request)
    report = asyncio.run(mcp_server.bank_import_audit(**args))
    assert report["comparison"] == "match"
    assert report["rows"][0]["totals"] == first["totals"]
    assert "Private Text" not in json.dumps(report) and path.name not in json.dumps(
        report
    )
    page = audit(db, **args, view="rows", limit=1)
    assert page["rows"][0]["row_digest"] == first["row_digests"][0]
    assert page["next_offset"] == 1
    if ext == ".csv":
        assert page["rows"][0]["physical_row"] == 2
    tail = audit(
        db, **args, view="rows", offset=1, expected_book_digest=page["book_digest"]
    )
    assert (
        tail["rows"][0]["row_digest"] == second["row_digests"][0]
        and tail["next_offset"] is None
    )
    assert db.query(m.BankObservation).count() == 2
    bank_rows(db, bank, [dict(date="2026-05-01", amount_cents=300)], "different.csv")
    with pytest.raises(Problem, match="current book"):
        audit(
            db, **args, view="rows", offset=1, expected_book_digest=page["book_digest"]
        )


def test_source_scope_sheet_and_multiplicity(portfolio):
    db, _, bank, *_ = portfolio
    source = dict(account_id=bank, source_name="workbook.xlsx", source_sha256="a" * 64)
    args = dict(account_id=bank, source_sha256="a" * 64)
    for sheet in ("A", "B"):
        run(
            db,
            "import_bank",
            **source,
            rows=[
                dict(
                    source_sheet=sheet,
                    physical_row=i,
                    date="2026-02-01",
                    amount_cents=50,
                )
                for i in [2, 5]
            ]
        )
    groups = audit(db, **args)
    assert groups["source_count"] == 2 and groups["stored_rows"] == 4
    assert groups["rows"][0]["movement_digest"] != groups["rows"][1]["movement_digest"]
    with pytest.raises(Problem, match="worksheets"):
        audit(db, **args, view="rows")
    with pytest.raises(Problem, match="account"):
        audit(db, view="rows")
    a = audit(db, **args, source_sheet="A", view="rows")
    assert a["source"]["row_count"] == 2
    assert a["rows"][0]["row_digest"] != a["rows"][1]["row_digest"]
    assert movement_digest(["x", "x"]) != movement_digest(["x"])


def test_duplicate_statuses_do_not_disappear_from_source_audit(portfolio):
    db, _, bank, *_ = portfolio
    row = dict(date="2026-02-01", amount_cents=-300, description="Overlap")
    first = bank_rows(db, bank, [row], "first.csv")[0]
    held = bank_rows(db, bank, [row], "next.csv")[0]
    assert audit(db)["rows"][1]["by_status"] == {"possible_duplicate": 1}
    run(
        db,
        "resolve_duplicate",
        observation_id=held,
        original_id=first,
        evidence="Same statement line",
    )
    result = audit(db)
    assert result["rows"][1]["by_status"] == {"duplicate": 1}
    assert result["stored_rows"] == 2


def test_mixed_legacy_source_selects_only_rows_without_a_sheet(
    portfolio, client, monkeypatch
):
    db, _, bank, *_ = portfolio
    args = dict(account_id=bank, source_sha256="e" * 64)
    for i, sheet in enumerate((None, "A"), 1):
        run(
            db,
            "import_bank",
            **args,
            source_name="file.xlsx",
            rows=[
                dict(
                    date="2026-01-01",
                    amount_cents=10 * i,
                    source_sheet=sheet,
                    physical_row=2,
                )
            ]
        )
    assert audit(db, **args)["source_count"] == 2
    with pytest.raises(Problem, match="either"):
        audit(db, **args, source_sheet="A", unsheeted_only=True)

    async def request(method, path, params):
        assert method == "GET" and params["unsheeted_only"] is True
        response = client.get("/api/portfolio" + path, params=params)
        assert response.status_code == 200, response.text
        return response.json()

    monkeypatch.setattr(mcp_server, "request", request)
    result = asyncio.run(
        mcp_server.bank_import_audit(**args, view="rows", unsheeted_only=True)
    )
    assert result["source"]["source_sheet"] is None
    assert [r["amount_cents"] for r in result["rows"]] == [10]
    assert audit(db, **args, source_sheet="")["source_count"] == 0
