"""Annual payment review reads actual observations once, with conservative exclusions."""

import asyncio
from datetime import date
import json

import pytest

from app.portfolio import mcp_server, models as m
from app.portfolio.check_register import register as check_register
from app.portfolio.payee_payments import review
from app.portfolio.payees import register
from app.portfolio.service import control, Problem
from tests.test_balancedbooks_portfolio import (
    account,
    bank_rows,
    entity,
    run,
    portfolio as _portfolio,
)
from tests.test_portfolio_card_workflows import (
    cards as _cards,
    payment,
    purchase,
    reference,
)
from tests.test_portfolio_payees import assign, create
from tests.test_portfolio_review_workspace import document
from tests.test_portfolio_transfer_components import pair, request

portfolio = _portfolio
cards = _cards


def _spend(db, bank, offset, payee, amount, day="2026-01-01", rail="Check"):
    name = f"private memo {amount} {day}"
    oid = bank_rows(
        db,
        bank,
        [dict(date=day, amount_cents=-amount, payment_rail=rail, description=name)],
        name + ".csv",
    )[0]
    run(db, "post_bank", observation_id=oid, offset_account_id=offset, rationale=name)
    if payee:
        run(db, "assign_payee", **assign(db, oid, payee))
    return oid


def test_holder_threshold_filters_snapshot_and_drilldown(portfolio):
    db, owner, bank, expense, _ = portfolio
    pid = create(db)
    first = _spend(db, bank, expense, pid, 1001)
    other = account(db, owner, "other", "asset", "bank")
    second = _spend(db, other, expense, pid, 1002, "2026-12-31", "ACH")
    another = entity(db, "SECOND")
    other_bank = account(db, another, "checking", "asset", "bank")
    more = account(db, another, "cost", "cogs", "cogs")
    _spend(db, other_bank, more, pid, 2002)
    _spend(db, other, expense, pid, 7000, "2025-12-31")
    _spend(db, bank, expense, pid, 7001, "2027-01-01")
    _spend(db, bank, expense, None, 3800)
    before = db.query(m.RequestRecord).count()
    report = review(db, 2026, threshold_cents=2003)
    assert report["group_count"] == 3
    assert [g["meets_threshold"] for g in report["groups"]] == [True, False, None]
    assert [g["direct_cents"] for g in report["groups"]] == [2003, 2002, 0]
    assert (
        report["observations"]
        == register(db, start="2026-01-01", end="2026-12-31", counts_only=True)[
            "observations"
        ]
        == 4
    )
    assert report["totals"]["direct"]["outgoing_cents"] == 4005
    assert report["reason_counts"] == {"expense_payment": 3, "unresolved_payee": 1}
    assert report["groups"][2]["payee_id"] is None
    scope = dict(entity_id=owner, payee_id=pid)
    assert (
        review(db, 2026, account_id=other, **scope)["groups"][0]["direct_cents"] == 1002
    )
    result = review(db, 2026, limit=1, view="transactions", **scope)
    assert (
        result["transactions"][0]["observation_id"] == first
        and result["next_offset"] == 1
    )
    assert result["transactions"][0]["expense_account_id"] == expense
    assert result["totals"] == review(db, 2026, **scope)["totals"]
    with pytest.raises(Problem, match="Restart"):
        review(db, 2026, offset=1, view="transactions", **scope)
    follow = dict(
        offset=1, expected_book_digest=result["book_digest"], view="transactions"
    )
    page2 = review(db, 2026, **follow, **scope)
    assert page2["transactions"][0]["observation_id"] == second
    assert page2["next_offset"] is None
    for private in (
        "private memo",
        "1 Main St",
        "West Tools LLC",
        "Source matched",
        "tax_id",
        "contact",
    ):
        assert private not in json.dumps([report, result, page2])
    assert db.query(m.RequestRecord).count() == before
    run(db, "assign_payee", **assign(db, first, None))
    with pytest.raises(Problem, match="Restart"):
        review(db, 2026, **follow, **scope)
    assert review(db, 2026, **scope)["groups"][0]["direct_cents"] == 1002


def test_outgoing_review_reasons_and_nonpayments(portfolio):
    db, owner, bank, expense, _ = portfolio
    pid = create(db)
    _spend(db, bank, expense, pid, 201, rail="Other/Unknown")
    _spend(db, bank, expense, pid, 202, rail="Internal-Bank")
    _spend(db, bank, expense, pid, 203, rail="Debit Card")
    _spend(db, bank, control(db, owner, "equity"), pid, 204)
    _spend(db, bank, expense, pid, -205)
    _spend(db, bank, None, pid, 206)
    _spend(
        db, bank, expense, db.query(m.Payee.id).filter_by(entity_id=owner).scalar(), 207
    )
    row = dict(
        date="2026-01-15", amount_cents=-208, description="Payment", payment_rail="ACH"
    )
    original = bank_rows(db, bank, [row], "a.csv")[0]
    run(db, "assign_payee", **assign(db, original, pid))
    duplicate = bank_rows(db, bank, [row], "b.csv")[0]
    report = review(db, 2026)
    assert report["observations"] == 8
    assert report["reason_counts"] == {
        "uncertain_rail": 2,
        "debit_card": 1,
        "expense_not_established": 1,
        "receipt": 1,
        "open_classification_review": 1,
        "portfolio_entity": 1,
        "unposted": 1,
    }
    assert report["totals"]["incoming"]["incoming_cents"] == 205
    assert report["totals"]["card"]["outgoing_cents"] == 203
    assert (
        report["totals"]["review"]["outgoing_cents"]
        == 201 + 202 + 204 + 206 + 207 + 208
    )
    run(
        db,
        "resolve_duplicate",
        observation_id=duplicate,
        original_id=original,
        evidence="Same observation",
    )
    assert report["totals"] == review(db, 2026)["totals"]
    assert not review(db, 2026, bucket="direct")["groups"]


def test_classification_date_is_not_the_payment_date(portfolio):
    db, _, bank, expense, _ = portfolio
    pid = create(db)
    oid = _spend(db, bank, None, pid, 3801, "2026-12-31", "Wire")
    unresolved = (
        db.query(m.ReviewItem).filter_by(code="suspense", observation_id=oid).one()
    )
    assert review(db, 2026)["totals"]["review"]["observations"] == 1
    correction = run(
        db,
        "correct_suspense",
        review_id=unresolved.id,
        account_id=expense,
        date="2027-01-10",
        evidence="Confirmed repair invoice",
    )
    (row,) = review(db, 2026, view="transactions")["transactions"]
    assert row["bucket"] == "direct"
    assert row["event_id"] != row["expense_event_id"] == correction["event_id"]
    assert row["date"] == "2026-12-31" and row["amount_cents"] == -3801
    assert review(db, 2027)["observations"] == 0


def test_current_evidence_conflicts_hold_only_the_disputed_payment(portfolio):
    db, _, bank, expense, _ = portfolio
    pid = create(db)
    disputed = _spend(db, bank, expense, pid, 2500)
    _spend(db, bank, expense, pid, 1500)

    def record(kind, supersedes=None):
        return run(
            db,
            "record_transaction_research",
            observation_id=disputed,
            kind=kind,
            description="Private check research",
            confidence="confirmed",
            sources=[dict(kind="check_front", reference="Private image")],
            supersedes_id=supersedes,
        )["record"]["id"]

    first = record("evidence_conflict")
    second = record("evidence_conflict")
    record("confirmed_fact", first)
    held = review(db, 2026, threshold_cents=4000)
    assert held["reason_counts"] == {"evidence_conflict": 1, "expense_payment": 1}
    assert held["groups"][0]["meets_threshold"] is False
    assert held["payment_screen"]["direct_outgoing_cents"] == 1500
    assert held["payment_screen"]["review_outgoing_cents"] == 2500
    rows = review(db, 2026, status="confirmed", view="transactions", bucket="review")
    (row,) = rows["transactions"]
    assert row["observation_id"] == disputed and row["reason"] == "evidence_conflict"
    assert "Private" not in json.dumps(rows)

    record("confirmed_fact", second)
    with pytest.raises(Problem, match="Restart"):
        review(db, 2026, expected_book_digest=held["book_digest"])
    cleared = review(db, 2026, threshold_cents=4000)
    assert cleared["reason_counts"] == {"expense_payment": 2}
    assert cleared["groups"][0]["meets_threshold"] is True
    assert cleared["payment_screen"]["direct_outgoing_cents"] == 4000


def test_legacy_status_whitespace_matches_payee_and_check_registers(portfolio):
    db, _, bank, expense, _ = portfolio
    pid = create(db)
    statuses = [
        {"activity_status": " \tPending\r"},
        {"transaction_status": "\u00a0dEcLiNeD\n"},
        {"status": " Declined "},
        {"activity_status": "posted", "status": " PENDING "},
        {"transaction_status": " Posted "},
        {},
    ]
    ids = [_spend(db, bank, expense, pid, 100 + i) for i in range(len(statuses))]
    for oid, flags in zip(ids, statuses):
        obs = db.get(m.BankObservation, oid)
        obs.source = {**obs.source, **flags}
    db.flush()
    payments = review(db, 2026, view="transactions")
    payees = register(db, start="2026-01-01", end="2026-12-31")
    checks = check_register(db, date(2026, 1, 1), date(2026, 12, 31))
    for rows in (payments["transactions"], payees["transactions"], checks["rows"]):
        assert [r["observation_id"] for r in rows] == ids[-2:]
    assert payments["payment_screen"]["direct_outgoing_cents"] == 209
    assert checks["totals"]["outgoing_cents"] == 209


def _suspense(db, oid):
    item = db.query(m.ReviewItem).filter_by(code="suspense", observation_id=oid).one()
    return dict(review_id=item.id, **reference(db, oid))


@pytest.mark.parametrize("was_posted", [False, True])
def test_partial_bill_settlement_and_cross_year_return(portfolio, was_posted):
    db, owner, bank, expense, _ = portfolio
    pid = create(db)
    item = run(
        db,
        "recognize",
        code="PAYABLE",
        entity_id=owner,
        date="2025-12-31",
        kind="expense",
        account_id=expense,
        control_id=control(db, owner, "payable"),
        amount_cents=30000,
        description="December bill",
        evidence="Invoice",
    )["item_id"]
    paid, returned = bank_rows(
        db,
        bank,
        [
            dict(date="2026-01-09", amount_cents=-9999, payment_rail="Wire"),
            dict(date="2027-01-04", amount_cents=700, payment_rail="Wire"),
        ],
    )
    if was_posted:
        run(db, "post_bank", observation_id=paid, rationale="Statement")
        run(
            db,
            "correct_posted_settlement",
            item_id=item,
            evidence="Partial settlement",
            **_suspense(db, paid),
        )
    else:
        run(
            db,
            "settle",
            item_id=item,
            observation_id=paid,
            evidence="Partial settlement",
        )
    run(db, "assign_payee", **assign(db, paid, pid))
    assert review(db, 2025)["observations"] == 0
    assert review(db, 2026)["groups"][0]["direct_cents"] == 9999
    (row,) = review(db, 2026, view="transactions")["transactions"]
    assert row["reason"] == "expense_settlement" and row["item_id"] == item
    assert (row["expense_event_id"] != row["event_id"]) == was_posted
    run(
        db,
        "return_settlement",
        item_id=item,
        observation_id=returned,
        evidence="Returned",
    )
    assert review(db, 2026)["reason_counts"] == {"item_has_return": 1}
    assert review(db, 2026, bucket="direct")["observations"] == 0
    incoming = review(db, 2027)
    assert incoming["reason_counts"] == {"settlement_return": 1}
    assert incoming["totals"]["incoming"]["incoming_cents"] == 700


@pytest.mark.parametrize("kind", ["reimbursement", "refund"])
def test_only_current_application_blocks_a_direct_payment(portfolio, kind):
    db, owner, bank, expense, _ = portfolio
    pid = create(db)
    src = _spend(db, bank, expense, pid, 1800)
    dst = _spend(db, bank, control(db, owner, "equity"), pid, -1000, "2026-02-17")
    data = dict(
        source_observation_id=src,
        settlement_observation_id=dst,
        kind=kind,
        amount_cents=1000,
        evidence=document(db),
    )
    result = run(db, "link_observation_application", **data)["record"]
    linked = review(db, 2026)
    assert linked["reason_counts"] == {"linked_" + kind: 2}
    assert linked["totals"]["review"]["outgoing_cents"] == 1800
    assert linked["totals"]["incoming"]["incoming_cents"] == 1000
    run(
        db,
        "link_observation_application",
        **data,
        supersedes_id=result["id"],
        reverse=True,
    )
    assert review(db, 2026)["groups"][0]["direct_cents"] == 1800


def test_card_repayment_return_and_new_attempt_never_count_as_purchases(cards):
    db = cards["db"]
    pid = create(db)
    purchase(cards)
    original, ids, _ = payment(cards, amount=6000)
    run(
        db,
        "set_payment_rail",
        observation_id=ids[0],
        expected_payment_rail="Other/Unknown",
        payment_rail="ACH",
        evidence="Bank collection",
    )
    run(db, "assign_payee", **assign(db, ids[0], pid))
    returned, _, _ = payment(
        cards,
        amount=1000,
        code="RETURN",
        bank_date="2026-03-01",
        issuer_date="2026-03-02",
        item="PAYMENT",
        operation="return_card_repayment",
        original_payment_id=original["card_activity_id"],
    )
    payment(
        cards,
        amount=1000,
        code="RETRY",
        bank_date="2026-03-03",
        issuer_date="2026-03-04",
        retry_of_return_id=returned["card_activity_id"],
    )
    report = review(db, 2026)
    assert report["reason_counts"] == {
        "card_purchase": 1,
        "card_repayment": 4,
        "card_repayment_return": 2,
    }
    assert set(report["totals"]) == {"card"}
    assert report["observations"] == 7
    assert review(db, 2026, payee_id=pid)["groups"][0]["direct_cents"] == 0


def test_transfer_overrides_full_and_partial_links(portfolio):
    db, owner, bank, _, _ = portfolio
    pid = create(db)
    dst = account(db, owner, "checking2", "asset", "bank")
    out = bank_rows(
        db, bank, [dict(date="2026-02-02", amount_cents=-500, payment_rail="ACH")]
    )[0]
    inc = bank_rows(db, dst, [dict(date="2026-02-03", amount_cents=500)], "dst.csv")[0]
    run(
        db,
        "match_transfer",
        withdrawal_id=out,
        deposit_id=inc,
        purpose="internal",
        item="transfer-1",
        evidence="Paired source",
    )
    run(db, "assign_payee", **assign(db, out, pid))
    ids = pair(portfolio, 200, 200)
    run(
        db,
        "link_classified_transfer",
        withdrawal=reference(db, ids[0]),
        deposit=reference(db, ids[1]),
        evidence="Exact whole transfer",
    )
    ids = pair(portfolio, 300, 450)
    run(db, "associate_transfer_component", **request(db, ids, 300))
    report = review(db, 2026, view="transactions")
    assert report["reason_counts"] == {
        "linked_transfer": 4,
        "transfer_components": 1,
        "partial_transfer": 1,
    }
    assert report["observations"] == 6
    assert review(db, 2026, payee_id=pid)["totals"]["transfer"]["outgoing_cents"] == 500
    linked = review(db, 2026, status="linked_transfer", view="transactions")
    assert [r["observation_id"] for r in linked["transactions"]] == [inc]


def test_pooled_bank_and_subsequent_intercompany_transfer(portfolio):
    db, holder, _, _, _ = portfolio
    other = entity(db, "OTHER")
    pid = create(db)
    unknown = run(db, "create_party", code="UNKNOWN", name="Unresolved owner")[
        "party_id"
    ]
    ids = []
    for eid, amount in ((holder, -8000), (other, 8000)):
        bank = account(db, eid, "pool", "asset", "bank", pooled=True)
        fund = run(
            db,
            "create_fund",
            code=f"U{eid}",
            holder_entity_id=eid,
            beneficiary_id=unknown,
            purpose="unresolved",
        )["fund_id"]
        oid = bank_rows(
            db,
            bank,
            [dict(date="2026-01-15", amount_cents=amount, payment_rail="ACH")],
            f"pool-{eid}.csv",
        )[0]
        run(db, "post_bank", observation_id=oid, fund_id=fund, rationale="Statement")
        ids.append(oid)
    run(db, "assign_payee", **assign(db, ids[0], pid))
    assert review(db, 2026)["reason_counts"] == {"pooled_bank": 1, "receipt": 1}
    run(
        db,
        "correct_posted_intercompany",
        withdrawal=_suspense(db, ids[0]),
        deposit=_suspense(db, ids[1]),
        purpose="advance",
        item="Loan-1",
        date="2026-01-15",
        evidence="Both statements and confirmed advance",
    )
    result = review(db, 2026)
    assert result["reason_counts"] == {"linked_transfer": 2}
    assert result["totals"]["transfer"] == dict(
        observations=2,
        outgoing_cents=8000,
        incoming_cents=8000,
    )


def test_rest_and_mcp_input_parity(client, portfolio, monkeypatch):
    db, owner, bank, expense, _ = portfolio
    pid = create(db)
    _spend(db, bank, expense, pid, 5100)
    params = dict(
        year=2026,
        view="transactions",
        bucket="direct",
        entity_id=owner,
        payee_id=pid,
        account_id=bank,
        threshold_cents=5100,
        status="confirmed",
        offset=0,
        limit=10,
    )
    path = "/payee-payment-review"

    def get(params):
        return client.get("/api/portfolio" + path, params=params)

    response = get(params)
    assert response.status_code == 200, response.text
    assert response.json() == review(db, **params)
    for bad in (
        {},
        {"year": 0},
        {"year": 10000},
        {"bucket": "all"},
        {"status": "unknown"},
        {"view": "foo"},
        {"threshold_cents": 0},
        {"entity_id": -1},
        {"payee_id": 0},
        {"limit": 201},
    ):
        assert get({**params, **bad} if bad else {}).status_code == 422
    tools = {t.name: t for t in asyncio.run(mcp_server.mcp.list_tools())}
    assert tools["payee_payment_review"].annotations.readOnlyHint

    async def fake(method, route, params):
        assert (method, route) == ("GET", path)
        return params

    monkeypatch.setattr(mcp_server, "request", fake)
    assert asyncio.run(mcp_server.payee_payment_review(**params)) == params


def test_unidentified_outflows_stay_visible_when_direct_is_empty(portfolio):
    db, _, bank, expense, _ = portfolio
    pid = create(db)
    _spend(db, bank, expense, pid, 101, rail="Other/Unknown")
    _spend(db, bank, expense, None, 202, rail="ACH")
    _spend(db, bank, expense, None, 303, rail="Debit Card")
    _spend(db, bank, expense, None, -404)
    _spend(db, bank, expense, None, 505, rail="Wire")
    fake_tax_id = "000-00-" + "1357"
    fake_account = fake_tax_id.replace("-", "")
    data = dict(
        date="2026-01-20",
        amount_cents=-111,
        payment_rail="Zelle",
        description="Zelle payment to Example Plumbing for " + (fake_tax_id + " ") * 45,
        reference=fake_account + " " + "Check " * 21,
    )
    oid = bank_rows(db, bank, [data], "statement.csv")[0]
    run(
        db,
        "post_bank",
        observation_id=oid,
        offset_account_id=expense,
        rationale="Receipt",
    )
    empty = review(db, 2026, bucket="direct", threshold_cents=100)
    assert not empty["totals"] and empty["group_count"] == 0
    screen = empty["payment_screen"]
    assert screen["direct_outgoing_cents"] == 0
    assert screen["review_outgoing_cents"] == 101 + 202 + 505 + 111
    assert screen["unidentified_review_outgoing_cents"] == 202 + 505 + 111
    assert set(screen["unidentified_review_by_rail"]) == {"ACH", "Wire", "Zelle"}
    assert "still need review" in screen["caution"]
    packet = review(db, 2026, status="unresolved", view="transactions", bucket="review")
    assert packet["observations"] == 3
    assert packet["payment_screen"]["review_outgoing_cents"] == 202 + 505 + 111
    clues = packet["transactions"][-1]["source_clues"]
    assert clues["statement_name"] == "Example Plumbing"
    assert len(clues["description"]) <= 240 and len(clues["reference"]) <= 80
    assert "*****1357" in clues["reference"]
    assert fake_tax_id not in json.dumps(packet) and fake_account not in json.dumps(
        packet
    )
    assert "source_clues" not in json.dumps(review(db, 2026))


def test_same_name_different_ids_do_not_combine(portfolio):
    db, _, bank, expense, _ = portfolio
    pid = create(db)
    another = run(
        db,
        "create_payee",
        kind="person",
        code="distinct",
        display_name="West Tools",
        evidence="Separate identity",
    )["payee_id"]
    _spend(db, bank, expense, pid, 5500)
    _spend(db, bank, expense, another, 5501)
    result = review(db, 2026, threshold_cents=6000)
    assert result["payment_screen"]["direct_outgoing_cents"] == 11001
    assert [g["meets_threshold"] for g in result["groups"]] == [False, False]
    assert [g["payee_id"] for g in result["groups"]] == [another, pid]


def test_payment_review_rejects_invalid_scope_instead_of_an_empty_direct_total(
    portfolio, client
):
    db, owner, bank, expense, _ = portfolio
    other = entity(db, "OTHER")
    for fields in (
        {"account_id": expense},
        {"entity_id": other, "account_id": bank},
        {"entity_id": 10**31},
        {"payee_id": 9999999},
    ):
        with pytest.raises(Problem):
            review(db, 2026, **fields)
    assert review(db, 2026, entity_id=owner, account_id=bank)["observations"] == 0
    for path, values in [
        ("payee-payment-review", dict(year=2026, payee_id=10**31)),
        (
            "statement-pack",
            dict(start="2026-01-01", end="2026-01-31", entity_id=10**31),
        ),
        (
            "statement-activity",
            dict(start="2026-01-01", end="2026-01-31", account_id=10**31),
        ),
        (
            "check-register",
            dict(start="2026-01-01", end="2026-01-31", account_id=10**31),
        ),
        ("shortage-register", dict(through="2026-01-31", entity_id=10**31)),
        ("bank-accounts", dict(entity_id=10**31)),
    ]:
        assert client.get("/api/portfolio/" + path, params=values).status_code in (
            409,
            422,
        )
