"""Synthetic observed transactions, unrelated journal activity and masked profiles."""

from datetime import date
import asyncio
import json
import uuid

import pytest
from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app.portfolio import models as m, mcp_server
from app.portfolio.payees import directory, register, slots
from app.portfolio.bank_accounts import bank_accounts
from app.portfolio.payee_tax import _seal, _open
from app.portfolio.service import execute, Problem
from app.portfolio.reports import ledger
from tests.test_balancedbooks_portfolio import (
    account,
    entity,
    bank_rows,
    run,
    portfolio as _portfolio,
)
from tests.test_portfolio_card_workflows import cards as _cards, issuer_rows
from tests.test_portfolio_review_workspace import movement

portfolio = _portfolio
cards = _cards


def create(db):
    return run(
        db,
        "create_payee",
        code="Vendor_1",
        display_name="West Tools",
        kind="entity",
        legal_name="West Tools LLC",
        contact=dict(
            address_line_1="1 Main St",
            city="Boston",
            region="MA",
            postal_code="02127",
            registration_id="00123",
            jurisdiction="MA",
            contacts=[
                dict(name="Accounts", role="A/P", primary=True),
                dict(name="Former contact", active=False),
            ],
        ),
        evidence="Signed supplier form",
    )["payee_id"]


def assign(db, oid, pid, revision=1):
    return dict(
        observation_id=oid,
        expected_payee_digest=slots(db, [oid])[oid]["payee_digest"],
        payee_id=pid,
        expected_profile_revision=revision if pid else None,
        evidence="Source matched to invoice",
    )


def test_round_trip_and_stale_guards(portfolio):
    db, owner, bank, *_ = portfolio
    assert register(db)["transactions"] == []  # opening journal
    oid, review = movement(db, bank, -137)
    before = ledger(db, date.max)
    pid = create(db)
    page = register(db, limit=1)
    assert page["transactions"][0]["payee"]["status"] == "unresolved"
    data = assign(db, oid, pid)
    request = dict(operation="assign_payee", data=data, key=uuid.uuid4().hex)
    result = execute(db, request)
    assert (
        result["payee"]["direction"] == "to"
        and result["payee"]["legal_name"] == "West Tools LLC"
    )
    assert execute(db, request)["replayed"]
    with pytest.raises(Problem, match="Refresh"):
        run(db, "assign_payee", **data)
    with pytest.raises(Problem, match="Restart"):
        register(db, after_id=oid, expected_book_digest=page["book_digest"])
    summary = register(db, payee_id=pid, entity_id=owner, counts_only=True)
    assert (
        summary["observations"] == 1 and summary["groups"][0]["outgoing_cents"] == 137
    )
    run(
        db,
        "update_payee",
        payee_id=pid,
        expected_revision=1,
        contact=dict(phone="555-0100", city=None),
        evidence="Corrected contact details",
    )
    profile = directory(db, payee_id=pid)["payees"][0]
    assert profile["revision"] == 2 and profile["legal_name"] == "West Tools LLC"
    assert (
        profile["contact"]["postal_code"] == "02127"
        and "city" not in profile["contact"]
    )
    assert profile["contact"]["contacts"][0]["primary"]
    assert len(directory(db, search="tools")["payees"]) == 1
    assert not directory(db, search="%")["payees"]
    with pytest.raises(Problem, match="current payee"):
        run(
            db,
            "update_payee",
            payee_id=pid,
            expected_revision=1,
            kind="person",
            evidence="stale",
        )
    run(db, "assign_payee", **assign(db, oid, None))
    row = register(db, observation_id=oid)["transactions"][0]
    assert [a["payee_id"] for a in row["history"]] == [None, pid]
    assert row["payee"]["status"] == "unresolved"
    assert ledger(db, date.max) == before and review.status == "open"
    with pytest.raises(Problem, match="current payee"):
        run(db, "assign_payee", **assign(db, oid, pid))


def test_concurrent_books_keep_query_bindings_and_results_private(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session

    from app.database import Base
    from app.portfolio.payees import _observation_template
    from tests.test_portfolio_runtime import synthetic_observations

    barrier = Barrier(2, timeout=15)

    def check(index):
        company = tmp_path / f"company-{index}.db"
        engine = create_engine(f"sqlite:///{company}")
        try:
            Base.metadata.create_all(engine)
            label = f"Supplier {index}"
            with Session(engine) as db:
                _, _, ids = synthetic_observations(db, 3)
                pid = create(db)
                run(
                    db,
                    "update_payee",
                    payee_id=pid,
                    expected_revision=1,
                    display_name=label,
                    evidence="Current supplier name",
                )
                run(db, "assign_payee", **assign(db, ids[index], pid, revision=2))
                db.commit()
            with Session(engine) as db:
                barrier.wait()
                for width in (1, 3, 2, 3):
                    requested = [ids[index]] if width == 1 else ids[:width]
                    found = slots(db, requested)
                    assert set(found) == set(requested)
                    assert found[ids[index]]["display_name"] == label
                    found[ids[index]]["display_name"] = "Caller mutation"
                    eligible = register(db, status="confirmed", payee_id=pid)
                    (row,) = eligible["transactions"]
                    assert row["observation_id"] == ids[index]
                    assert row["payee"]["display_name"] == label
                    assert register(db, counts_only=True)["observations"] == 3
        finally:
            engine.dispose()

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(check, (0, 1)))
    for profiles in (False, True):
        template, _ = _observation_template(profiles)
        assert template.session is None


def test_missing_status_never_masks_an_excluded_provider_status(portfolio):
    db, _, bank, *_ = portfolio
    sources = [
        {},
        {"activity_status": None, "status": None},
        {"transaction_status": "posted"},
        {"status": None, "activity_status": " PENDING "},
        {"activity_status": "posted", "status": "\tDeclined\n"},
        {"status": "posted", "transaction_status": "pending\u00a0"},
    ]
    ids = bank_rows(
        db,
        bank,
        [{"date": "2026-03-01", "amount_cents": 100 + i} for i in range(len(sources))],
    )
    for oid, source in zip(ids, sources, strict=True):
        db.get(m.BankObservation, oid).source = source
    db.flush()
    assert set(slots(db, ids)) == set(ids[:3])
    assert [r["observation_id"] for r in register(db)["transactions"]] == ids[:3]
    assert register(db, counts_only=True)["observations"] == 3


def test_issuer_bank_and_labels(cards):
    db = cards["db"]
    ids = issuer_rows(
        cards,
        [
            dict(
                date="2026-03-01",
                external_id="one",
                amount_cents=-1400,
                description="Charge | West Tools | Store 1",
            ),
            dict(
                date="2026-03-02",
                external_id="two",
                amount_cents=400,
                description="Merchant refund | West Tools | Store 1",
            ),
        ],
    )["observation_ids"]
    incoming = bank_rows(
        db,
        cards["bank"],
        [
            dict(
                date="2026-03-02",
                amount_cents=100,
                description='Zelle payment from Alex West for "repair"',
            )
        ],
    )[0]
    rows = register(db)["transactions"]
    assert [r["payee"]["statement_name"] for r in rows] == [
        "West Tools",
        "West Tools",
        "Alex West",
    ]
    assert [r["payee"]["direction"] for r in rows] == ["to", "from", "from"]
    assert all(r["payee"]["payee_id"] is None for r in rows)
    assert (
        register(db, account_id=cards["bank"], direction="from", search="Alex")[
            "transactions"
        ][0]["observation_id"]
        == incoming
    )
    pid = create(db)
    run(
        db,
        "batch",
        operations=[
            dict(operation="assign_payee", data=assign(db, i, pid)) for i in ids
        ],
    )
    assert register(db, status="confirmed", counts_only=True)["observations"] == 2
    assert register(db, status="unresolved", counts_only=True)["observations"] == 1
    db.get(m.BankObservation, incoming).status = "possible_duplicate"
    db.flush()
    assert not slots(db, [incoming])
    assert not register(db, observation_id=incoming)["transactions"]


def test_reciprocal_transfers_and_override(portfolio):
    db, owner, bank, *_ = portfolio
    other = entity(db, "OTHER")
    dest = account(db, other, "bank", "asset", "bank", coverage_start="2026-01-01")
    out = bank_rows(
        db, bank, [dict(date="2026-01-31", amount_cents=-10000)], "out.csv"
    )[0]
    inc = bank_rows(db, dest, [dict(date="2026-02-02", amount_cents=10000)], "in.csv")[
        0
    ]
    assert all(not r["payee_id"] for r in slots(db, [out, inc]).values())
    run(
        db,
        "match_transfer",
        withdrawal_id=out,
        deposit_id=inc,
        purpose="advance",
        item="advance-1",
        evidence="Matched paired transfer",
    )
    pair = slots(db, [out, inc])
    assert [pair[i]["status"] for i in (out, inc)] == ["linked_transfer"] * 2
    assert pair[out]["display_name"] == "OTHER" and pair[inc]["display_name"] == "A"
    run(db, "assign_payee", **assign(db, inc, None))
    assert slots(db, [inc])[inc]["status"] == "unresolved"
    assert slots(db, [out])[out]["paired_observation_id"] == inc
    report = bank_accounts(db, owner, 0, 100, None)
    assert (
        len(report["accounts"]) == 1 and report["accounts"][0]["balance_cents"] == 90000
    )


def test_tax_id_is_local_and_masked(portfolio):
    db, owner, *_ = portfolio
    pid = create(db)
    payee = db.get(m.Payee, pid)
    number = "000001234"
    pw = uuid.uuid4().hex
    secret = _seal(payee, 1, "EIN", number, pw)
    db.add(secret)
    db.flush()
    assert number not in secret.sealed and _open(payee, secret, pw) == number
    with pytest.raises(ValueError):
        _open(payee, secret, pw + "x")
    with pytest.raises(ValueError):
        _open(db.query(m.Payee).filter_by(entity_id=owner).one(), secret, pw)
    detail = directory(db, payee_id=pid)
    assert detail["payees"][0]["tax_id_masked"] == "*****1234"
    assert number not in json.dumps(detail) and secret.sealed not in json.dumps(detail)
    assert "1234" not in json.dumps(directory(db))
    for field, value in [
        ("tax_id", number),
        ("contact", {"contacts": [dict(name="Invalid", primary=True, active=False)]}),
    ]:
        with pytest.raises(ValidationError):
            run(
                db,
                "update_payee",
                payee_id=pid,
                expected_revision=1,
                evidence="Invalid",
                **{field: value},
            )


def test_immutable_profile(portfolio):
    db, *_ = portfolio
    pid = create(db)
    from app.portfolio.guards import install_payee_guards

    install_payee_guards(db.connection())
    for sql in (
        "delete from re_payees where id=:id",
        "update re_payee_profiles set revision=8 where payee_id=:id",
        "insert or replace into re_payees (id,code) values (:id,'duplicate')",
    ):
        with pytest.raises(IntegrityError):
            db.execute(text(sql), dict(id=pid))


def test_account_summary_counts_coverage_and_filters(portfolio):
    db, eid, bank, *_ = portfolio
    movement(db, bank, -150)
    summary = bank_accounts(db, eid, 0, 1, None)["accounts"][0]
    assert summary["open_linked_flags"] == 2 and summary["flagged_observations"] == 1
    assert (
        summary["last_reconciliation_end"] is None and summary["balance_cents"] == 99850
    )
    with pytest.raises(Problem):
        bank_accounts(db, None, 1, 1, "stale")


def test_payee_routes_and_tool_types(client):
    for path in ("payee-directory", "payee-register", "bank-accounts"):
        assert client.get("/api/portfolio/" + path).status_code == 200
        assert client.get("/api/portfolio/" + path + "?limit=201").status_code == 422
    assert client.get("/api/portfolio/payee-register?direction=both").status_code == 422
    tools = {t.name: t for t in asyncio.run(mcp_server.mcp.list_tools())}
    assert {"payee_register", "payee_directory", "bank_accounts"} <= set(tools)
    for tool in tools.values():
        for param in tool.inputSchema["properties"].values():
            assert "type" in param or (
                "anyOf" in param and all("type" in part for part in param["anyOf"])
            )


def test_restore_invalidates_unbound_preview_even_without_entities(client, db_session):
    from app.models.settings import Settings

    key = "company_session_id"
    setting = db_session.query(Settings).filter_by(key=key).first()
    if setting is None:
        setting = Settings(key=key, value="original-book")
        db_session.add(setting)
    db_session.commit()
    proposal = client.post(
        "/api/portfolio/proposals",
        json=dict(
            operation="create_payee",
            key="p",
            data=dict(
                code="person1", kind="person", display_name="Alex", evidence="Source"
            ),
        ),
    ).json()
    setting.value = "replacement-book"
    db_session.commit()
    response = client.post(
        f"/api/portfolio/proposals/{proposal['proposal_id']}/commit",
        json={"digest": proposal["digest"]},
    )
    assert (
        response.status_code == 409
        and response.json()["detail"]["code"] == "connection_precondition_failed"
    )
    assert not db_session.query(m.Payee).first()


def test_duplicate_cannot_be_posted_or_assigned(portfolio):
    db, _, bank, *_ = portfolio
    row = dict(date="2026-03-01", description="Deposit", amount_cents=500)
    original = bank_rows(db, bank, [row], "one.csv")[0]
    second = bank_rows(db, bank, [row], "two.csv")[0]
    run(
        db,
        "resolve_duplicate",
        observation_id=second,
        original_id=original,
        evidence="Same statement record",
    )
    assert register(db, counts_only=True)["observations"] == 1
    with pytest.raises(Problem, match="duplicate"):
        run(db, "post_bank", observation_id=second, rationale="Repeated import")


def test_grouped_and_atomic_counterparties(cards):
    from app.portfolio.payees import summary

    db = cards["db"]
    ids = issuer_rows(
        cards,
        [
            dict(
                date="2026-03-01",
                external_id="one",
                amount_cents=-250,
                description="Charge | West Tools | Store 1",
            ),
            dict(
                date="2026-03-02",
                external_id="two",
                amount_cents=60,
                description="Merchant refund | West Tools | Store 2",
            ),
        ],
    )["observation_ids"]

    def groups(status):
        return summary(db, None, None, None, None, status, 0, 50, None)["groups"]

    first = groups("unresolved")
    assert first[0]["statement_name"] == "West Tools" and first[0]["observations"] == 2
    assert first[0]["outgoing_cents"] == 250 and first[0]["incoming_cents"] == 60
    pid = create(db)
    data = [assign(db, oid, pid) for oid in ids]
    with pytest.raises(ValidationError):
        run(db, "assign_payees", assignments=[data[0]] * 2)
    with pytest.raises(Problem):
        run(
            db,
            "assign_payees",
            assignments=[data[0], {**data[1], "expected_payee_digest": "0" * 64}],
        )
    assert groups("unresolved") == first
    assert run(db, "assign_payees", assignments=data)["atomic"]
    assert not groups("unresolved") and groups("confirmed")[0]["payee_id"] == pid
