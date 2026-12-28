"""Synthetic checks linked to evidence by identity, never by date or amount."""

import asyncio
from datetime import date
import json

import pytest
from sqlalchemy import event

from app.portfolio import mcp_server, models as m
from app.portfolio.check_register import register
from app.portfolio.service import Problem, control
from tests.test_balancedbooks_portfolio import (
    account,
    bank_rows,
    entity,
    journal,
    ln,
    portfolio as _portfolio,
    run,
)
from tests.test_portfolio_historical_proofs import revision_case
from tests.test_portfolio_payees import assign, create

portfolio = _portfolio
START = date(2026, 2, 1)
END = date(2026, 2, 28)


def _check(number, amount=-700, day=START):
    return dict(
        date=day.isoformat(),
        amount_cents=amount,
        reference=number,
        description="Sensitive memo 888877776666",
        payment_rail="Check",
    )


def _document(db, code, event_id, page):
    return run(
        db,
        "attach_document",
        code=code,
        event_id=event_id,
        page=page,
        title="Confidential check image",
        locator=f"file:///synthetic/private/{code}.pdf",
    )["document_id"]


def test_scope_exact_number_repeats_signed_totals_and_stable_pages(portfolio):
    db, owner, bank, *_ = portfolio
    other = entity(db, "SECOND")
    peer = account(db, other, "bank", "asset", "bank")
    ids = bank_rows(
        db,
        bank,
        [
            _check("0007", -900, END),
            _check("0007"),
            _check("7", 325),
            _check(""),
            _check(" \t"),
            _check("A-7"),
            _check("a-7"),
            _check("0007", day=date(2026, 1, 31)),
            _check("0007", day=date(2026, 3, 1)),
            dict(
                date=START,
                amount_cents=-9500,
                reference="0007",
                description="CHECK 0007",
            ),
            {**_check("0007", -750), "payment_rail": "ACH"},
        ],
    )
    other_id = bank_rows(db, peer, [_check("0007", -220)], "second.csv")[0]
    first = register(db, START, END, limit=1)
    assert first["totals"] == dict(
        observations=8,
        incoming_cents=325,
        outgoing_cents=4620,
        net_cents=-4295,
        missing_reference_count=2,
        repeated_number_count=1,
        repeated_observation_count=2,
    )
    [row] = first["rows"]
    assert row["observation_id"] == ids[1] and row["check_number"] == "0007"
    assert row["same_account_count"] == 2 and row["repeated_number"]
    assert first["next_offset"] == 1
    next_page = register(
        db,
        START,
        END,
        offset=first["next_offset"],
        expected_book_digest=first["book_digest"],
    )
    assert first["totals"] == next_page["totals"] and next_page["next_offset"] is None
    assert [r["observation_id"] for r in next_page["rows"]] == ids[2:7] + [
        other_id,
        ids[0],
    ]

    exact = register(db, START, END, check_number="0007")
    assert [r["same_account_count"] for r in exact["rows"]] == [2, 1, 2]
    assert exact["totals"]["net_cents"] == -1820
    scoped = register(
        db, START, END, check_number="7", entity_id=owner, account_id=bank
    )
    [incoming] = scoped["rows"]
    assert incoming["amount_cents"] == 325 and incoming["payee"]["direction"] == "from"
    assert register(db, START, END, check_number="A-7")["totals"]["observations"] == 1
    missing = register(db, START, END, missing_reference=True)
    assert (
        missing["totals"]["observations"]
        == missing["totals"]["missing_reference_count"]
        == 2
    )
    assert all(
        r["same_account_count"] is None and not r["repeated_number"]
        for r in missing["rows"]
    )
    assert register(db, END, END)["totals"]["observations"] == 1
    with pytest.raises(Problem, match="holder"):
        register(db, START, END, entity_id=other, account_id=bank)


def test_legacy_rail_spelling_status_and_no_inference(portfolio):
    db, _, bank, *_ = portfolio
    ids = bank_rows(db, bank, [_check(str(i)) for i in range(8)])
    # Synthetic legacy values preceding the current payment-rail taxonomy.
    rows = [db.get(m.BankObservation, oid) for oid in ids]
    rows[0].payment_rail = " \tChEqUe\n"
    rows[1].payment_rail = "cHECk  "
    rows[2].payment_rail = "Cashier's Check"
    rows[3].status = "possible_duplicate"
    rows[4].status = "duplicate"
    rows[5].source = {"status": " pending "}
    rows[6].source = {"activity_status": "DECLINED"}
    rows[7].amount_cents = 0
    db.flush()
    result = register(db, START, END)
    assert [r["observation_id"] for r in result["rows"]] == ids[:2]


def test_assignment_revision_correction_links_and_private_metadata(portfolio):
    db, holder, bank, expense, _ = portfolio
    oid, other = bank_rows(db, bank, [_check("0005"), _check("0005")])
    original = run(db, "post_bank", observation_id=oid, rationale="Bank evidence")[
        "event_id"
    ]
    suspense = (
        db.query(m.ReviewItem).filter_by(observation_id=oid, code="suspense").one()
    )
    correction = run(
        db,
        "correct_suspense",
        review_id=suspense.id,
        account_id=expense,
        date="2026-03-05",
        evidence="Invoice",
    )["event_id"]
    child = journal(
        db,
        holder,
        "2026-03-06",
        [ln(expense, 1), ln(control(db, holder, "equity"), -1)],
        corrects_id=correction,
    )["event_id"]
    documents = [
        _document(db, "ORIGINAL", original, "p. 2"),
        _document(db, "CORRECT", correction, "8-9"),
        _document(db, "CHILD", child, "/synthetic/private/check.png"),
    ]
    old = register(db, START, END, limit=1)
    assert old["rows"][0]["payee"]["status"] == "unresolved"
    pid = create(db)
    run(db, "assign_payee", **assign(db, oid, pid))
    with pytest.raises(Problem, match="Restart"):
        register(db, START, END, offset=1, expected_book_digest=old["book_digest"])
    current = register(db, START, END)
    row, unrelated = current["rows"]
    assert row["entity_id"] == holder and row["account_id"] == bank
    assert row["observation_id"] == oid and row["event_id"] == original
    assert (
        row["payee"]["payee_id"] == pid and row["payee"]["display_name"] == "West Tools"
    )
    assert (
        row["payee"]["status"] == "confirmed"
        and row["payee"]["assignment_revision"] == 1
    )
    assert row["open_review_count"] == 1 and suspense.id not in row["open_review_ids"]
    assert row["evidence_plan_ref"].endswith(f"observation_id={oid}")
    assert [r["document_id"] for r in row["linked_documents"]] == documents
    assert [r["event_id"] for r in row["linked_documents"]] == [
        original,
        correction,
        child,
    ]
    assert [r["page"] for r in row["linked_documents"]] == ["p. 2", "8-9", None]
    assert (
        unrelated["observation_id"] == other and unrelated["linked_document_count"] == 0
    )
    for private in (
        "Sensitive memo",
        "888877776666",
        "synthetic/private",
        "Confidential",
        "Main St",
    ):
        assert private not in json.dumps(current)


def test_statement_is_separate_from_check_link_and_uses_current_revision(portfolio):
    db, bank, alert, _, old, data = revision_case(portfolio)
    revised = run(db, "revise_reconciliation", **data)["reconciliation_id"]
    obs = db.query(m.BankObservation).filter_by(event_id=alert.event_id).one()
    run(
        db,
        "set_payment_rail",
        observation_id=obs.id,
        payment_rail="Check",
        expected_payment_rail=obs.payment_rail,
        evidence="Reviewed check register",
    )
    [row] = register(db, START, START, account_id=bank)["rows"]
    assert row["linked_documents"] == []
    assert row["covering_statement_count"] == 1
    [statement] = row["covering_statements"]
    assert statement["reconciliation_id"] == revised != old
    assert statement["document_id"] == data["source_documents"][0]["document_id"]
    assert statement["revision_document_ids"] == [statement["document_id"]]
    assert alert.id in row["open_review_ids"]
    assert statement["end"] == END.isoformat()


def test_bulk_page_and_nested_lists_stay_bounded(portfolio):
    db, owner, bank, *_ = portfolio
    ids = bank_rows(db, bank, [_check(str(i)) for i in range(250)])
    for i in range(20):
        db.add(
            m.ReviewItem(
                entity_id=owner, observation_id=ids[0], code="example", detail="private"
            )
        )
    batch = journal(
        db,
        owner,
        START,
        [ln(bank, -100), ln(control(db, owner, "equity"), 100)],
        source={"observation_ids": [ids[0], ids[-1], True]},
    )["event_id"]
    for i in range(10):
        _document(db, f"BATCH{i}", batch, str(i))
    statements = []

    def count(*args):
        statements.append(args[2])

    event.listen(db.get_bind(), "before_cursor_execute", count)
    try:
        page = register(db, START, END, limit=200)
    finally:
        event.remove(db.get_bind(), "before_cursor_execute", count)
    assert len(statements) <= 8
    assert len(page["rows"]) == page["next_offset"] == 200
    assert page["totals"]["observations"] == 250
    row = page["rows"][0]
    assert len(row["open_review_ids"]) == 12 < row["open_review_count"] == 20
    assert len(row["linked_documents"]) == 6 < row["linked_document_count"] == 10
    assert page["rows"][1]["linked_documents"] == []
    last = register(
        db, START, END, offset=200, expected_book_digest=page["book_digest"]
    )
    assert last["rows"][-1]["linked_document_count"] == 10


def test_private_references_do_not_become_missing_and_can_be_matched(portfolio):
    db, _, bank, *_ = portfolio
    private = "889977665544"
    oid, _ = bank_rows(
        db, bank, [_check(private), _check("file:///synthetic/hidden.pdf")]
    )
    original = run(db, "post_bank", observation_id=oid, rationale="Synthetic check")
    _document(db, "PRIVATE", original["event_id"], "8899-7766-5544")
    pid = create(db)
    run(db, "assign_payee", **assign(db, oid, pid))
    run(
        db,
        "update_payee",
        payee_id=pid,
        expected_revision=1,
        display_name=f"Vendor {private}",
        evidence="Synthetic label",
    )
    result = register(db, START, END, check_number=private)
    [row] = result["rows"]
    assert private not in json.dumps(result) and row["reference_withheld"]
    assert row["payee"]["display_name"] == "Vendor [redacted]"
    assert row["linked_documents"][0]["page"] is None
    assert "synthetic/hidden" not in json.dumps(register(db, START, END))
    assert row["check_number"] is None and not row["missing_reference"]
    assert register(db, START, END, missing_reference=True)["rows"] == []


def test_mcp_api_and_transfer_assignment_handoff(client, portfolio, monkeypatch):
    db, holder, bank, *_ = portfolio
    peer = entity(db, "PEER")
    other = account(db, peer, "other", "asset", "bank")
    out = bank_rows(db, bank, [_check("0007"), _check("7")])[0]
    incoming = bank_rows(db, other, [_check("0007", 700)], "peer.csv")[0]
    result = run(
        db,
        "match_transfer",
        withdrawal_id=out,
        deposit_id=incoming,
        purpose="advance",
        item="Transfer",
        evidence="Synthetic transfer record",
    )
    _document(db, "PEER", result["event_ids"][-1], "1")

    async def request(method, path, params=None):
        assert method == "GET" and path == "/check-register"
        res = client.get("/api/portfolio" + path, params=params)
        assert res.status_code == 200, res.text
        return res.json()

    monkeypatch.setattr(mcp_server, "request", request)
    page = asyncio.run(
        mcp_server.check_register(
            str(START),
            str(END),
            entity_id=holder,
            account_id=bank,
            check_number="0007",
        )
    )
    [row] = page["rows"]
    assert row["observation_id"] == out and row["same_account_count"] == 1
    assert row["payee"]["status"] == "linked_transfer"
    assert row["payee"]["paired_observation_id"] == incoming
    assert row["linked_document_count"] == 0
    assert client.get(row["evidence_plan_ref"]).json()["observation_id"] == out


def test_invalid_filters_do_not_expand_check_scope(portfolio):
    db, _, _, expense, _ = portfolio
    for options in [
        dict(check_number=7),
        dict(check_number=" "),
        dict(check_number="1", missing_reference=True),
        dict(offset=1),
        dict(expected_book_digest="stale"),
        dict(account_id=expense),
        dict(entity_id=0),
        dict(limit=201),
        dict(limit=0),
        dict(offset=-1),
    ]:
        with pytest.raises(Problem):
            register(db, START, END, **options)
    with pytest.raises(Problem):
        register(db, END, START)
