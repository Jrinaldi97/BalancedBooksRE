"""An alert register must agree with a single assessment, never settle it."""

import asyncio
from datetime import date

import pytest

from app.portfolio import mcp_server, models as m
from app.portfolio.assessments import shortage_assessment
from app.portfolio.bank_accounts import bank_accounts
from app.portfolio.books_check import books_check
from app.portfolio.service import Problem
from app.portfolio.shortage_register import register
from tests.test_balancedbooks_portfolio import (
    correction_pool as _correction_pool,
    journal,
    ln,
    run,
    portfolio as _portfolio,
    entity,
)
from tests.test_portfolio_card_workflows import (
    cards as _cards,
    purchase,
    payment,
    coverage_data,
    issuer_rows,
)
from tests.test_portfolio_independent_shortages import _case as _pool_split

portfolio = _portfolio
cards = _cards
correction_pool = _correction_pool
START = date(2026, 1, 1)
END = date(2026, 3, 1)


def test_register_agrees_with_individual_assessments(portfolio):
    db, owner, bank, expense, income = portfolio
    for day, amount in (("2026-02-01", 110000), ("2026-02-07", 1500)):
        journal(db, owner, day, [ln(bank, -amount), ln(expense, amount)], observed=True)
    journal(
        db, owner, "2026-03-01", [ln(bank, 12000), ln(income, -12000)], observed=True
    )
    before = register(db, date(2026, 2, 1), entity_id=owner)
    assert before["open_alerts"] == before["excluded_after_cutoff"] == 1
    assert before["by_classification"] == {"unresolved_shortfall": 1}
    summary = register(db, END)
    assert summary["group_count"] == 1 and summary["open_alerts"] == 2
    group = summary["rows"][0]
    assert group["distinct_alert_dates"] == group["open_alerts"] == 2
    assert group["account_id"] == bank and group["scope"] == "bank"
    assert group["effective_current_balance_cents"] == 500
    assert summary["by_classification"] == {"historical_shortfall_later_nonnegative": 2}
    first = register(db, END, view="alerts", limit=1)
    assert first["next_offset"] == 1
    second = register(
        db, END, view="alerts", offset=1, expected_book_digest=first["book_digest"]
    )
    assert second["next_offset"] is None
    assert first["rows"][0]["review_id"] < second["rows"][0]["review_id"]
    for alert in first["rows"] + second["rows"]:
        evidence = shortage_assessment(db, alert["review_id"], END)
        assert alert["entity_id"] == owner
        for key in set(alert) - {"scope", "entity_id"}:
            assert alert[key] == evidence[key]
    for digest in (None, "stale"):
        with pytest.raises(Problem, match="Restart"):
            register(db, END, view="alerts", offset=1, expected_book_digest=digest)
    assert register(db, END, scope="fund")["open_alerts"] == 0
    assert (
        db.query(m.ReviewItem).filter_by(status="open", code="actual_shortage").count()
        == 2
    )


def test_unknown_and_conflicting_scope_do_not_disappear(portfolio):
    db, owner, bank, expense, _ = portfolio
    journal(
        db, owner, "2026-02-01", [ln(bank, -110000), ln(expense, 110000)], observed=True
    )
    review = db.query(m.ReviewItem).filter_by(code="actual_shortage").one()
    review.detail = "Unstructured historic description"
    db.flush()
    p = register(db, END, scope="unknown", view="alerts")
    assert p["open_alerts"] == 1
    assert p["rows"][0]["effective_current_balance_cents"] is None
    assert p["rows"][0]["classification"] == "unknown_alert_scope"
    assert register(db, END, account_id=bank)["open_alerts"] == 0
    with pytest.raises(Problem):
        register(db, END, account_id=bank, scope="unknown")
    with pytest.raises(Problem):
        register(db, END, account_id=bank, entity_id=entity(db, "OTHER"))


def test_retyped_shortages_follow_current_history_and_assessment_scope(portfolio):
    db, owner, bank, expense, _ = portfolio
    journal(
        db, owner, "2026-02-01", [ln(bank, -110000), ln(expense, 110000)], observed=True
    )
    review = db.query(m.ReviewItem).filter_by(code="actual_shortage").one()
    # The same description on an unrelated blocked review proves nothing.
    unrelated = m.ReviewItem(
        entity_id=owner, event_id=review.event_id, code="suspense", detail=review.detail
    )
    db.add(unrelated)
    db.flush()

    def retype(item, code):
        run(
            db,
            "retype_review",
            review_id=item.id,
            expected_code=item.code,
            new_code=code,
            evidence="Pending review of supporting records",
            source="Synthetic review",
        )

    retype(unrelated, "software_limitation")
    retype(review, "software_limitation")
    page = register(db, END, account_id=bank, view="alerts")
    assert page["open_alerts"] == 1 and not page["excluded_evidence_gaps"]
    assert page["by_review_code"] == {"software_limitation": 1}
    [alert] = page["rows"]
    proof = shortage_assessment(db, review.id, END)
    assert alert["review_id"] == review.id
    assert alert["review_code"] == proof["review_code"] == "software_limitation"
    assert alert["classification"] == proof["classification"] == "unresolved_shortfall"
    assert alert["effective_current_balance_cents"] == -10000
    assert register(db, START)["excluded_after_cutoff"] == 1

    retype(review, "evidence_gap")
    excluded = register(db, END)
    assert excluded["excluded_evidence_gaps"] == 1 and excluded["open_alerts"] == 0
    assert register(db, END, scope="fund")["excluded_evidence_gaps"] == 0
    with pytest.raises(Problem, match="actual shortage"):
        shortage_assessment(db, review.id, END)

    retype(review, "actual_shortage")
    restored = register(db, END)
    assert not restored["excluded_evidence_gaps"] and restored["open_alerts"] == 1
    assert restored["rows"][0]["by_review_code"] == {"actual_shortage": 1}
    assert review.status == unrelated.status == "open"


@pytest.mark.parametrize("same_day", [False, True])
@pytest.mark.parametrize("legacy", [False, True])
def test_pooled_shortage_groups_follow_each_dated_assessment(
    correction_pool, same_day, legacy
):
    db, blocked, sibling, _, _ = _pool_split(
        correction_pool, same_day=same_day, legacy=legacy
    )
    for day in (date(2026, 2, 1), END):
        page = register(db, day, view="alerts", scope="fund")
        assert {blocked.id, sibling.id} <= {r["review_id"] for r in page["rows"]}
        assert page["by_review_code"]["software_limitation"] == 1
        for alert in page["rows"]:
            proof = shortage_assessment(db, alert["review_id"], day)
            for key in set(alert) - {"scope", "entity_id"}:
                assert alert[key] == proof[key]


def test_fund_deltas_at_their_own_cutoff():
    from types import SimpleNamespace
    from unittest.mock import patch
    from app.portfolio.shortage_register import _balances

    rows = [
        dict(
            date="2026-01-01",
            line_id=1,
            fund_id=1,
            debit_cents=100,
            credit_cents=0,
            event_id=1,
        ),
        dict(
            date="2026-01-02",
            line_id=2,
            fund_id=2,
            debit_cents=0,
            credit_cents=55,
            event_id=2,
        ),
    ]
    allocations = {
        1: [
            (
                date(2026, 1, 3),
                3,
                [dict(fund_id=1, amount_cents=10), dict(fund_id=2, amount_cents=90)],
            ),
            (date(2026, 1, 4), 4, [dict(fund_id=2, amount_cents=100)]),
        ]
    }
    days = {"2026-01-02", "2026-01-03", "2026-01-04"}
    with patch(
        "app.portfolio.shortage_register.LedgerSnapshot",
        return_value=SimpleNamespace(rows=rows, allocations=allocations),
    ):
        result = _balances(None, 1, {1, 2}, END, days)
    for day, expected in zip(sorted(days), (-55, 35, 45)):
        raw, effective, revised = result[day]
        assert raw[2] == -55 and raw[None] == effective[None] == 45
        assert effective[2] == expected and revised == (day != min(days))


def test_inclusive_as_of_and_current_flags(client, portfolio):
    db, owner, bank, expense, _ = portfolio
    journal(
        db, owner, "2026-02-01", [ln(bank, -110000), ln(expense, 110000)], observed=True
    )
    assert (
        bank_accounts(db, owner, 0, 10, None, START)["accounts"][0]["balance_cents"]
        == 100000
    )
    res = client.get(
        "/api/portfolio/bank-accounts", params=dict(as_of="2026-02-01", entity_id=owner)
    )
    assert res.status_code == 200, res.text
    assert res.json()["accounts"][0]["balance_cents"] == -10000
    assert res.json()["accounts"][0]["open_linked_flags"] == 0
    r = client.get(
        "/api/portfolio/shortage-register",
        params=dict(through="2026-02-01", view="alerts"),
    )
    assert r.status_code == 200, r.text
    assert r.json()["rows"][0]["effective_historical_balance_cents"] == -10000
    assert (
        client.get(
            "/api/portfolio/shortage-register",
            params=dict(through="2026-02-01", limit=201),
        ).status_code
        == 422
    )
    assert (
        client.get(
            "/api/portfolio/shortage-register",
            params=dict(through="2026-02-01", offset=1),
        ).status_code
        == 409
    )


def test_card_intervals_use_the_same_inventory(cards):
    db = cards["db"]
    purchase(cards)
    payment(cards)
    coverage = coverage_data(cards)
    result = run(db, "record_card_coverage", **coverage)

    def statement(day):
        return next(
            row
            for row in bank_accounts(db, None, 0, 50, None, day)["accounts"]
            if row["account_id"] == cards["card_account"]
        )

    assert statement(START)["card_coverage_id"] is None
    assert statement(END)["card_coverage_id"] == result["card_coverage_id"]
    assert (
        statement(END)["last_statement_ending_cents"]
        == coverage["ending_liability_cents"]
    )
    check = books_check(db, None, 0, 1, None, "card_statements")
    assert check["statements_checked"] == 1 and check["exception_count"] == 0
    issuer_rows(
        cards,
        [dict(date="2026-02-20", amount_cents=-800, external_id="late")],
        name="late.csv",
    )
    check = books_check(db, None, 0, 1, None, "card_statements")
    assert check["exception_count"] == 1
    assert check["exceptions"][0]["coverage_id"] == result["card_coverage_id"]


def test_card_statement_uses_only_issuer_evidence_and_normal_liability(cards):
    db = cards["db"]
    purchase(cards)
    # A generic reconciliation records a signed balance. It cannot stand
    # in for issuer evidence, even before the first card coverage interval.
    legacy = run(
        db,
        "reconcile",
        account_id=cards["card_account"],
        start="2026-01-01",
        end="2026-02-02",
        opening_cents=0,
        ending_cents=-10000,
    )
    issuer = coverage_data(cards)
    run(db, "record_card_coverage", **issuer)
    run(
        db,
        "reconcile",
        account_id=cards["bank"],
        start="2026-02-01",
        end="2026-02-02",
        opening_cents=100000,
        ending_cents=100000,
    )

    def accounts(day):
        rows = bank_accounts(db, cards["holder"], 0, 50, None, day)["accounts"]
        return {row["role"]: row for row in rows}

    old = accounts(date(2026, 2, 2))
    assert old["bank"]["last_statement_ending_cents"] == 100000
    assert old["bank"]["last_statement_end"] == "2026-02-02"
    card = old["credit_card"]
    assert card["last_reconciliation_id"] == legacy["reconciliation_id"]
    assert card["last_statement_end"] is None
    assert card["last_statement_ending_cents"] is None
    assert card["last_statement_document_id"] is None
    current = accounts(END)["credit_card"]
    assert current["last_statement_end"] == issuer["end"]
    assert current["last_statement_document_id"] == issuer["document_id"]
    assert current["last_statement_ending_cents"] == current["balance_cents"] == 10000


def test_mcp_routes_forward_cutoffs(monkeypatch):
    async def request(method, path, params=None):
        assert method == "GET"
        return {"path": path, **params}

    monkeypatch.setattr(mcp_server, "request", request)
    assert (
        asyncio.run(mcp_server.shortage_register("2026-12-31", fund_id=5))["fund_id"]
        == 5
    )
    assert (
        asyncio.run(mcp_server.bank_accounts(as_of="2026-01-01"))["as_of"]
        == "2026-01-01"
    )
    assert (
        asyncio.run(mcp_server.books_check(check="card_statements"))["check"]
        == "card_statements"
    )
