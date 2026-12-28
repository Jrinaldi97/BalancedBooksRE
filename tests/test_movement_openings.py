"""Synthetic bank openings, document identity and current statement support."""

from datetime import date, timedelta
import json

import pytest
from sqlalchemy import event

from app.models.transactions import TransactionLine
from app.portfolio import models as m
from app.portfolio.movement_openings import verified_openings
from app.portfolio.reconciliation_evidence import reconciliation_state
from app.portfolio.service import control
from app.portfolio.transaction_register import movement_check
from tests.test_balancedbooks_portfolio import (
    account,
    bank_rows,
    entity,
    journal,
    ln,
    run,
)

START = date(2026, 3, 1)
END = date(2026, 3, 31)
SHA = "a" * 64


def _opening(
    db,
    *,
    kind="opening_balance",
    amount=511,
    changes=None,
    role="suspense_credit",
    linked=True,
    plain=False,
    day=None,
    split=False,
):
    owner = entity(db, "SYNTHETIC")
    bank = account(db, owner, "bank", "asset", "bank", coverage_start=START)
    if role in {"credit_card", "bank"}:
        other = account(
            db, owner, "other", "liability" if role == "credit_card" else "asset", role
        )
    else:
        other = control(db, owner, role)
    day = day or (START if kind == "opening" else START - timedelta(days=1))
    source = {"opening_cents": amount, "sha256": SHA}
    if kind == "opening_balance":
        source = {
            "opening_balance_cents": amount,
            "statement_start": START.isoformat(),
            "sha256": SHA,
            "page": "2",
        }
    if plain:
        source = {}
    source.update(changes or {})
    lines = [ln(bank, amount)]
    if split:
        lines = [ln(bank, 100), ln(bank, amount - 100)]
    eid = journal(
        db,
        owner,
        day,
        [*lines, ln(other, -amount)],
        kind=kind,
        observed=True,
        source=source,
    )["event_id"]
    document = run(
        db,
        "attach_document",
        code="STATEMENT",
        title="Synthetic statement",
        locator="file:///synthetic/bank.pdf",
        event_id=eid if linked else None,
        sha256=SHA,
        page="2",
    )["document_id"]
    return bank, (eid, day, amount, kind, source, None), document


def _statement(db, bank, candidate, document, movement=0):
    return run(
        db,
        "reconcile",
        account_id=bank,
        start=START,
        end=END,
        opening_cents=candidate[2],
        ending_cents=candidate[2] + movement,
        document_id=document,
    )["reconciliation_id"]


@pytest.mark.parametrize(
    "kind,amount,role,suspense",
    [
        ("opening_balance", 511, "suspense_credit", True),
        ("opening_balance", -311, "suspense_debit", True),
        ("opening", 511, "equity", False),
    ],
)
def test_supported_amount_excludes_first_day_deposit_and_reads_only(
    db_session, kind, amount, role, suspense
):
    db = db_session
    bank, candidate, doc = _opening(db, kind=kind, amount=amount, role=role)
    (oid,) = bank_rows(db, bank, [{"date": START, "amount_cents": 117}])
    run(db, "post_bank", observation_id=oid, rationale="First-day source")
    first = _statement(db, bank, candidate, doc, 117)
    _statement(db, bank, candidate, doc, 117)
    db.expire_all()
    calls = []

    def record(connection, cursor, statement, *args):
        calls.append(statement.split()[0])

    event.listen(db.get_bind(), "before_cursor_execute", record)
    try:
        result = verified_openings(db, bank, [candidate])
    finally:
        event.remove(db.get_bind(), "before_cursor_execute", record)
    assert set(calls) == {"SELECT"} and len(calls) <= 10
    assert result == {
        candidate[0]: {
            "event_id": candidate[0],
            "date": candidate[1].isoformat(),
            "kind": kind,
            "amount_cents": amount,
            "statement_start": START.isoformat(),
            "statement_end": END.isoformat(),
            "reconciliation_id": first,
            "document_id": doc,
            "offset_in_suspense": suspense,
        }
    }
    assert "/synthetic/" not in json.dumps(result)


@pytest.mark.parametrize(
    "options",
    [
        {"plain": True},
        {"linked": False},
        {"role": "bank"},
        {"role": "credit_card"},
        {"split": True},
        {"changes": {"sha256": "b" * 64}},
        {"changes": {"page": "9"}},
        {"changes": {"document_id": True}},
        {"changes": {"account_id": 99999}},
        {"changes": {"statement_start": END.isoformat()}},
        {"changes": {"opening_balance_cents": -511}},
        {"changes": {"opening_cents": 700}},
        {"changes": {"observation_id": 7}},
        {"changes": {"observation_ids": [7]}},
        {"amount": 1, "changes": {"opening_balance_cents": True}},
        {"day": START - timedelta(days=2)},
    ],
)
def test_label_or_amount_alone_is_not_evidence(db_session, options):
    db = db_session
    bank, candidate, doc = _opening(db, **options)
    _statement(db, bank, candidate, doc)
    assert verified_openings(db, bank, [candidate]) == {}


def test_only_plain_equity_is_a_declaration_without_statement_support(db_session):
    db = db_session
    bank, candidate, doc = _opening(db, kind="opening", role="equity", plain=True)
    assert verified_openings(db, bank, [candidate]) == {
        candidate[0]: {"declared_only": True}
    }
    _statement(db, bank, candidate, doc)
    assert verified_openings(db, bank, [candidate])[candidate[0]] == {
        "declared_only": True
    }
    db.add(
        m.Reconciliation(
            account_id=bank,
            start=START,
            end=END,
            opening_cents=0,
            ending_cents=0,
            actor="synthetic",
            result={"observation_ids": [], "book_cents": 0, "difference_cents": 0},
        )
    )
    db.flush()
    assert verified_openings(db, bank, [candidate]) == {}


@pytest.mark.parametrize(
    "kind,role", [("opening", "suspense_credit"), ("opening_balance", "equity")]
)
def test_no_unsupported_suspense_or_preceding_day_declaration(db_session, kind, role):
    db = db_session
    bank, candidate, _ = _opening(db, kind=kind, role=role, plain=True)
    assert verified_openings(db, bank, [candidate]) == {}


@pytest.mark.parametrize(
    "problem",
    [
        "earlier_activity",
        "duplicate_opening",
        "unbalanced",
        "corrected",
        "prior_observation",
        "linked_observation",
    ],
)
def test_whole_history_guards_even_for_a_one_day_movement_page(db_session, problem):
    db = db_session
    bank, candidate, doc = _opening(db)
    assert verified_openings(db, bank, [candidate]) == {}
    _statement(db, bank, candidate, doc)
    assert verified_openings(db, bank, [candidate, candidate]) == {}
    assert verified_openings(db, bank, [candidate])
    owner = db.get(m.AccountScope, bank).entity_id
    if problem == "unbalanced":
        offset = (
            db.query(TransactionLine).filter(TransactionLine.account_id != bank).one()
        )
        offset.credit += 1
    elif problem in {"linked_observation", "prior_observation"}:
        linked = problem == "linked_observation"
        db.add(
            m.BankObservation(
                account_id=bank,
                date=END if linked else START - timedelta(days=3),
                amount_cents=22,
                description="Synthetic",
                source={},
                source_key="example",
                fingerprint="example",
                event_id=candidate[0] if linked else None,
                status="duplicate" if linked else "imported",
            )
        )
    else:
        journal(
            db,
            owner,
            START - timedelta(days=2) if problem == "earlier_activity" else START,
            [ln(bank, 101), ln(bank, -101)],
            kind="opening" if problem == "duplicate_opening" else "journal",
            corrects_id=candidate[0] if problem == "corrected" else None,
        )
    db.flush()
    assert verified_openings(db, bank, [candidate]) == {}


@pytest.mark.parametrize("same_file", [True, False])
def test_only_a_current_reviewed_replacement_supports_the_opening(
    db_session, same_file
):
    db = db_session
    bank, candidate, doc = _opening(db)
    original = _statement(db, bank, candidate, doc)
    (oid,) = bank_rows(db, bank, [{"date": END, "amount_cents": 90}])
    assert verified_openings(db, bank, [candidate]) == {}
    run(db, "post_bank", observation_id=oid, rationale="Statement activity")
    assert verified_openings(db, bank, [candidate]) == {}
    sha = SHA if same_file else "c" * 64
    if not same_file:
        changed = run(
            db,
            "attach_document",
            code="STATEMENT",
            title="Revised statement",
            locator="file:///synthetic/revised.pdf",
            sha256=sha,
        )
        assert changed["document_id"] == doc
    state = reconciliation_state(db, original)
    replacement = run(
        db,
        "revise_reconciliation",
        supersedes_id=original,
        expected_reconciliation_digest=state["reconciliation_digest"],
        opening_cents=candidate[2],
        ending_cents=candidate[2] + 90,
        observation_ids=[oid],
        source_documents=[{"document_id": doc, "sha256": sha}],
        reason="Reconcile the complete synthetic export",
    )
    current = verified_openings(db, bank, [candidate])
    if not same_file:
        assert current == {}
        return
    proof = current[candidate[0]]
    assert proof["reconciliation_id"] == replacement["reconciliation_id"] != original


def test_movement_report_separates_statement_support_from_offset_review(db_session):
    db = db_session
    bank, candidate, doc = _opening(db)
    day = candidate[1]
    unsupported = movement_check(db, bank, day, day, 0, 1, None)
    assert unsupported["rows"][0]["type"] == "unverified_opening"
    assert unsupported["opening_journal_cents"] == 0
    assert unsupported["ledger_movement_cents"] == candidate[2]
    statement = _statement(db, bank, candidate, doc)
    reviewed = movement_check(db, bank, day, day, 0, 1, None, "explained")
    assert reviewed["discrepancies"] == reviewed["ledger_movement_cents"] == 0
    assert reviewed["opening_journal_cents"] == candidate[2]
    assert reviewed["follow_up_counts"]["openings_with_suspense_offset"] == 1
    (proof,) = reviewed["rows"]
    assert proof["type"] == "verified_opening"
    assert proof["reconciliation_id"] == statement
    assert proof["offset_in_suspense"] is True


def test_issuer_requires_its_own_coverage(db_session):
    db = db_session
    owner = entity(db, "CARD")
    card = account(
        db, owner, "issuer", "liability", "credit_card", coverage_start=START
    )
    event_id = journal(
        db,
        owner,
        START,
        [ln(card, -511), ln(control(db, owner, "equity"), 511)],
        kind="opening",
    )["event_id"]
    assert (
        verified_openings(db, card, [(event_id, START, -511, "opening", {}, None)])
        == {}
    )
