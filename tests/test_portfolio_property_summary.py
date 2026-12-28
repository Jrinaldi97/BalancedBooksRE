"""Property and entity totals must partition one set of posted dimensions."""

import asyncio
from datetime import date
import pytest
from app.portfolio import mcp_server, reports
from app.portfolio.property_summary import summary
from app.portfolio.service import control, Problem
from tests.test_balancedbooks_portfolio import (
    account,
    entity,
    journal,
    ln,
    run,
    portfolio as _portfolio,
)

portfolio = _portfolio
START = date(2026, 2, 1)
END = date(2026, 2, 28)


def _entries(books):
    db, owner, bank, expense, income = books
    pid = run(db, "create_property", name="Site", code="P")["property_id"]
    deposit = control(db, owner, "deposit")
    last = control(db, owner, "last_month_rent")
    journal(
        db,
        owner,
        "2026-01-03",
        [ln(bank, 1234, property_id=pid), ln(deposit, -1234, property_id=pid)],
    )
    journal(
        db,
        owner,
        "2026-02-01",
        [
            ln(bank, 8490, property_id=pid),
            ln(last, -1400, property_id=pid),
            ln(income, -7090, property_id=pid),
        ],
        management=[
            dict(
                entity_id=owner,
                property_id=pid,
                account_id=income,
                date="2026-02-01",
                amount_cents=7090,
            )
        ],
    )
    journal(
        db,
        owner,
        "2026-02-15",
        [ln(bank, -234, property_id=pid), ln(deposit, 234, property_id=pid)],
    )
    journal(
        db,
        owner,
        "2026-02-15",
        [ln(bank, -426), ln(expense, 426)],
        management=[
            dict(
                entity_id=owner,
                account_id=expense,
                date="2026-02-15",
                amount_cents=-426,
            )
        ],
    )
    run(
        db,
        "recognize",
        code="REPAIR",
        entity_id=owner,
        property_id=pid,
        date="2026-02-20",
        kind="expense",
        account_id=expense,
        control_id=control(db, owner, "payable"),
        amount_cents=800,
        description="Unsettled repair",
        evidence="Invoice",
    )
    other = entity(db, "B")
    second = account(db, other, "other", "asset", "bank")
    other_income = account(db, other, "income", "income", "income")
    journal(
        db,
        other,
        "2026-02-09",
        [ln(second, 955, property_id=pid), ln(other_income, -955, property_id=pid)],
    )
    return pid


@pytest.mark.parametrize("basis", ["accrual", "modified_cash_bank_posting"])
def test_rows_reconcile_by_entity_property_and_basis(portfolio, basis):
    db, owner, *_ = portfolio
    pid = _entries(portfolio)
    report = summary(db, START, END, basis=basis)
    assert report["row_count"] == 2 and report["property_count"] == 1
    sites, unassigned = report["rows"]
    assert sites["property_id"] == pid and len(sites["entity_ids"]) == 2
    assert unassigned["property_id"] is None and unassigned["unassigned"]
    assert unassigned["expense_cents"] == 426
    assert sites["deposit_opening_cents"] == 1234
    assert sites["deposit_change_cents"] == -234
    assert sites["deposit_ending_cents"] == 1000
    assert sites["last_month_rent_ending_cents"] == 1400
    assert sites["income_cents"] == 8045
    assert sites["expense_cents"] == (800 if basis == "accrual" else 0)
    assert sites["bank_management_net_cents"] == 7090
    split = summary(db, START, END, basis=basis, view="property_entity")
    assert split["totals"] == report["totals"] and split["row_count"] == 3
    assert all(
        sum(r[key] for r in split["rows"]) == n for key, n in report["totals"].items()
    )
    for eid, prop in ((None, None), (owner, None), (owner, pid), (None, pid)):
        part = summary(db, START, END, basis=basis, entity_id=eid, property_id=prop)[
            "totals"
        ]
        statement = reports.statements(
            db, START, END, [eid] if eid else None, prop, basis
        )
        assert (
            part["net_income_cents"]
            == statement["income_statement"]["net_income_cents"]
        )
        assert (
            part["bank_movement_cents"] == statement["cash_flows"]["net_change_cents"]
        )
        assert (
            part["bank_management_net_cents"]
            == statement["basis_reconciliation"]["bank_management_net_cents"]
        )


def test_property_filters_and_revision_bound_page(portfolio):
    pid = _entries(portfolio)
    db, owner, bank, expense, income = portfolio
    first = summary(db, START, END, limit=1)
    assert first["next_offset"] == 1
    page = summary(db, START, END, offset=1, expected_book_digest=first["book_digest"])
    assert page["rows"] == summary(db, START, END, unassigned_only=True)["rows"]
    with pytest.raises(Problem, match="unassigned"):
        summary(db, START, END, property_id=pid, unassigned_only=True)
    with pytest.raises(Problem, match="current book"):
        summary(db, START, END, offset=1)
    journal(db, owner, "2026-02-18", [ln(bank, -90), ln(expense, 90)])
    with pytest.raises(Problem, match="current book"):
        summary(db, START, END, offset=1, expected_book_digest=first["book_digest"])
    with pytest.raises(Problem, match="precedes"):
        summary(db, END, START)


def test_compact_property_tool_maps_scope_and_filters(client, portfolio, monkeypatch):
    pid = _entries(portfolio)

    async def request(method, path, params):
        assert method == "GET" and path == "/property-summary"
        assert params["property_id"] == pid and "expected_book_digest" not in params
        response = client.get("/api/portfolio" + path, params=params)
        assert response.status_code == 200, response.text
        return response.json()

    monkeypatch.setattr(mcp_server, "request", request)
    result = asyncio.run(
        mcp_server.property_summary(str(START), str(END), property_id=pid)
    )
    assert result["totals"]["income_cents"] == 8045 and result["row_count"] == 1


def test_reallocating_bank_balance_between_properties_nets_to_zero(portfolio):
    db, owner, bank, _, income = portfolio
    source, dest = [
        run(db, "create_property", name=code, code=code)["property_id"]
        for code in ("North", "South")
    ]
    journal(
        db,
        owner,
        "2026-01-15",
        [ln(bank, 5000, property_id=source), ln(income, -5000, property_id=source)],
    )
    run(
        db,
        "transfer_property_allocation",
        entity_id=owner,
        account_id=bank,
        source_property_id=source,
        destination_property_id=dest,
        amount_cents=3000,
        date="2026-02-09",
        evidence="Supported split of a single bank balance",
    )
    for basis in ("accrual", "modified_cash_bank_posting"):
        result = summary(db, START, END, basis=basis)
        assert {r["property_id"]: r["bank_movement_cents"] for r in result["rows"]} == {
            source: -3000,
            dest: 3000,
        }
        assert result["totals"]["bank_movement_cents"] == 0
        assert result["totals"]["net_income_cents"] == 0
        assert any(
            "without an external bank transaction" in note for note in result["notes"]
        )
