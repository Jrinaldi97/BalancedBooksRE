"""A compact overview must preserve the scope, integer totals and cautions."""

import asyncio
from datetime import date

import pytest

from app.portfolio import mcp_server, models as m, reports
from tests.test_balancedbooks_portfolio import (
    account,
    bank_rows,
    journal,
    ln,
    portfolio as _portfolio,
    run,
)

portfolio = _portfolio
START = date(2026, 1, 1)
END = date(2026, 1, 31)
DETAIL = ["banks", "funds", "intercompany", "review_items"]


def _agree(full, compact):
    assert compact["projection"] == "compact"
    assert compact["omitted_fields"] == DETAIL
    assert all(k in full and k not in compact for k in DETAIL)
    assert all(compact[k] == v for k, v in full.items() if k not in DETAIL)
    for key in ("income_cents", "expense_cents", "bank_cash_cents", "review_count"):
        assert type(compact[key]) is int


def test_compact_overview_has_exact_totals_and_reopenable_scope(portfolio, client):
    db, owner, bank, cost, _ = portfolio
    other = account(db, owner, "other", "asset", "bank")
    prop = run(db, "create_property", name="Site", code="P")["property_id"]
    obs = bank_rows(db, bank, [dict(date="2026-01-02", amount_cents=-12301)])[0]
    run(db, "post_bank", observation_id=obs, rationale="Bank statement")
    review = db.query(m.ReviewItem).filter_by(code="suspense").one()
    run(
        db,
        "correct_suspense",
        review_id=review.id,
        date="2026-01-03",
        account_id=cost,
        property_id=prop,
        evidence="Invoice",
    )
    db.commit()
    path = "/api/portfolio/overview"
    for scope in (
        {},
        dict(entity_id=owner),
        dict(bank_id=bank),
        dict(bank_id=other),
        dict(property_id=prop),
        dict(entity_id=owner, property_id=prop, bank_id=bank),
    ):
        params = {"start": START.isoformat(), "end": END.isoformat(), **scope}
        full = client.get(path, params=params).json()
        compact = client.get(path, params={**params, "projection": "compact"}).json()
        _agree(full, compact)
        assert compact["scope"] == scope
        assert client.get(compact["full_result_ref"]).json() == full
    assert compact["expense_cents"] == 12301
    assert client.get(path, params={"projection": "partial"}).status_code == 422
    assert (
        client.get(path, params={"bank_id": 0, "projection": "compact"}).status_code
        == 422
    )


def test_compact_preserves_nonbank_review_scopes_without_reading_detail(
    portfolio, monkeypatch
):
    from app.portfolio.service import Problem

    db, owner, bank, cost, income = portfolio
    with pytest.raises(Problem, match="full or compact"):
        reports.overview(db, START, END, projection="detail")
    pid = run(db, "create_property", name="Site", code="P")["property_id"]
    event = journal(
        db, owner, "2026-01-05", [ln(cost, 1, property_id=pid), ln(income, -1)]
    )["event_id"]
    db.add(
        m.ReviewItem(
            code="evidence_gap",
            entity_id=owner,
            event_id=event,
            detail="Private evidence",
        )
    )
    db.flush()
    full = reports.overview(db, START, END, property_id=pid)
    assert full["review_count"] == 1
    monkeypatch.setattr(
        reports, "values", lambda obj: pytest.fail("Loaded review detail")
    )
    compact = reports.overview(db, START, END, property_id=pid, projection="compact")
    _agree(full, compact)
    assert "Private evidence" not in str(compact)
    assert not reports.overview(db, START, END, bank_id=bank, projection="compact")[
        "review_count"
    ]


def test_adapter_forwards_projection_and_preserves_default(monkeypatch):
    async def check(method, path, params):
        assert method == "GET" and path == "/overview"
        return params

    monkeypatch.setattr(mcp_server, "request", check)
    scope = dict(start=START.isoformat(), end=END.isoformat(), property_id=1)
    assert asyncio.run(mcp_server.overview(**scope)) == {**scope, "projection": "full"}
    brief = {**scope, "projection": "compact"}
    assert asyncio.run(mcp_server.overview(**brief)) == brief
