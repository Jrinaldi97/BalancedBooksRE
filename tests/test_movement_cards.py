"""Synthetic pre-workflow repayment corrections. No issuer identity by amount."""

from datetime import date
import json

import pytest
from sqlalchemy import event

from app.portfolio import models as m, service
from app.portfolio.movement_cards import verified_card_pairs
from tests.test_balancedbooks_portfolio import account, bank_rows, journal, ln, run
from tests.test_portfolio_card_workflows import cards as _cards, issuer_rows

cards = _cards
BANK = date(2026, 2, 3)
ISSUER = date(2026, 1, 31)
LINK = "card_legacy_bank_link"
FLOW = "card_payment_cashflow_scope_preservation"


def _pair(c, number=1, variant=None):
    db, owner, bank, card = c["db"], c["holder"], c["bank"], c["card_account"]
    clearing = account(db, owner, f"clearing-{number}", "asset", "asset")
    bid = bank_rows(
        db,
        bank,
        [dict(date=BANK, amount_cents=-500, description=f"Bank {number}")],
        f"bank-{number}.csv",
    )[0]
    iid = issuer_rows(
        c,
        [
            dict(
                date=ISSUER,
                amount_cents=501 if variant == "issuer_amount" else 500,
                external_id=f"settlement-{number}",
            )
        ],
        name=f"issuer-{number}.csv",
    )["observation_ids"][0]
    issuer_event = run(
        db,
        "post_bank",
        observation_id=iid,
        offset_account_id=clearing,
        rationale="Synthetic issuer credit",
        duplicate_resolution="distinct",
    )["event_id"]
    parent = run(
        db,
        "post_bank",
        observation_id=bid,
        rationale="Synthetic bank payment",
        duplicate_resolution="distinct",
    )["event_id"]
    review = db.query(m.ReviewItem).filter_by(observation_id=bid, code="suspense").one()
    correction = run(
        db,
        "correct_suspense",
        review_id=review.id,
        account_id=card,
        date=BANK,
        evidence="Classify original bank payment",
    )["event_id"]
    source = {
        "observation_id": bid,
        "paired_observation_id": iid,
        "card_id": c["card"],
        "item": f"PAY-{number}",
        "legacy_liability_reclassification": True,
        "source_workbook": "synthetic-private.xlsx",
    }
    if variant == "wrong_card":
        source["card_id"] += 1
    if variant == "wrong_bank":
        source["observation_id"] = iid
    if variant == "wrong_issuer":
        source["paired_observation_id"] = bid
    if variant == "conflict":
        source["observation_ids"] = [bid, iid]
    if variant == "unverified":
        source["legacy_liability_reclassification"] = 1
    if variant == "clearing":
        clearing = account(db, owner, "other", "asset", "asset")
    lines = [ln(card, -500), ln(clearing, 500)]
    if variant == "split":
        lines = [ln(card, -250), ln(card, -250), ln(clearing, 500)]
    if variant == "dimension":
        lines[1]["item"] = "other"
    details = dict(kind=LINK, corrects_id=parent, source=source)
    offset = journal(db, owner, BANK, lines, **details)["event_id"]
    if variant in ("flow", "wrong_flow"):
        value = 10 if variant == "wrong_flow" else 500
        journal(
            db,
            owner,
            BANK,
            [ln(bank, value), ln(bank, -value, cash_flow="operating")],
            kind=FLOW,
            corrects_id=parent,
            source={"observation_id": bid, "real_credit_card_account": card},
        )
    if variant == "reused":
        journal(
            db,
            owner,
            date(2026, 3, 1),
            lines,
            kind=LINK,
            source={
                **source,
                "observation_id": 99999,
                "item": "different",
            },
        )
    if variant in ("descendant", "sibling"):
        journal(
            db,
            owner,
            BANK,
            lines,
            corrects_id=parent if variant == "sibling" else offset,
        )
    if variant in ("independent", "batch", "paired_only"):
        # No corrects_id and outside the selected bank period.
        conflict = {
            "independent": {"observation_id": bid},
            "batch": {"observation_ids": [iid]},
            "paired_only": {"paired_observation_id": iid},
        }
        journal(
            db,
            owner,
            date(2026, 3, 1),
            lines,
            kind="correction",
            source=conflict[variant],
        )
    if variant == "adjusted":
        db.add(
            m.BasisAdjustment(
                event_id=issuer_event,
                entity_id=owner,
                date=ISSUER,
                lines=lines,
                reason="Separate basis adjustment",
            )
        )
    if variant == "typed":
        db.add(
            m.CardActivity(
                code="KNOWN",
                card_id=c["card"],
                kind="repayment",
                observation_id=iid,
                bank_observation_id=bid,
                event_id=issuer_event,
                bank_event_id=parent,
                item="KNOWN",
                amount_cents=500,
                components=[],
                evidence="Known payment",
                actor="test",
            )
        )
    if variant == "pending":
        obs = db.get(m.BankObservation, iid)
        obs.source = {**obs.source, "transaction_status": "Pending"}
    if variant == "wrong_alias":
        obs = db.get(m.BankObservation, iid)
        obs.source = {**obs.source, "card_alias_id": 999999}
    if variant == "duplicate":
        db.get(m.BankObservation, bid).status = "duplicate"
    db.flush()
    return [
        (
            correction,
            BANK,
            500,
            "correction",
            db.get(m.Event, correction).source,
            parent,
        ),
        (offset, BANK, -500, LINK, source, parent),
    ]


def test_verified_card_pairs_are_complete_batched_and_read_only(cards):
    db = cards["db"]
    pairs = [_pair(cards, i, "flow" if i % 2 else None) for i in range(1, 6)]
    candidates = [row for pair in pairs for row in pair]
    queries = []

    def record(*args):
        queries.append(args[2])

    event.listen(db.get_bind(), "before_cursor_execute", record)
    try:
        result = verified_card_pairs(
            db, cards["card_account"], list(reversed(candidates))
        )
    finally:
        event.remove(db.get_bind(), "before_cursor_execute", record)
    assert len(queries) <= 9
    assert all(
        sql.strip().upper().startswith(("SELECT", "WITH RECURSIVE")) for sql in queries
    )
    assert len(result) == 2 * len(pairs)
    for first, second in pairs:
        issuer = db.get(m.BankObservation, second[4]["paired_observation_id"])
        for current, opposite in ((first, second), (second, first)):
            assert result[current[0]] == dict(
                counterpart_event_id=opposite[0],
                original_bank_event_id=first[5],
                issuer_event_id=issuer.event_id,
                bank_observation_id=second[4]["observation_id"],
                issuer_observation_id=second[4]["paired_observation_id"],
                bank_date=BANK.isoformat(),
                issuer_date=ISSUER.isoformat(),
            )
    assert "private" not in json.dumps(result)


def test_portable_graph_does_not_cast_untrusted_source_keys(cards, monkeypatch):
    db = cards["db"]
    candidates = _pair(cards)
    journal(
        db,
        cards["holder"],
        BANK,
        [ln(cards["expense"], 1), ln(cards["bank"], -1)],
        kind="correction",
        source={
            "observation_id": "unknown",
            "paired_observation_id": {"old": "record"},
            "observation_ids": [None, True, "not a number", {}],
        },
    )
    expected = verified_card_pairs(db, cards["card_account"], candidates)
    assert len(expected) == 2
    # Exercise the portable graph on the same fixture, without SQLite JSON.
    monkeypatch.setattr(db.get_bind().dialect, "name", "postgresql")
    assert verified_card_pairs(db, cards["card_account"], candidates) == expected


@pytest.mark.parametrize(
    "kind,day", [("bank", BANK), ("bank", ISSUER), ("correction", BANK)]
)
def test_conflicting_counterpart_on_a_source_rejects_both_entries(
    cards, monkeypatch, kind, day
):
    post = service.post

    def conflicting_post(db, data, *args, **kwargs):
        if data.kind == kind and data.date == day:
            data = data.model_copy(
                update={
                    "source": {**data.source, "paired_observation_id": 999999},
                }
            )
        return post(db, data, *args, **kwargs)

    monkeypatch.setattr(service, "post", conflicting_post)
    candidates = _pair(cards)
    assert not verified_card_pairs(cards["db"], cards["card_account"], candidates)


def test_candidate_hints_alone_cannot_explain_entries(cards):
    db, account_id = cards["db"], cards["card_account"]
    first, second = _pair(cards)
    assert not verified_card_pairs(db, cards["bank"], [first, second])
    for rows in ([], [first], [second], [first, second, second]):
        assert not verified_card_pairs(db, account_id, rows)
    for i, bad in (
        (0, 9999),
        (1, ISSUER),
        (2, 499),
        (3, "journal"),
        (4, {}),
        (5, True),
    ):
        changed = list(first)
        changed[i] = bad
        assert not verified_card_pairs(db, account_id, [changed, second])


@pytest.mark.parametrize(
    "variant",
    [
        "wrong_card",
        "wrong_bank",
        "wrong_issuer",
        "conflict",
        "unverified",
        "issuer_amount",
        "clearing",
        "split",
        "dimension",
        "wrong_flow",
        "reused",
        "independent",
        "batch",
        "paired_only",
        "sibling",
        "descendant",
        "adjusted",
        "typed",
        "pending",
        "wrong_alias",
        "duplicate",
    ],
)
def test_unproved_offsets_remain_unassigned(cards, variant):
    candidates = _pair(cards, variant=variant)
    assert not verified_card_pairs(cards["db"], cards["card_account"], candidates)
