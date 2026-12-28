"""Bank-supplied IDs, check references and cross-file overlaps stay distinct."""

import hashlib
from datetime import date, timedelta

import pytest

from app.portfolio import models as m
from app.portfolio.imports import parse_bank
from app.portfolio.service import Problem, execute
from tests.test_balancedbooks_portfolio import bank_rows, portfolio as _portfolio, run
from tests.test_portfolio_bank_files import BANK, statement
from tests.test_portfolio_card_workflows import cards as _cards, issuer_rows

portfolio = _portfolio
cards = _cards

ROW = dict(date="2026-03-02", amount_cents=-45000, description="CHECK")


def _import(db, bank, rows, filename):
    return run(
        db,
        "import_bank",
        account_id=bank,
        source_name=filename,
        source_sha256=hashlib.sha256(filename.encode()).hexdigest(),
        rows=rows,
    )


def _resolve(db, repeated, original, evidence="Same item on two exports"):
    return run(
        db,
        "resolve_duplicate",
        observation_id=repeated,
        original_id=original,
        evidence=evidence,
    )


def test_new_ofx_fitid_is_distinct_but_an_exact_replay_is_skipped(portfolio):
    db, _, bank, *_ = portfolio

    def upload(raw, filename):
        parsed = parse_bank(raw, filename, {})
        parsed.pop("statement_account")
        return run(db, "import_bank", account_id=bank, **parsed)

    old = upload(statement(), "first.ofx")
    raw = statement(BANK.replace(b"bank-a", b"bank-c"))
    fresh = upload(raw, "next.QBO")
    first, second = old["observation_ids"]
    [third] = fresh["observation_ids"]
    assert fresh["duplicate_ids"] == [second]
    assert fresh["possible_duplicate_ids"] == []
    assert db.get(m.BankObservation, third).status == "imported"
    assert upload(raw, "replay.qfx")["duplicate_ids"] == [third, second]
    with pytest.raises(Problem) as refusal:
        _resolve(db, third, first)
    assert refusal.value.code == "duplicate_identity"
    assert db.query(m.BankObservation).count() == 3
    # Reusing one identity for different contents rolls back the whole file.
    conflicting = statement(
        BANK.replace(b"bank-a", b"bank-d").replace(b"500.00", b"501.00")
    )
    with pytest.raises(Problem) as conflict:
        upload(conflicting, "conflict.ofx")
    assert conflict.value.code == "conflicting_source"
    assert "bank-b" not in str(conflict.value)
    assert db.query(m.BankObservation).count() == 3


def test_pre_upgrade_untyped_rows_are_not_rewritten_or_trusted_by_filename(portfolio):
    db, _, bank, *_ = portfolio
    old = dict(ROW, external_id="old")
    command = {
        "operation": "import_bank",
        "key": "unchanged-source",
        "data": dict(
            source_name="old.qbo", account_id=bank, source_sha256="1" * 64, rows=[old]
        ),
    }
    [original] = execute(db, command)["observation_ids"]
    row = db.get(m.BankObservation, original)
    before = (row.source_key, row.fingerprint, dict(row.source))
    typed = dict(old, external_id_kind="ofx_fitid")
    assert _import(db, bank, [typed], "later.ofx")["duplicate_ids"] == [original]
    assert execute(db, command)["replayed"]
    db.refresh(row)
    assert before == (row.source_key, row.fingerprint, row.source)
    possible = _import(db, bank, [dict(typed, external_id="other")], "new.ofx")
    assert possible["possible_duplicate_ids"] == possible["observation_ids"]
    assert len(possible["possible_duplicate_ids"]) == 1


def test_bulk_lookup_keeps_order_retries_and_out_of_window_conflicts(portfolio):
    db, _, bank, *_ = portfolio
    rows = [
        dict(
            ROW,
            date=(date(2026, 1, 2) + timedelta(days=i)).isoformat(),
            external_id=f"txn-{i}",
        )
        for i in range(503)
    ]
    original = _import(db, bank, rows + [rows[0]], "all.csv")
    assert original["count"] == 503
    assert original["duplicate_ids"] == original["observation_ids"][:1]
    replay = _import(db, bank, rows[::-1], "overlap.csv")
    assert (
        replay["count"] == 0
        and replay["duplicate_ids"] == original["observation_ids"][::-1]
    )
    changed = dict(rows[-1], date="2028-03-03")
    with pytest.raises(Problem) as conflict:
        _import(db, bank, [changed], "correction.csv")
    assert conflict.value.code == "conflicting_source"
    mixed = [dict(row, external_id=None, description="Other") for row in rows]
    mixed[-1]["description"] = rows[-1]["description"]
    result = _import(db, bank, mixed, "another.csv")
    assert result["possible_duplicate_ids"] == result["observation_ids"][-1:]


def test_card_ids_are_compared_within_verified_issuer_only(cards):
    db = cards["db"]
    a = dict(ROW, external_id="issuer-one")
    b = dict(ROW, external_id="issuer-two")
    one = issuer_rows(cards, [a], name="first.csv")
    two = issuer_rows(cards, [b], name="second.csv")
    assert one["count"] == two["count"] == 1
    assert two["possible_duplicate_ids"] == []
    assert issuer_rows(cards, [a])["duplicate_ids"] == one["observation_ids"]
    with pytest.raises(Problem) as refusal:
        _resolve(db, two["observation_ids"][0], one["observation_ids"][0])
    assert refusal.value.code == "duplicate_identity"
    other = _import(
        db, cards["card_account"], [dict(ROW, external_id="local")], "other.csv"
    )
    assert len(other["possible_duplicate_ids"]) == 1


def test_check_padding_is_reviewed_without_conflating_different_checks(portfolio):
    db, entity, bank, *_ = portfolio
    first = dict(ROW, payment_rail="Check", reference="000405")
    [original] = bank_rows(db, bank, [first], "one.csv")
    result = _import(
        db, bank, [dict(ROW, reference="405"), dict(ROW, reference="406")], "two.tsv"
    )
    repeated, other = result["observation_ids"]
    assert result["possible_duplicate_ids"] == [repeated]
    assert db.get(m.BankObservation, original).reference == "000405"
    assert db.get(m.BankObservation, other).status == "imported"
    with pytest.raises(Problem) as refusal:
        _resolve(db, other, original)
    assert refusal.value.code == "duplicate_identity"
    with pytest.raises(Problem):
        _resolve(db, repeated, original, evidence="   ")
    unrelated = m.ReviewItem(
        entity_id=entity,
        observation_id=repeated,
        code="purpose",
        detail="Independent review",
    )
    db.add(unrelated)
    db.flush()
    resolved = _resolve(db, repeated, original)
    assert resolved["review_lifecycle"]["gross_closures"] == 1
    assert unrelated.status == "open"
    # Never allow a two-way chain that removes both rows from the register.
    with pytest.raises(Problem):
        _resolve(db, original, repeated)
    assert db.get(m.BankObservation, original).status == "imported"


def test_mapped_ids_are_clues_and_distinct_post_closes_only_the_duplicate_review(
    portfolio,
):
    db, entity, bank, expense, _ = portfolio
    bank_rows(db, bank, [dict(ROW, external_id="id-1")], "first.csv")
    second = _import(db, bank, [dict(ROW, external_id="id-2")], "second.csv")
    [held] = second["possible_duplicate_ids"]
    review = db.query(m.ReviewItem).filter_by(observation_id=held).one()
    unrelated = m.ReviewItem(
        entity_id=entity,
        observation_id=held,
        code="purpose",
        detail="Independent review",
    )
    db.add(unrelated)
    db.flush()
    post = dict(
        observation_id=held, offset_account_id=expense, rationale="Paid check image"
    )
    with pytest.raises(Problem, match="distinct"):
        run(db, "post_bank", **post)
    result = run(db, "post_bank", duplicate_resolution="distinct", **post)
    assert (
        review.status == "resolved" and review.resolved_event_id == result["event_id"]
    )
    assert result["review_lifecycle"]["preexisting_closed_ids"] == [review.id]
    assert unrelated.status == "open"
    assert db.get(m.BankObservation, held).status == "posted"


@pytest.mark.parametrize(
    "filename,more",
    [
        ("file.csv", {"external_id": "A"}),
        ("file.ofx", {"external_id": "  "}),
        ("file.qbo", {}),
        ("file.qfx", {"external_id": "a", "source_sheet": "Sheet"}),
    ],
)
def test_invalid_fitid_claim_is_rejected(portfolio, filename, more):
    db, _, bank, *_ = portfolio
    with pytest.raises(Problem) as refusal:
        _import(db, bank, [dict(ROW, external_id_kind="ofx_fitid", **more)], filename)
    assert refusal.value.code == "bank_identity"
    assert db.query(m.BankObservation).count() == 0


@pytest.mark.parametrize("id_first", [False, True])
def test_source_remapping_cannot_create_a_second_postable_movement(portfolio, id_first):
    db, _, bank, expense, _ = portfolio
    content = b"Date,Amount,Ref,Id\n2026-01-13,-25.00,invoice,tx2\n"
    fields = {"date": "Date", "amount": "Amount", "description": "Ref"}
    packets = [
        parse_bank(content, "download.csv", mapping)
        for mapping in (fields, dict(fields, external_id="Id"))
    ]
    before, changed = packets[::-1] if id_first else packets
    [original] = run(db, "import_bank", account_id=bank, **before)["observation_ids"]
    event = run(
        db,
        "post_bank",
        observation_id=original,
        offset_account_id=expense,
        rationale="Invoice",
    )
    with pytest.raises(Problem) as conflict:
        run(db, "import_bank", account_id=bank, **changed)
    assert conflict.value.code == "conflicting_source"
    assert db.query(m.BankObservation).one().event_id == event["event_id"]
    assert run(db, "import_bank", account_id=bank, **before)["duplicate_ids"] == [
        original
    ]


def test_physical_positions_survive_paging_without_collapsing_identical_rows(portfolio):
    db, _, bank, *_ = portfolio
    first = dict(ROW, physical_row=2)
    second = dict(ROW, physical_row=3)
    with pytest.raises(Problem) as conflict:
        _import(db, bank, [first, first], "paged.csv")
    assert conflict.value.code == "conflicting_source"
    assert db.query(m.BankObservation).count() == 0
    [a] = _import(db, bank, [first], "paged.csv")["observation_ids"]
    [b] = _import(db, bank, [second], "paged.csv")["observation_ids"]
    assert a != b
    assert _import(db, bank, [second, first], "paged.csv")["duplicate_ids"] == [b, a]
    assert [db.get(m.BankObservation, i).source["physical_row"] for i in (a, b)] == [
        2,
        3,
    ]


def test_a_mapped_id_cannot_reappear_at_another_position_in_the_same_file(portfolio):
    db, _, bank, *_ = portfolio
    row = dict(ROW, external_id="tx", physical_row=2)
    _import(db, bank, [row], "paged.csv")
    with pytest.raises(Problem) as conflict:
        _import(db, bank, [dict(row, physical_row=3)], "paged.csv")
    assert conflict.value.code == "conflicting_source"
    assert db.query(m.BankObservation).count() == 1


def test_direct_command_cannot_add_an_id_to_an_existing_ordinal(portfolio):
    db, _, bank, *_ = portfolio
    _import(db, bank, [ROW], "manual.csv")
    with pytest.raises(Problem) as conflict:
        _import(db, bank, [dict(ROW, external_id="tx")], "manual.csv")
    assert conflict.value.code == "conflicting_source"


def test_resolutions_cannot_join_two_fitids_via_one_untyped_csv_anchor(portfolio):
    db, _, bank, expense, _ = portfolio
    [base] = bank_rows(db, bank, [ROW], "original.csv")
    run(
        db,
        "post_bank",
        observation_id=base,
        offset_account_id=expense,
        rationale="Invoice",
    )
    rows = [dict(ROW, external_id=i, external_id_kind="ofx_fitid") for i in ("A", "B")]
    a, b = _import(db, bank, rows, "another.ofx")["possible_duplicate_ids"]
    run(
        db,
        "batch",
        operations=[
            dict(
                operation="resolve_duplicate",
                data=dict(
                    observation_id=a, original_id=base, evidence="Source confirmed"
                ),
            )
        ],
    )
    with pytest.raises(Problem) as conflict:
        _resolve(db, b, base)
    assert conflict.value.code == "duplicate_identity"
    assert [db.get(m.BankObservation, i).status for i in (base, a, b)] == [
        "posted",
        "duplicate",
        "possible_duplicate",
    ]
    assert db.query(m.ReviewItem).filter_by(observation_id=b).one().status == "open"


def test_held_lines_cannot_replace_retained_originals_or_chain_groups(portfolio):
    db, _, bank, *_ = portfolio
    a, b = bank_rows(db, bank, [ROW, ROW], "original.csv")
    [held] = bank_rows(db, bank, [ROW], "later.csv")
    with pytest.raises(Problem):
        _resolve(db, a, held)
    assert _resolve(db, held, a)["duplicate_of"] == a
    with pytest.raises(Problem):
        _resolve(db, a, b)
    assert db.get(m.BankObservation, a).status == "imported"


def test_confirmed_payees_are_preserved_in_duplicate_review(portfolio):
    from tests.test_portfolio_payees import assign, create

    db, _, bank, *_ = portfolio
    a, b = bank_rows(db, bank, [ROW, ROW], "original.csv")
    first = create(db)
    second = run(
        db,
        "create_payee",
        kind="entity",
        code="other",
        display_name="Supplies",
        evidence="Separate party",
    )["payee_id"]
    run(db, "assign_payee", **assign(db, a, first))
    run(db, "assign_payee", **assign(db, b, second))
    with pytest.raises(Problem) as conflict:
        _resolve(db, b, a)
    assert conflict.value.code == "duplicate_identity"
    assert db.query(m.BankObservation).filter_by(status="imported").count() == 2


@pytest.mark.parametrize("bad", [" tx2", "tx2 ", "  "])
def test_issuer_ids_reject_ambiguous_padding(cards, bad):
    issuer_rows(cards, [dict(ROW, external_id="tx2")], name="one.csv")
    with pytest.raises(Problem) as conflict:
        issuer_rows(cards, [dict(ROW, external_id=bad)], name="two.csv")
    assert conflict.value.code == "bank_identity"
    assert cards["db"].query(m.BankObservation).count() == 1


def test_fitid_replay_preserves_original_check_format(portfolio):
    db, _, bank, *_ = portfolio

    def upload(number):
        parsed = parse_bank(
            statement(BANK.replace(b"0004", number)), "download.ofx", {}
        )
        parsed.pop("statement_account")
        return run(db, "import_bank", account_id=bank, **parsed)

    ids = upload(b"0004")["observation_ids"]
    assert upload(b"4")["duplicate_ids"] == ids
    assert db.get(m.BankObservation, ids[0]).reference == "0004"
    with pytest.raises(Problem) as conflict:
        upload(b"5")
    assert conflict.value.code == "conflicting_source"
