"""Comparative statements and local files must tie to native posting and source lines."""

import asyncio
import csv
import hashlib
from datetime import date
from pathlib import Path

import pytest
from pypdf import PdfReader

from app.portfolio import mcp_server, models as m
from app.portfolio.service import Problem, control
from app.portfolio.statement_pack import activity, compile_pack
from app.portfolio.statement_exports import save_pack
from app.portfolio.reports import statements
from tests.test_balancedbooks_portfolio import (
    account,
    entity,
    ln,
    journal,
    run,
    portfolio as _portfolio,
)

portfolio = _portfolio
JAN = date(2026, 1, 1)
JAN_END = date(2026, 1, 31)
FEB = date(2026, 2, 1)
FEB_END = date(2026, 2, 28)


def _entries(books):
    db, owner, bank, expense, income = books
    journal(db, owner, "2026-01-12", [ln(bank, 16030), ln(income, -16030)])
    journal(db, owner, "2026-01-16", [ln(bank, -3000), ln(expense, 3000)])
    journal(db, owner, "2026-02-01", [ln(bank, 23041), ln(income, -23041)])
    journal(db, owner, "2026-02-05", [ln(bank, 2000), ln(income, -2000)])


@pytest.mark.parametrize("basis", ["accrual", "modified_cash_bank_posting"])
def test_compare_and_drill_in_both_periods(portfolio, basis):
    _entries(portfolio)
    db, owner, bank, expense, income = portfolio
    options = dict(
        compare_start=JAN, compare_end=JAN_END, basis=basis, entity_ids=[owner]
    )
    pack = compile_pack(db, FEB, FEB_END, **options, for_export=True)
    assert pack["changes"]["income_statement"]["net_income_cents"] == 12011
    assert pack["changes"]["balance_sheet"]["assets_cents"] == 25041
    by_id = {r["account_id"]: r for r in pack["sections"]["income_statement"]}
    assert (
        by_id[expense]["current_cents"],
        by_id[expense]["comparison_cents"],
        by_id[expense]["change_cents"],
    ) == (0, 3000, -3000)
    for key, start, end in (("current", FEB, FEB_END), ("comparison", JAN, JAN_END)):
        report = statements(db, start, end, [owner], basis=basis)
        totals = pack[key]["totals"]
        assert (
            totals["income_statement"]["net_income_cents"]
            == report["income_statement"]["net_income_cents"]
        )
        assert totals["checks"] == report["checks"] and not any(
            totals["checks"].values()
        )
        for section in ("income_statement", "balance_sheet"):
            for row in pack["sections"][section]:
                drill = activity(
                    db,
                    row["account_id"],
                    start,
                    end,
                    basis=basis,
                    entity_ids=[owner],
                    limit=1,
                )
                assert drill["ending_cents"] == row[key + "_cents"]
                if section == "income_statement":
                    assert drill["from_zero"] and drill["opening_cents"] == 0
    jan = activity(db, bank, JAN, JAN_END)
    assert jan["opening_cents"] == 100000 and jan["period_change_cents"] == 13030
    first = activity(db, income, FEB, FEB_END, limit=1)
    assert (
        first["next_offset"] == 1 and first["rows"][0]["running_balance_cents"] == 23041
    )
    assert (
        activity(
            db,
            income,
            FEB,
            FEB_END,
            limit=1,
            offset=1,
            expected_book_digest=first["book_digest"],
        )["rows"][0]["running_balance_cents"]
        == 25041
    )


def test_scope_date_bounds_and_stale_pages(portfolio):
    _entries(portfolio)
    db, owner, bank, _, _ = portfolio
    options = dict(section="income_statement", limit=1)
    p = compile_pack(db, JAN, JAN_END, **options)
    assert p["row_count"] == 2 and p["next_offset"] == 1
    assert (
        p["comparison"] is None
        and p["changes"] is None
        and p["rows"][0]["comparison_cents"] is None
    )
    assert (
        compile_pack(
            db, JAN, JAN_END, offset=1, expected_book_digest=p["book_digest"], **options
        )["next_offset"]
        is None
    )
    other = entity(db, "SECOND")
    for args in [
        dict(compare_start=JAN),
        dict(compare_end=JAN),
        dict(compare_start=FEB, compare_end=JAN),
        dict(entity_ids=[owner, owner]),
        dict(offset=1),
        dict(offset=1, expected_book_digest=p["book_digest"]),
        dict(section="other"),
        dict(limit=201),
    ]:
        with pytest.raises(Problem):
            compile_pack(db, JAN, JAN_END, **args)
    with pytest.raises(Problem):
        activity(db, bank, JAN, JAN_END, entity_ids=[other])
    with pytest.raises(Problem):
        activity(db, bank, JAN, JAN_END, offset=1)
    with pytest.raises(Problem):
        activity(db, bank, FEB, JAN)


def test_virtual_basis_rows_and_noncash_are_separate(portfolio):
    db, owner, bank, expense, _ = portfolio
    run(
        db,
        "recognize",
        code="RESERVE",
        entity_id=owner,
        date="2026-01-12",
        kind="expense",
        account_id=expense,
        control_id=control(db, owner, "payable"),
        amount_cents=4401,
        description="Invoice",
        evidence="Supplier invoice",
    )
    fixed = account(db, owner, "equipment", "asset", "fixed_asset")
    loan = account(db, owner, "mortgage", "liability", "debt")
    event = journal(db, owner, "2026-01-20", [ln(fixed, 12300), ln(loan, -12300)])
    basis = "modified_cash_bank_posting"
    pack = compile_pack(db, JAN, JAN_END, basis=basis, section="noncash")
    assert pack["row_count"] == 2 and all(
        r["event_id"] == event["event_id"] for r in pack["rows"]
    )
    assert pack["current"]["totals"]["cash_flows"]["net_change_cents"] == 0
    assert (
        pack["current"]["totals"]["basis_reconciliation"]["accrual_net_income_cents"]
        == -4401
    )
    assert (
        pack["current"]["totals"]["basis_reconciliation"][
            "modified_cash_net_income_cents"
        ]
        == 0
    )
    drill = activity(db, expense, JAN, JAN_END, basis=basis)
    assert drill["ending_cents"] == 0 and {r["origin"] for r in drill["rows"]} == {
        "journal",
        "basis_adjustment",
    }
    assert activity(db, expense, JAN, JAN_END)["ending_cents"] == 4401


def test_adjustments_affect_only_the_approved_group(portfolio):
    db, owner, bank, _, _ = portfolio
    sub = entity(db, "CHILD")
    equity = control(db, sub, "equity")
    investment = account(db, owner, "investment", "asset", "asset")
    journal(
        db,
        owner,
        "2026-01-02",
        [ln(investment, 400), ln(bank, -400, cash_flow="investing")],
    )
    group = run(
        db,
        "create_reporting_group",
        code="GROUP",
        name="Parent and child",
        entity_ids=[owner, sub],
        start="2026-01-01",
        control_assessment="Reviewed ownership and control",
        reviewed_by="Reviewer",
        evidence="Synthetic documentation",
    )["group_id"]
    run(
        db,
        "group_adjustment",
        group_id=group,
        date="2026-01-02",
        lines=[ln(equity, 400), ln(investment, -400)],
        reason="Eliminate investment",
        evidence="Supported",
        reviewed_by="Reviewer",
    )
    drill = activity(db, investment, JAN, JAN_END, group_id=group)
    assert drill["ending_cents"] == 0 and len(drill["rows"]) == 2
    assert (
        drill["rows"][-1]["group_adjustment_id"]
        and drill["rows"][-1]["event_id"] is None
    )
    assert (
        activity(db, investment, JAN, JAN_END, entity_ids=[owner])["ending_cents"]
        == 400
    )
    ident = drill["rows"][-1]["group_adjustment_id"]
    scope = dict(group_id=group, compare_start=JAN, compare_end=JAN_END)
    detail = compile_pack(db, FEB, FEB_END, section="group_adjustments", **scope)
    assert detail["current"]["basis_adjustments"] == 0
    assert detail["current"]["group_adjustments"] == 1
    assert detail["comparison"]["group_adjustments"] == 1
    assert detail["row_count"] == 4
    for period in ("current", "comparison"):
        debit, credit = [r for r in detail["rows"] if r["period"] == period]
        assert debit["debit_cents"] == credit["credit_cents"] == 400
        assert debit["entity_id"] == sub and credit["entity_id"] == owner
        assert debit["group_adjustment_id"] == credit["group_adjustment_id"] == ident
        assert debit["adjustment_basis"] == credit["adjustment_basis"] == "both"
        assert debit["date"] == credit["date"] == "2026-01-02"
    from io import BytesIO, StringIO
    from app.portfolio.statement_exports import csv_bytes, pdf_bytes

    export = compile_pack(db, FEB, FEB_END, for_export=True, **scope)
    rows = list(csv.DictReader(StringIO(csv_bytes(export).decode("utf-8-sig"))))
    entries = [r for r in rows if r["section"] == "group_adjustments"]
    assert len(entries) == 4
    assert all(
        row["group_adjustment_id"] == str(ident)
        and row["text"] == "Eliminate investment"
        for row in entries
    )
    assert [r["adjustment_line_number"] for r in entries] == ["1", "2", "1", "2"]
    text = " ".join(
        p.extract_text() for p in PdfReader(BytesIO(pdf_bytes(export))).pages
    )
    assert text.count("Group adjustments through") == 2
    with pytest.raises(Problem, match="approved"):
        compile_pack(
            db,
            JAN,
            JAN_END,
            group_id=group,
            compare_start=date(2025, 12, 1),
            compare_end=date(2025, 12, 31),
        )


def test_private_pdf_and_rectangular_csv_match(portfolio, tmp_path):
    _entries(portfolio)
    db, owner, bank, *_ = portfolio
    unsafe = account(db, owner, "other", "expense", "expense")
    from app.models.accounts import Account

    db.get(Account, unsafe).name = "  =SUM(1,1) <&>"
    db.flush()
    journal(db, owner, "2026-02-06", [ln(unsafe, 700), ln(bank, -700)])
    p = compile_pack(
        db, FEB, FEB_END, compare_start=JAN, compare_end=JAN_END, for_export=True
    )
    for ext in ("csv", "pdf"):
        result = save_pack(tmp_path, p, ext)
        path = Path(result["path"])
        assert path.parent == tmp_path and path.suffix == "." + ext
        assert path.stat().st_mode & 0o077 == 0
        assert hashlib.sha256(path.read_bytes()).hexdigest() == result["sha256"]
        if ext == "pdf":
            text = " ".join(page.extract_text() for page in PdfReader(path).pages)
            for token in (
                "PROVISIONAL",
                "250.41",
                "243.41",
                "130.30",
                "113.11",
                "Balance sheet",
                "Changes in equity",
                "Cash flows",
                "2026-01-31",
                "2026-02-28",
            ):
                assert token in text
        else:
            with path.open(encoding="utf-8-sig", newline="") as handle:
                rows = list(csv.DictReader(handle))
            assert all(
                None not in r and r["book_digest"] == p["book_digest"] for r in rows
            )
            assert next(r for r in rows if r["account_id"] == str(unsafe))[
                "label"
            ].startswith("'")
            net = next(
                r
                for r in rows
                if r["label"] == "Net income" and r["section"] == "income_statement"
            )
            assert (
                net["current_cents"],
                net["comparison_cents"],
                net["change_cents"],
            ) == ("24341", "13030", "11311")
    assert not db.query(m.ReportRun).count()
    with pytest.raises(Problem):
        save_pack(tmp_path, p, "../db")
    link = tmp_path / "link"
    link.symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(Problem):
        save_pack(link, p, "pdf")


def test_report_routes_and_mcp(client, portfolio, tmp_path, monkeypatch):
    _entries(portfolio)
    _, owner, _, _, income = portfolio
    p = dict(
        start=FEB,
        end=FEB_END,
        compare_start=JAN,
        compare_end=JAN_END,
        entity_id=[owner],
    )
    url = "/api/portfolio/statement-pack"
    response = client.get(url, params=p)
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["changes"]["income_statement"]["net_income_cents"] == 12011
    assert client.get(url, params={**p, "property_id": 0}).status_code == 422
    assert client.get(url, params={**p, "basis": "unsupported"}).status_code == 422
    assert (
        client.get(
            "/api/portfolio/statement-activity",
            params=dict(start=FEB, end=FEB_END, account_id=income),
        ).json()["ending_cents"]
        == 25041
    )
    monkeypatch.delenv("SLOWBOOKS_DESKTOP", raising=False)
    p.update(file_format="csv", expected_book_digest=result["book_digest"])
    assert client.post(url + "/export", params=p).status_code == 409
    monkeypatch.setenv("SLOWBOOKS_DESKTOP", "1")
    monkeypatch.setenv("SLOWBOOKS_DATA_DIR", str(tmp_path))
    assert (
        client.post(url + "/export", params={**p, "file_format": "db"}).status_code
        == 422
    )
    assert (
        client.post(
            url + "/export", params={**p, "expected_book_digest": "old"}
        ).status_code
        == 409
    )
    assert not (tmp_path / "Exports").exists()
    receipt = client.post(url + "/export", params=p).json()
    assert Path(receipt["path"]).parent == tmp_path / "Exports"

    async def request(method, path, params=None):
        assert params["entity_id"] == [owner] and "entity_ids" not in params
        return dict(method=method, path=path, params=params)

    monkeypatch.setattr(mcp_server, "request", request)
    for func, extra, expected in [
        (mcp_server.statement_pack, {"section": "noncash"}, "GET"),
        (mcp_server.statement_activity, {"account_id": income}, "GET"),
        (mcp_server.export_statement_pack, {"file_format": "csv"}, "POST"),
    ]:
        res = asyncio.run(
            func(start=str(FEB), end=str(FEB_END), entity_ids=[owner], **extra)
        )
        assert res["method"] == expected and res["params"].items() >= extra.items()


@pytest.mark.parametrize("shared", [False, True])
def test_property_transfer_eliminates_only_within_the_segment(portfolio, shared):
    from tests.test_balancedbooks_portfolio import bank_rows

    db, a, bank, _, _ = portfolio
    b = entity(db, "B")
    dest = account(db, b, "bank", "asset", "bank", coverage_start=JAN)
    pa, pb = [
        run(db, "create_property", code=c, name=c)["property_id"]
        for c in ("P-A", "P-B")
    ]
    out = bank_rows(
        db, bank, [dict(date="2026-01-31", amount_cents=-10000)], "out.csv"
    )[0]
    inc = bank_rows(db, dest, [dict(date="2026-02-02", amount_cents=10000)], "in.csv")[
        0
    ]
    run(
        db,
        "match_transfer",
        withdrawal_id=out,
        deposit_id=inc,
        purpose="advance",
        item="Advance",
        evidence="Signed",
        source_property_id=pa,
        destination_property_id=pa if shared else pb,
    )
    for prop in (pa, pb, None):
        pack = compile_pack(db, JAN, FEB_END, property_id=prop, for_export=True)
        period = pack["current"]
        totals = period["totals"]
        assert not any(totals["checks"].values())
        flow = totals["cash_flows"]
        assert flow["investing_cents"] == (-10000 if prop == pa and not shared else 0)
        assert flow["financing_cents"] == (10000 if prop == pb and not shared else 0)
        assert period["elimination_lines"] == (
            2 if prop is None or (shared and prop == pa) else 0
        )
        expected = {
            r["account_id"]: r["current_cents"]
            for r in pack["sections"]["balance_sheet"]
        }
        for owner, role in ((a, "due_from"), (b, "due_to")):
            target = control(db, owner, role)
            detail = activity(db, target, JAN, FEB_END, property_id=prop)
            assert detail["ending_cents"] == expected.get(target, 0)
        if prop == pa and not shared:
            assert expected[control(db, a, "due_from")] == 10000


def test_no_cash_linked_correction_in_noncash_screen(portfolio):
    from tests.test_balancedbooks_portfolio import bank_rows

    db, a, bank, *_ = portfolio
    fixed = account(db, a, "equipment", "asset", "fixed_asset")
    obs = bank_rows(
        db, bank, [dict(date="2026-01-31", amount_cents=-10000)], "out.csv"
    )[0]
    run(db, "post_bank", observation_id=obs, rationale="Posted withdrawal")
    review = db.query(m.ReviewItem).filter_by(code="suspense").one()
    run(
        db,
        "correct_suspense",
        review_id=review.id,
        account_id=fixed,
        date="2026-02-01",
        evidence="Paid equipment invoice",
    )
    for start in (JAN, FEB):
        result = compile_pack(db, start, FEB_END, for_export=True)
        assert not result["sections"]["noncash"]
        assert result["current"]["totals"]["cash_flows"]["investing_cents"] == (
            -10000 if start == JAN else 0
        )


def test_mixed_financing_is_visible_without_an_inferred_split(portfolio, tmp_path):
    db, a, bank, *_ = portfolio
    fixed = account(db, a, "equipment", "asset", "fixed_asset")
    loan = account(db, a, "loan", "liability", "debt")
    journal(
        db,
        a,
        "2026-01-04",
        [ln(fixed, 99000), ln(bank, -19000, cash_flow="investing"), ln(loan, -80000)],
    )
    result = compile_pack(db, JAN, FEB_END, for_export=True)
    assert not result["sections"]["noncash"]
    assert len(result["sections"]["mixed_financing"]) == 3
    assert result["current"]["mixed_financing_events"] == 1
    assert result["current"]["totals"]["cash_flows"]["investing_cents"] == -19000
    csv_result = save_pack(tmp_path, result, "csv")
    with Path(csv_result["path"]).open(encoding="utf-8-sig", newline="") as handle:
        rows = [r for r in csv.DictReader(handle) if r["section"] == "mixed_financing"]
    assert len(rows) == 3
    assert sum(int(r["debit_cents"]) - int(r["credit_cents"]) for r in rows) == 0


def test_no_implicit_widening_or_invalid_dates(portfolio, client):
    db, owner, bank, expense, _ = portfolio
    sub = entity(db, "B")
    with pytest.raises(Problem, match="at least one"):
        compile_pack(db, JAN, JAN_END, entity_ids=[], for_export=True)
    for func, extra in (
        (mcp_server.statement_pack, {}),
        (mcp_server.statements, {}),
        (mcp_server.statement_activity, {"account_id": bank}),
        (mcp_server.export_statement_pack, {"file_format": "csv"}),
    ):
        with pytest.raises(ValueError, match="at least one"):
            asyncio.run(func(start=str(JAN), end=str(JAN_END), entity_ids=[], **extra))
    params = {"start": JAN, "end": JAN_END}
    assert set(
        client.get("/api/portfolio/statements", params=params).json()["entity_ids"]
    ) == {owner, sub}
    for overrides in (
        {"bank_id": expense},
        {"bank_id": bank, "entity_id": sub},
        {"entity_id": 0},
        {"property_id": 9999},
        {"start": FEB},
    ):
        res = client.get("/api/portfolio/overview", params={**params, **overrides})
        assert res.status_code in (404, 409, 422)


def test_pdf_names_remain_distinguishable_with_and_without_system_fonts(
    portfolio, tmp_path, monkeypatch
):
    from app.models.accounts import Account
    from app.portfolio import statement_exports as export

    db, _, bank, *_ = portfolio
    label = "銀行 Łódź & Field"
    db.get(Account, bank).name = label
    db.flush()
    pack = compile_pack(db, JAN, JAN_END, for_export=True)
    for fallback in (False, True):
        if fallback:
            monkeypatch.setattr(export, "_unicode_face", lambda: None)
        path = save_pack(tmp_path, pack, "pdf")["path"]
        text = " ".join(page.extract_text() for page in PdfReader(path).pages)
        assert "■" not in text
        assert label in text or ("[U+9280]" in text and "original spelling" in text)
        if fallback:
            assert "[U+0141]" in text
    assert label in export.csv_bytes(pack).decode("utf-8-sig")
