"""Legacy BIFF exports retain counts, positions where known, and overlap clues."""

import asyncio
from hashlib import sha256
from io import BytesIO
import json

import pytest
import xlwt

from app.portfolio import mcp_server
from app.portfolio.bank_sources import audit
from app.portfolio.service import Problem
from app.portfolio.workbook_check import check
from tests.test_balancedbooks_portfolio import portfolio as _portfolio, run, bank_rows
from tests.test_portfolio_legacy_imports import workbook

portfolio = _portfolio


def prepare(portfolio, tmp_path, content, rows):
    db, _, bank, *_ = portfolio
    path = tmp_path / "private-source.xls"
    path.write_bytes(content)
    digest = sha256(content).hexdigest()
    run(
        db,
        "attach_document",
        code="XLS",
        title="Private",
        locator=str(path),
        sha256=digest,
    )
    ids = run(
        db,
        "import_bank",
        account_id=bank,
        source_name=path.name,
        source_sha256=digest,
        rows=rows,
    )["observation_ids"]
    inventory = audit(db, account_id=bank, source_sha256=digest)
    loc = inventory["rows"][0]["registered_locations"][0]
    kw = dict(
        account_id=bank,
        location_id=loc["location_id"],
        source_sheet=rows[0].get("source_sheet"),
        source_sha256=digest,
        date_column="Date",
        amount_column="Amount",
        description_column="Description",
        reference_column="Extra",
        expected_book_digest=inventory["book_digest"],
    )
    return db, ids, kw


fee = dict(date="2026-01-02", amount_cents=-123456, description="Repeated fee")
deposit = dict(date="2026-01-03", amount_cents=4567, description="Deposit")


def test_legacy_counts_preserve_repeats_without_guessing_positions(portfolio, tmp_path):
    db, ids, kw = prepare(portfolio, tmp_path, workbook(), [fee, fee, deposit])
    report = check(db, **kw)
    assert report["source_sheet"] is None and report["method"] == "xls_value_counts"
    assert (
        report["count_covered"]
        == report["worksheet_data_rows"]
        == report["stored_rows"]
        == 3
    )
    assert report["repeated_count_covered"] == 2
    assert report["positioned_rows"] == report["positions_matched"] == 0
    assert report["stored_excess"] == report["worksheet_excess"] == 0
    assert report["classification_counts"] == {"repeated_values": 1, "same_count": 1}
    assert report["row_count"] == 1
    assert report["rows"][0]["worksheet_rows"] == [2, 4]
    assert report["rows"][0]["observation_ids"] == ids[:2]
    assert not any(
        s in json.dumps(report)
        for s in ("Repeated fee", "123456", "private-source", "2026-01-02")
    )
    assert check(db, **kw, view="all", limit=1)["next_offset"] == 1
    assert (
        check(db, **kw, view="all", limit=1, offset=1)["rows"][0]["observation_ids"]
        == ids[-1:]
    )


def test_other_source_count_requires_both_literal_fields_and_same_account(
    portfolio, tmp_path
):
    db, _, bank, *_ = portfolio
    earlier = bank_rows(
        db, bank, [fee, dict(deposit, description="Different")], "earlier.csv"
    )
    # The other observation of that fee is held for duplicate review.
    bank_rows(db, bank, [fee], "another.csv")
    db, ids, kw = prepare(
        portfolio, tmp_path, workbook(), [dict(deposit, reference="001")]
    )
    report = check(db, **kw)
    assert report["stored_excess"] == 1 and report["worksheet_excess"] == 3
    assert report["possible_other_source_overlap"] == 1
    assert report["rows"][0]["other_observation_ids"] == earlier[:1]
    assert report["rows"][0]["worksheet_count"] == 2
    assert report["rows"][-1]["observation_ids"] == ids
    del kw["reference_column"]
    result = check(db, **kw)
    assert result["count_covered"] == 1
    assert result["possible_other_source_overlap"] is None
    assert all(r["other_observation_ids"] == [] for r in result["rows"])


@pytest.mark.parametrize("pos,matched", [(3, 0), (5, 1)])
def test_counts_do_not_hide_misplaced_rows(portfolio, tmp_path, pos, matched):
    db, _, kw = prepare(
        portfolio,
        tmp_path,
        workbook(),
        [dict(deposit, source_sheet="Bank", physical_row=pos)],
    )
    report = check(db, **kw)
    assert report["count_covered"] == report["positioned_rows"] == 1
    assert report["positions_matched"] == matched
    assert ("position_conflict" in report["classification_counts"]) == (matched == 0)
    with pytest.raises(Problem):
        check(db, **dict(kw, source_sheet=None))


def test_legacy_sheet_source_bounds_and_hash(portfolio, tmp_path):
    db, _, kw = prepare(portfolio, tmp_path, workbook(sheets=("A", "B")), [deposit])
    with pytest.raises(Problem, match="explicit sheet"):
        check(db, **kw)
    with pytest.raises(Problem, match="No retained"):
        check(db, **dict(kw, source_sheet="A"))
    (tmp_path / "private-source.xls").write_bytes(workbook())
    with pytest.raises(Problem, match="unavailable"):
        check(db, **kw)


def test_no_legacy_formula_caches(portfolio, tmp_path):
    db, _, kw = prepare(portfolio, tmp_path, workbook(formula=True), [deposit])
    with pytest.raises(Problem, match="formulas"):
        check(db, **kw)


def test_xls_register_via_mcp_distinguishes_zero_invalid_and_repeated(
    portfolio, tmp_path, client, monkeypatch
):
    book = xlwt.Workbook()
    sheet = book.add_sheet("Statement")
    for i, row in enumerate(
        [
            ["Preamble"],
            ["Date", "Debit", "Credit", "Description", "Extra"],
            ["2026-01-03", "", 45.67, "Deposit", ""],
            ["2026-01-04", 0, 0],
            ["2026-01-05", 5, 10],
            ["Total", 1.55, 0],
            ["2026-01-05", 1.555, 0],
        ]
    ):
        for j, value in enumerate(row):
            sheet.write(i, j, value)
    f = BytesIO()
    book.save(f)
    db, _, kw = prepare(portfolio, tmp_path, f.getvalue(), [deposit])
    del kw["amount_column"]
    kw.update(header_row=2, debit_column="Debit", credit_column="Credit")
    with pytest.raises(Problem, match="distinct"):
        check(db, **dict(kw, description_column="Debit"))
    with pytest.raises(Problem, match="headers"):
        check(db, **dict(kw, description_column="Unlisted"))
    monkeypatch.setenv("SLOWBOOKS_DESKTOP", "1")

    async def request(method, path, params):
        assert method == "GET" and "source_sheet" not in params
        response = client.get("/api/portfolio" + path, params=params)
        assert response.status_code == 200, response.text
        return response.json()

    monkeypatch.setattr(mcp_server, "request", request)
    report = asyncio.run(mcp_server.bank_workbook_check(**kw))
    assert report == check(db, **kw)
    assert report["zero_movement_rows"] == 1 and report["invalid_worksheet_rows"] == 3
    assert report["count_covered"] == report["stored_rows"] == 1
    assert report["worksheet_data_rows"] == 5 and report["row_count"] == 4
    assert report["rows"][0]["physical_row"] == 4


def test_xls_count_samples_are_bounded(portfolio, tmp_path):
    db, ids, kw = prepare(portfolio, tmp_path, workbook(), [fee] * 12)
    result = check(db, **kw)
    first = result["rows"][0]
    assert first["stored_count"] == 12
    assert first["samples_truncated"] and first["observation_ids"] == ids[:10]
    assert result["count_covered"] == 2 and result["stored_excess"] == 10


def test_literal_zero_reference_never_matches_a_blank(portfolio, tmp_path):
    from app.portfolio.imports import preview_bank_file

    book = xlwt.Workbook()
    sheet = book.add_sheet("Statement")
    for i, row in enumerate(
        [
            ["Date", "Amount", "Description", "Extra"],
            ["2026-01-03", 45.67, "Deposit", 0],
        ]
    ):
        for j, value in enumerate(row):
            sheet.write(i, j, value)
    f = BytesIO()
    book.save(f)
    db, _, kw = prepare(portfolio, tmp_path, f.getvalue(), [deposit])
    report = check(db, **kw)
    assert report["count_covered"] == 0
    assert report["stored_excess"] == report["worksheet_excess"] == 1
    assert report["possible_other_source_overlap"] == 0
    path = tmp_path / "private-source.xls"
    mapping = dict(
        date="Date", amount="Amount", description="Description", reference="Extra"
    )
    result = preview_bank_file(path, mapping, "%Y-%m-%d", None, 0, 1, None)
    assert result["rows"][0]["reference"] == "0"
    old = sha256(
        json.dumps(
            [kw["source_sha256"], path.name, mapping, "%Y-%m-%d", None], sort_keys=True
        ).encode()
    ).hexdigest()
    with pytest.raises(Problem, match="first page"):
        preview_bank_file(path, mapping, "%Y-%m-%d", None, 1, 1, old)


@pytest.mark.parametrize("values", [[None], [None, "  "], ["", ""]])
def test_no_amount_is_distinct_from_literal_zero(values):
    from app.portfolio.workbook_check import _amount

    assert _amount(values, 2) is None
    assert _amount([0], 2) == _amount(["", 0.0], 2) == 0
    assert _amount([8.40, ""], 2) == -840
