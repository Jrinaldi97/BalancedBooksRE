"""End-to-end movement diagnostics using only synthetic books."""

import asyncio
from datetime import date
import json

import pytest
from sqlalchemy import event

from app.portfolio import mcp_server, models as m
from app.portfolio.service import Problem, control
from app.portfolio.card_workflows import card_state
from app.portfolio.transaction_register import movement_check
from tests.test_balancedbooks_portfolio import (
    bank_rows,
    journal,
    ln,
    portfolio as _portfolio,
    run,
)
from tests.test_movement_cards import BANK, ISSUER, _pair
from tests.test_portfolio_card_workflows import cards as _cards, coverage_data, payment

cards = _cards
portfolio = _portfolio
FIRST = date(2026, 1, 1)
LAST = date(2026, 3, 31)


def _adjust(c, source, cash=False):
    db, owner, account = c["db"], c["holder"], c["card_account"]
    return journal(
        db,
        owner,
        "2026-02-08",
        [
            ln(account, 8900),
            ln(c["bank"] if cash else control(db, owner, "suspense_credit"), -8900),
            ln(account, -500),
            ln(control(db, owner, "suspense_debit"), 500),
        ],
        kind="card_settlement_provisional",
        source=source,
    )["event_id"]


@pytest.mark.parametrize("posted", [False, True])
def test_provisional_settlement_preserves_repayment_and_open_review(cards, posted):
    db = cards["db"]
    result, (bank, issuer), _ = payment(cards, amount=21000, posted=posted)
    src = {
        "observed_issuer_activity": False,
        "settlement_payment_observation_id": issuer,
        "bank_payment_observation_id": bank,
        "card_id": cards["card"],
        "document_ids": [11, 12],
        "file": "private.txt",
        "rationale": "privileged",
    }
    eid = _adjust(cards, src)
    previous = [
        (r.id, r.status) for r in db.query(m.ReviewItem).order_by(m.ReviewItem.id)
    ]
    assert result["open_coverage_review_ids"]
    statements = []

    def trace(*args):
        statements.append(args[2].lstrip().split()[0])

    event.listen(db.get_bind(), "before_cursor_execute", trace)
    try:
        output = movement_check(db, cards["card_account"], FIRST, LAST, 0, 2, None)
        explained = movement_check(
            db, cards["card_account"], FIRST, LAST, 0, 2, None, "explained"
        )
        cash = movement_check(db, cards["bank"], FIRST, LAST, 0, 2, None)
    finally:
        event.remove(db.get_bind(), "before_cursor_execute", trace)
    assert set(statements) <= {"BEGIN", "SELECT"}
    assert [
        (r.id, r.status) for r in db.query(m.ReviewItem).order_by(m.ReviewItem.id)
    ] == previous
    assert cash["observed_cents"] == cash["ledger_movement_cents"] == -21000
    assert cash["discrepancies"] == 0
    assert output["observed_cents"] == 21000
    assert output["ledger_movement_cents"] == 29400
    assert output["provisional_settlement_cents"] == 8400
    assert (
        output["discrepancies"]
        == output["classification_counts"]["provisional_settlement"]
        == 1
    )
    assert output["classification_counts"]["observation"] == 0
    assert explained["discrepancies"] == 1 and explained["rows"] == []
    (row,) = output["rows"]
    assert row["event_id"] == eid and row["type"] == "provisional_settlement"
    assert row["card_debit_cents"] == 8900 and row["card_credit_cents"] == 500
    assert row["amount_cents"] == 8400
    assert row["source_document_ids"] == [11, 12]
    assert row["requires_accounting_review"] is True
    assert row["separate_repayment"] == {
        "card_activity_id": result["card_activity_id"],
        "issuer_observation_id": issuer,
        "bank_observation_id": bank,
        "amount_cents": 21000,
        "returned_cents": 0,
    }
    assert "priv" not in json.dumps(output)


@pytest.mark.parametrize(
    "source, cash",
    [
        ({}, False),
        ({"observed_issuer_activity": True}, False),
        ({"observed_issuer_activity": 0}, False),
        ({"observed_issuer_activity": False}, True),
    ],
)
def test_settlement_name_does_not_establish_noncash_status(cards, source, cash):
    eid = _adjust(cards, source, cash)
    for account in (
        [cards["card_account"], cards["bank"]] if cash else [cards["card_account"]]
    ):
        packet = movement_check(cards["db"], account, FIRST, LAST, 0, 2, None)
        assert packet["discrepancies"] == 1
        assert packet["provisional_settlement_cents"] == 0
        assert packet["rows"][0]["event_id"] == eid
        assert packet["rows"][0]["type"] == "unassigned_journal"


def test_unsupported_references_are_never_echoed_as_repayments(cards):
    _, (bid, iid), _ = payment(cards)
    for bank_id in (bid + 99, True, [], 2**90):
        _adjust(
            cards,
            {
                "observed_issuer_activity": False,
                "document_ids": [True, "secret"],
                "card_id": cards["card"],
                "bank_payment_observation_id": bank_id,
                "settlement_payment_observation_id": iid,
            },
        )
    p = movement_check(cards["db"], cards["card_account"], FIRST, LAST, 0, 10, None)
    assert len(p["rows"]) == p["discrepancies"] == 4
    assert all(
        "separate_repayment" not in r and "source_document_ids" not in r
        for r in p["rows"]
    )


def test_both_views_page_independently_and_keep_real_exceptions(cards):
    db, account = cards["db"], cards["card_account"]
    paired = _pair(cards)
    _pair(cards, 2, "clearing")
    _adjust(cards, {"observed_issuer_activity": False})
    # Independent movements of opposite signs are still two exceptions.
    for value in (500, -500):
        journal(
            db,
            cards["holder"],
            BANK,
            [ln(account, value), ln(cards["expense"], -value)],
        )
    for view, size in (("discrepancies", 5), ("explained", 2)):
        packet = movement_check(db, account, FIRST, LAST, 0, 20, None, view)
        assert len(packet["rows"]) == size
        assert packet["discrepancies"] == 5 and packet["explained"] == 2
        assert packet["classification_counts"]["unassigned_journal"] == 4
        assert packet["follow_up_counts"]["card_pairs_crossing_months"] == 1
        for n in range(size + 1):
            page = movement_check(
                db, account, FIRST, LAST, n, 1, packet["book_digest"], view
            )
            assert page["rows"] == packet["rows"][n : n + 1]
            assert page["next_offset"] == (n + 1 if n + 1 < size else None)
            assert page["classification_counts"] == packet["classification_counts"]
        with pytest.raises(Problem, match="Refresh"):
            movement_check(db, account, FIRST, LAST, 1, 1, "stale", view)
    day = movement_check(db, account, BANK, BANK, 0, 5, None, "explained")
    assert day["observations"] == day["ledger_movement_cents"] == 0
    assert [row["event_id"] for row in day["rows"]] == [r[0] for r in paired]
    assert all("follow_up" in row for row in day["rows"])
    issuer = movement_check(db, account, ISSUER, ISSUER, 0, 5, None)
    assert (
        issuer["observations"] == 2
        and issuer["discrepancies"] == issuer["explained"] == 0
    )
    assert issuer["ledger_movement_cents"] == issuer["observed_cents"] == 1000


@pytest.mark.parametrize(
    "variant", ["reused", "issuer_amount", "duplicate", "descendant", "wrong_issuer"]
)
def test_bad_pair_cannot_hide_a_missing_or_conflicting_payment(cards, variant):
    db, account = cards["db"], cards["card_account"]
    pair = _pair(cards, variant=variant)
    packet = movement_check(db, account, BANK, BANK, 0, 20, None)
    assert packet["explained"] == 0 and packet["discrepancies"] >= 2
    assert {r[0] for r in pair} <= {r["event_id"] for r in packet["rows"]}


def test_movement_api_and_plugin_page_without_disclosing_journal_source(
    portfolio, client, monkeypatch
):
    db, owner, bank, _, income = portfolio
    bank_rows(
        db, bank, [dict(date="2026-02-04", amount_cents=120, description="Unposted")]
    )
    eid = journal(
        db,
        owner,
        BANK,
        [ln(bank, 500), ln(income, -500)],
        kind="opening_balance",
        source={"file": "private.txt"},
    )["event_id"]
    params = dict(
        account_id=bank, start=FIRST.isoformat(), end=LAST.isoformat(), limit=1
    )
    path = "/api/portfolio/movement-check"
    assert client.get(path, params={**params, "view": "unsupported"}).status_code == 422

    async def request(method, uri, params):
        assert method == "GET" and uri == "/movement-check"
        response = client.get(path, params=params)
        assert response.status_code == 200
        return response.json()

    monkeypatch.setattr(mcp_server, "request", request)
    first = asyncio.run(mcp_server.movement_check(**params))
    assert first["discrepancies"] == 2 and first["explained"] == 1
    assert first["rows"][0]["type"] == "observation" and first["next_offset"] == 1
    second = asyncio.run(
        mcp_server.movement_check(
            **params, offset=1, expected_book_digest=first["book_digest"]
        )
    )
    assert (
        second["rows"][0]["type"] == "unverified_opening"
        and second["rows"][0]["event_id"] == eid
    )
    assert second["next_offset"] is None and "private.txt" not in json.dumps(second)
    explained = asyncio.run(mcp_server.movement_check(**params, view="explained"))
    assert explained["rows"][0]["type"] == "declared_opening"
    assert explained["classification_counts"] == first["classification_counts"]
    assert explained["next_offset"] is None
    assert (
        client.get(
            path, params={**params, "view": "explained", "offset": 1}
        ).status_code
        == 409
    )


def test_repayment_returns_remain_visible_on_provisional_evidence(cards):
    result, (bid, iid), _ = payment(cards)
    payment(
        cards,
        code="RETURN",
        amount=3000,
        bank_date="2026-02-10",
        issuer_date="2026-02-11",
        operation="return_card_repayment",
        original_payment_id=result["card_activity_id"],
        item="PAYMENT",
    )
    _adjust(
        cards,
        {
            "observed_issuer_activity": False,
            "card_id": cards["card"],
            "bank_payment_observation_id": bid,
            "settlement_payment_observation_id": iid,
        },
    )
    p = movement_check(cards["db"], cards["card_account"], FIRST, LAST, 0, 10, None)
    assert p["discrepancies"] == 1
    assert p["rows"][0]["separate_repayment"]["returned_cents"] == 3000
    assert p["observed_cents"] == 7000


def test_duplicate_payment_and_mislabelled_adjustment_remain_exceptions(cards):
    _, (_, iid), _ = payment(cards)
    db, account = cards["db"], cards["card_account"]
    journal(
        db,
        cards["holder"],
        "2026-02-08",
        [ln(account, 10000), ln(cards["expense"], -10000)],
        source={"observation_id": iid},
    )
    unsupported = _adjust(
        cards, {"observed_issuer_activity": False, "observation_id": iid}
    )
    p = movement_check(db, account, FIRST, LAST, 0, 10, None)
    assert p["discrepancies"] == 2 and p["explained"] == 0
    mismatch, extra = p["rows"]
    assert mismatch["observation_id"] == iid and mismatch["observed_cents"] == 10000
    assert mismatch["identified_ledger_cents"] == 20000
    assert extra["event_id"] == unsupported and extra["type"] == "unassigned_journal"


def test_native_issuer_opening_matches_liability_sign_and_current_coverage(cards):
    db, account, owner = cards["db"], cards["card_account"], cards["holder"]
    equity = control(db, owner, "equity")
    eid = journal(
        db, owner, FIRST, [ln(account, -700), ln(equity, 700)], kind="opening"
    )["event_id"]
    initial = movement_check(db, account, FIRST, FIRST, 0, 5, None, "explained")
    assert initial["classification_counts"]["declared_opening"] == 1
    assert initial["opening_journal_cents"] == -700
    data = coverage_data(cards, opening=700)
    old = run(db, "record_card_coverage", **data)["card_coverage_id"]
    data["expected_state_digest"] = card_state(db, cards["card"], date(2026, 2, 28))[
        "state_digest"
    ]
    current = run(db, "record_card_coverage", supersedes_id=old, **data)[
        "card_coverage_id"
    ]
    checked = movement_check(db, account, FIRST, FIRST, 0, 5, None, "explained")
    assert checked["discrepancies"] == 0
    assert checked["ledger_movement_cents"] == 0
    assert checked["opening_journal_cents"] == -700
    (row,) = checked["rows"]
    assert row["event_id"] == eid and row["type"] == "verified_opening"
    assert (
        row["card_coverage_id"] == current and row["document_id"] == data["document_id"]
    )
    assert "reconciliation_id" not in row
    # A later unobserved movement invalidates the issuer statement even
    # if it lies outside the requested day.
    journal(db, owner, BANK, [ln(account, -100), ln(equity, 100)], kind="opening")
    invalid = movement_check(db, account, FIRST, FIRST, 0, 5, None)
    assert invalid["rows"][0]["type"] == "unverified_opening"
    assert invalid["discrepancies"] == 1 and invalid["explained"] == 0


@pytest.mark.parametrize("match", [True, False])
def test_documented_prior_day_card_opening_requires_the_same_statement(cards, match):
    db, account, owner = cards["db"], cards["card_account"], cards["holder"]
    day = date(2025, 12, 31)
    eid = journal(
        db,
        owner,
        day,
        [ln(account, -700), ln(control(db, owner, "equity"), 700)],
        kind="opening_balance",
        source={
            "opening_balance_cents": -700,
            "statement_start": FIRST.isoformat(),
            "sha256": ("a" if match else "b") * 64,
        },
    )
    run(
        db,
        "attach_document",
        code="ISSUERSTATEMENT",
        title="Issuer statement",
        locator="file:///synthetic/issuer.pdf",
        event_id=eid["event_id"],
        sha256=("a" if match else "b") * 64,
    )
    data = coverage_data(cards, opening=700)
    run(db, "record_card_coverage", **data)
    result = movement_check(db, account, day, day, 0, 5, None)
    assert result["discrepancies"] == int(not match)
    assert result["classification_counts"]["verified_opening"] == int(match)
