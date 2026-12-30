"""Native recognition-date register on synthetic applications and reversals."""

import asyncio
from datetime import date
import json

import pytest
from sqlalchemy import event

from app.portfolio import mcp_server, models as m
from app.portfolio.card_invoices import invoice_state
from app.portfolio.open_items import register
from app.portfolio.service import Problem, control
from tests import test_portfolio_card_invoices as invoices
from tests import test_portfolio_card_workflows as issuer
from tests import test_portfolio_owner_distributions as owners
from tests.test_balancedbooks_portfolio import (
    account,
    bank_rows,
    entity,
    portfolio as _portfolio,
    run,
)

portfolio = _portfolio
cards = issuer.cards
distribution = owners.distribution
JAN = date(2026, 1, 31)
FEB = date(2026, 2, 28)
MAR = date(2026, 3, 31)
APR = date(2026, 4, 30)


def _item(p, code="BILL-A", day="2026-01-12", kind="expense", amount=10000, prop=None):
    db, holder, _, expense, income = p
    category = {"expense": expense, "income": income}.get(kind)
    if kind == "asset":
        category = account(db, holder, "machine", "asset", "asset")
    return run(
        db,
        "recognize",
        code=code,
        date=day,
        kind=kind,
        entity_id=holder,
        property_id=prop,
        account_id=category,
        control_id=control(db, holder, "receivable" if kind == "income" else "payable"),
        amount_cents=amount,
        description="Private item narrative",
        evidence="Private supporting evidence",
    )["item_id"]


def _apply(p, item_id):
    db, _, bank, _, _ = p
    ids = bank_rows(
        db,
        bank,
        [
            dict(date="2026-02-01", amount_cents=-6100),
            dict(date="2026-03-02", amount_cents=300),
            dict(date="2026-04-01", amount_cents=-4200),
        ],
    )
    for index, obs in enumerate(ids):
        run(
            db,
            "return_settlement" if index == 1 else "settle",
            item_id=item_id,
            observation_id=obs,
            evidence="Synthetic transfer evidence",
        )
    return ids


def test_applications_and_return_cutoffs_are_independent_of_recognition_window(
    portfolio,
):
    db = portfolio[0]
    item = _item(portfolio)
    ids = _apply(portfolio, item)
    for day, remaining, count in [
        (JAN, 10000, 0),
        (FEB, 3900, 1),
        (MAR, 4200, 2),
        (APR, 0, 3),
    ]:
        result = register(db, day, start=date(2026, 1, 12), end=date(2026, 1, 12))
        [row] = result["rows"]
        assert row["status"] == ("open" if remaining else "applied")
        assert row["remaining_cents"] == remaining and row["application_count"] == count
        assert row["date"] == "2026-01-12" and row["event_kind"] == "recognition"
        assert "Private" not in json.dumps(result)
        detail = register(
            db,
            day,
            view="applications",
            item_id=item,
            expected_book_digest=result["book_digest"],
        )
        assert detail["item_count"] == 1 and detail["row_count"] == count
        assert [r["source_observation_id"] for r in detail["rows"]] == ids[:count]
        assert [r["date"] for r in detail["rows"]] == [
            "2026-02-01",
            "2026-03-02",
            "2026-04-01",
        ][:count]
        assert [r["amount_cents"] for r in detail["rows"]] == [6100, -300, 4200][:count]
        assert detail["totals_by_kind"] == result["totals_by_kind"]
    assert result["totals_by_kind"]["expense"] == dict(
        item_count=1,
        exception_count=0,
        application_count=3,
        amount_cents=10000,
        positive_application_cents=10300,
        negative_application_cents=-300,
        applied_cents=10000,
        remaining_cents=0,
        open_remaining_cents=0,
    )
    assert register(db, APR, start=date(2026, 1, 13))["item_count"] == 0
    assert register(db, date(2026, 1, 11))["rows"] == []


def test_pagination_crosses_unapplied_and_partial_items_without_repeat(portfolio):
    db = portfolio[0]
    _item(portfolio, "OLDER", "2026-01-01", amount=5)
    item = _item(portfolio)
    _item(portfolio, "OTHER", "2026-01-12", "income", 4000)
    _apply(portfolio, item)
    for view, size in [("items", 3), ("applications", 3)]:
        full = register(db, APR, view=view)
        first = register(db, APR, view=view, limit=1)
        stamp = first["book_digest"]
        second = register(
            db,
            APR,
            view=view,
            limit=1,
            offset=first["next_offset"],
            expected_book_digest=stamp,
        )
        third = register(
            db,
            APR,
            view=view,
            limit=1,
            offset=second["next_offset"],
            expected_book_digest=stamp,
        )
        assert third["next_offset"] is None and third["row_count"] == size
        assert first["rows"] + second["rows"] + third["rows"] == full["rows"]
        assert (
            full["totals_by_kind"] == first["totals_by_kind"] == third["totals_by_kind"]
        )
        assert set(full["totals_by_kind"]) == {"expense", "income"}
    selected = register(db, APR, status="applied", kind="expense")
    assert selected["row_count"] == 1 and selected["rows"][0]["item_id"] == item
    assert selected["status_counts_before_filter"] == dict(
        open=1, applied=1, exception=0
    )
    _item(portfolio, "LATER", "2026-04-08")
    with pytest.raises(Problem) as error:
        register(db, APR, offset=1, expected_book_digest=stamp)
    assert error.value.code == "stale_export"


def test_scoped_items_do_not_net_income_expense_assets_or_parties(portfolio):
    db, holder, bank, *_ = portfolio
    prop = run(db, "create_property", code="P", name="Synthetic site")["property_id"]
    _item(portfolio, "ASSET", kind="asset", amount=13400, prop=prop)
    _item(portfolio, "INCOME", kind="income", amount=1000)
    _item(portfolio, "EXPENSE", kind="expense", amount=2000, prop=prop)
    party = run(db, "create_party", code="OUTSIDE", name="Outside party")["party_id"]
    for amount, kind in [(5000, "party_payable"), (-6000, "party_receivable")]:
        obs = owners.posted(db, bank, amount, "2026-01-19")
        run(
            db,
            "correct_posted_party_balance",
            observation=owners.spec(db, obs),
            party_id=party,
            code=kind,
            kind=kind,
            date="2026-01-19",
            evidence="Separate evidence",
        )
    other = entity(db, "OTHER")
    assert register(db, JAN, entity_id=other)["rows"] == []
    screen = register(db, JAN, entity_id=holder)
    assert {
        k: t["open_remaining_cents"] for k, t in screen["totals_by_kind"].items()
    } == {
        "asset": 13400,
        "income": 1000,
        "expense": 2000,
        "party_payable": 5000,
        "party_receivable": 6000,
    }
    assert all(
        r["party_id"] == party for r in screen["rows"] if r["kind"].startswith("party_")
    )
    assert set(register(db, JAN, property_id=prop)["totals_by_kind"]) == {
        "expense",
        "asset",
    }


def test_owner_custody_is_kept_by_exact_beneficiary_and_application(distribution):
    d, db = distribution, distribution["db"]
    first, second = owners.distribute(d)["custody_items"]
    run(db, "correct_posted_owner_custody_payout", **owners.payout(d, first, 10000))
    assert (
        register(db, JAN, kind="owner_custody")["totals_by_kind"]["owner_custody"][
            "open_remaining_cents"
        ]
        == 110001
    )
    a, b = register(db, FEB, kind="owner_custody")["rows"]
    assert (a["item_id"], b["item_id"]) == (first["item_id"], second["item_id"])
    assert [a["party_id"], b["party_id"]] == d["parties"]
    assert [a["fund_id"], b["fund_id"]] == d["funds"]
    assert (a["remaining_cents"], b["remaining_cents"]) == (45001, 55000)
    assert a["party_role"] == b["party_role"] == "owner_beneficiary"


def test_supplier_invoice_preserves_beneficiary_and_document_but_omits_private_sources(
    cards,
):
    db = cards["db"]
    component = invoices.invoice_component(cards, amount=4000, beneficiary=True)
    invoices.pay(cards, [component])
    assert register(db, FEB, entity_id=cards["holder"])["item_count"] == 0
    [item] = register(db, JAN, entity_id=cards["borrower"])["rows"]
    assert item["party_id"] == cards["party"] and item["party_role"] == "supplier"
    assert item["invoice_document_id"] == component["invoice"]["source"]["document_id"]
    assert item["amount_cents"] == item["remaining_cents"] == 10000
    assert "/synthetic" not in json.dumps(item)
    assert "d" * 64 not in json.dumps(item)
    state = invoice_state(db, item["code"])
    assert state["effective_payable_cents"]["modified_cash_bank_posting"] == 0
    assert (
        register(db, FEB)["rows"][0]["remaining_cents"]
        == state["remaining_cents"]
        == 6000
    )
    [application] = register(db, FEB, view="applications")["rows"]
    assert (
        application["event_kind"] == "card_purchase"
        and application["amount_cents"] == 4000
    )
    assert application["source_observation_id"] > 0


def test_shared_card_event_retains_each_item_on_application_pages(cards):
    db = cards["db"]
    invoices.pay(
        cards,
        [
            invoices.invoice_component(cards, code="BILL-A", amount=2000),
            invoices.invoice_component(cards, code="BILL-B", amount=10000),
        ],
    )
    first = register(db, FEB, view="applications", limit=1)
    second = register(
        db,
        FEB,
        view="applications",
        limit=1,
        offset=first["next_offset"],
        expected_book_digest=first["book_digest"],
    )
    a, b = first["rows"][0], second["rows"][0]
    assert a["event_id"] == b["event_id"]
    assert a["source_observation_id"] == b["source_observation_id"]
    assert a["application_id"] != b["application_id"]
    assert (a["item_status"], b["item_status"]) == ("open", "applied")
    assert first["totals_by_kind"] == second["totals_by_kind"]
    assert first["totals_by_kind"]["expense"]["applied_cents"] == 12000
    assert first["totals_by_kind"]["expense"]["open_remaining_cents"] == 8000
    applied = register(db, FEB, view="applications", status="applied", limit=1)
    assert applied["rows"] == [b] and applied["next_offset"] is None


def test_external_card_component_and_refund_are_distinct_from_supplier_payment(cards):
    db = cards["db"]
    _, _, charge = issuer.purchase(cards)
    [item] = register(db, FEB)["rows"]
    assert item["kind"] == "party_receivable" and item["party_id"] == cards["party"]
    obs = issuer.issuer_rows(
        cards, [dict(date="2026-02-03", amount_cents=200, external_id="refund")]
    )["observation_ids"][0]
    run(
        db,
        "record_card_refund",
        code="REFUND",
        card_id=cards["card"],
        observation=issuer.reference(db, obs),
        purchase_id=charge["card_activity_id"],
        components=[dict(key="party", amount_cents=200)],
        evidence="Partial refund",
    )
    [updated] = register(db, FEB)["rows"]
    assert updated["remaining_cents"] == 800
    [application] = register(db, FEB, view="applications")["rows"]
    assert (
        application["event_kind"] == "card_refund"
        and application["amount_cents"] == 200
    )


@pytest.mark.parametrize(
    "amount,reason",
    [
        (10400, "applications_exceed_item"),
        (-200, "returns_exceed_applications"),
    ],
)
def test_historical_exception_cannot_disappear_when_a_later_offset_restores_the_balance(
    portfolio, amount, reason
):
    db = portfolio[0]
    ident = _item(portfolio)
    # Simulate inherited application history without changing current write guards.
    for day, value in [(FEB, amount), (MAR, -amount)]:
        event_row = m.Event(
            code=day.isoformat(),
            kind="settlement",
            date=day,
            description="test",
            rationale="test",
            actor="fixture",
        )
        db.add(event_row)
        db.flush()
        db.add(
            m.ItemApplication(item_id=ident, event_id=event_row.id, amount_cents=value)
        )
    db.flush()
    assert register(db, JAN)["rows"][0]["status"] == "open"
    assert register(db, MAR, status="open")["item_count"] == 0
    result = register(db, MAR, status="exception")
    [row] = result["rows"]
    assert row["first_out_of_range_date"] == "2026-02-28"
    assert row["remaining_cents"] == 10000 and row["exceptions"] == [reason]
    assert result["totals_by_kind"]["expense"]["open_remaining_cents"] == 0
    assert result["totals_by_kind"]["expense"]["exception_count"] == 1


@pytest.mark.parametrize(
    "bad",
    [
        dict(offset=1),
        dict(offset=-1),
        dict(limit=0),
        dict(limit=201),
        dict(status="paid"),
        dict(kind="loan"),
        dict(view="rows"),
        dict(entity_id=0),
        dict(property_id=-1),
        dict(item_id=True),
        dict(start=APR, end=JAN),
        dict(end=APR),
    ],
)
def test_invalid_filters_cannot_expand_the_selection(portfolio, bad):
    with pytest.raises(Problem):
        register(portfolio[0], MAR, **bad)


def test_read_only_get_and_mcp_scope_and_sanitized_results(
    client, portfolio, monkeypatch
):
    db, holder, *_ = portfolio
    prop = run(db, "create_property", code="P", name="Synthetic site")["property_id"]
    private = "0" * 12
    item = _item(portfolio, code=private, prop=prop)
    ids = _apply(portfolio, item)
    params = dict(
        as_of="2026-04-30",
        start="2026-01-01",
        end="2026-01-31",
        entity_id=holder,
        property_id=prop,
        item_id=item,
        kind="expense",
        status="applied",
        view="applications",
        offset=0,
        limit=2,
    )
    path = "/api/portfolio/open-item-register"
    for bad in [
        {},
        {"as_of": "invalid"},
        {"kind": "arbitrary"},
        {"status": "paid"},
        {"view": "unsafe"},
        {"limit": 201},
        {"item_id": 0},
        {"entity_id": 0},
        {"property_id": -1},
    ]:
        assert (
            client.get(path, params={**params, **bad} if bad else {}).status_code == 422
        )
    assert client.get(path, params={**params, "offset": 1}).status_code == 409
    result = client.get(path, params=params).json()
    assert result["next_offset"] == 2
    assert [r["source_observation_id"] for r in result["rows"]] == ids[:2]
    assert all(r["code"] is None and r["code_withheld"] for r in result["rows"])
    assert private not in json.dumps(result)
    tools = {tool.name: tool for tool in asyncio.run(mcp_server.mcp.list_tools())}
    assert tools["open_item_register"].annotations.readOnlyHint

    async def request(method, route, params):
        assert method == "GET" and route == "/open-item-register"
        return client.get("/api/portfolio" + route, params=params).json()

    monkeypatch.setattr(mcp_server, "request", request)
    assert asyncio.run(mcp_server.open_item_register(**params)) == result
    [content] = asyncio.run(mcp_server.mcp.call_tool("open_item_register", params))
    assert json.loads(content.text) == result
    for bad in ({"item_id": True}, {"statuz": "open"}, {"status": "paid"}):
        rejected = asyncio.run(
            mcp_server.mcp.call_tool("open_item_register", {**params, **bad})
        )
        assert (
            rejected.isError
            and rejected.structuredContent["execution_state"] == "not_sent"
        )
    [last] = asyncio.run(
        mcp_server.open_item_register(
            **{**params, "offset": 2, "expected_book_digest": result["book_digest"]}
        )
    )["rows"]
    assert last["source_observation_id"] == ids[-1]


def test_one_hundred_items_use_batched_read_queries_and_no_writes(portfolio):
    db = portfolio[0]
    ident = _item(portfolio)
    item = db.get(m.OpenItem, ident)
    for number in range(99):
        db.add(
            m.OpenItem(
                code=f"ITEM-{number}",
                entity_id=item.entity_id,
                kind=item.kind,
                event_id=item.event_id,
                account_id=item.account_id,
                control_id=item.control_id,
                amount_cents=item.amount_cents,
                date=item.date,
            )
        )
    db.flush()
    statements = []

    def trace(conn, cursor, statement, *args):
        statements.append(statement.strip().split()[0].upper())

    event.listen(db.bind, "before_cursor_execute", trace)
    try:
        result = register(db, JAN, limit=100)
    finally:
        event.remove(db.bind, "before_cursor_execute", trace)
    assert result["item_count"] == len(result["rows"]) == 100
    assert 1 <= len(statements) <= 5 and set(statements) <= {"SELECT", "BEGIN"}
