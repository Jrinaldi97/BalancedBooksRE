"""Transaction register and original movement checks on synthetic books."""

from datetime import date
from hashlib import sha256
import os
from pathlib import Path
import sqlite3

from openpyxl import load_workbook
import pytest
from sqlalchemy import event

from app.models.audit import AuditLog
from app.portfolio import models as m
from app.portfolio.observation_state import observation_packets, observation_states
from app.portfolio.schemas import MAX_ID
from app.portfolio.service import Problem, digest
from app.portfolio.transaction_register import (
    family_page,
    movement_check,
    receipt_candidates,
    register_page,
    save_register,
)
from app.portfolio.verification_export import _attach_receipts, verification_export
from tests.test_balancedbooks_portfolio import (
    bank_rows,
    entity,
    journal,
    ln,
    portfolio as _portfolio,
    run,
)
from tests.test_portfolio_card_workflows import cards as _cards, issuer_rows, reference
from tests.test_portfolio_review_workspace import document
from tests.test_portfolio_runtime import synthetic_observations

portfolio = _portfolio
cards = _cards


def test_equal_physical_lines_are_never_deduplicated(portfolio):
    db, owner, bank, _, income = portfolio
    event_id = journal(
        db, owner, "2026-01-06", [ln(bank, 200), ln(bank, 200), ln(income, -400)]
    )["event_id"]
    # Two equal legs of a zero-net reallocation must also cancel exactly.
    journal(db, owner, "2026-01-07", [ln(bank, 200), ln(bank, 200), ln(bank, -400)])
    packet = movement_check(db, bank, date(2026, 1, 1), date(2026, 1, 31), 0, 5, None)
    assert packet["opening_journal_cents"] == 100000
    assert packet["ledger_movement_cents"] == 400
    assert packet["discrepancies"] == 1
    assert packet["rows"] == [
        {
            "type": "unassigned_journal",
            "event_id": event_id,
            "date": "2026-01-06",
            "amount_cents": 400,
        }
    ]


def test_movement_pages_preserve_unlinked_and_ambiguous_sources(portfolio):
    db, owner, bank, _, income = portfolio
    observations = bank_rows(
        db,
        bank,
        [
            dict(date="2026-01-06", amount_cents=i, description=f"Deposit {i}")
            for i in (110, 120, 130)
        ],
    )
    events = []
    for source in (
        {"observation_id": observations[0]},
        {"observation_ids": observations[1:]},
        {},
        {},
    ):
        events.append(
            journal(
                db,
                owner,
                "2026-01-06",
                [ln(bank, 110), ln(income, -110)],
                source=source,
            )["event_id"]
        )
    first = date(2026, 1, 1)
    last = date(2026, 1, 31)
    full = movement_check(db, bank, first, last, 0, 100, None)
    assert full["observations"] == full["unposted_or_unlinked"] == 3
    assert full["discrepancies"] == 6 and full["next_offset"] is None
    assert [r["observation_id"] for r in full["rows"][:3]] == observations
    assert [r["identified_ledger_cents"] for r in full["rows"][:3]] == [110, 0, 0]
    assert [r["event_id"] for r in full["rows"][3:]] == events[1:]
    for offset in range(8):
        page = movement_check(db, bank, first, last, offset, 2, full["book_digest"])
        assert page["rows"] == full["rows"][offset : offset + 2]
        assert page["discrepancies"] == full["discrepancies"]
        assert page["next_offset"] == (offset + 2 if offset < 4 else None)
    with pytest.raises(Problem, match="Refresh"):
        movement_check(db, bank, first, last, 2, 2, None)


def test_page_keeps_full_scope_counts_and_all_open_flags(db_session):
    db = db_session
    owner, bank, ids = synthetic_observations(db, 3)
    other = entity(db, "OTHER")

    def flag(oid, code, holder=owner, status="open"):
        return m.ReviewItem(
            code=code,
            detail="Synthetic",
            observation_id=oid,
            entity_id=holder,
            status=status,
        )

    # One observation spans the fetch boundary. Repeated flags of one type
    # count toward multiple flags, but not multiple selected types.
    codes = [f"review{i:03d}" for i in range(260)]
    db.add_all(
        [
            flag(ids[0], codes[0]),
            flag(ids[0], codes[0]),
            flag(ids[0], codes[1], other),
            flag(ids[0], codes[2], status="resolved"),
            *(flag(ids[1], code) for code in codes),
            flag(ids[2], codes[1]),
            flag(None, codes[2]),
            flag(None, codes[2]),
        ]
    )
    db.flush()
    summary = register_page(db, codes, "open", 0, 1, None, [owner], counts_only=True)
    assert summary["flags"] == 265 and summary["distinct_transactions"] == 3
    assert summary["multiple_selected_types"] == 1
    assert summary["multiple_selected_flags"] == 2
    assert summary["flags_without_observation"] == 2
    assert summary["by_type"][codes[0]] == summary["by_type"][codes[2]] == 3
    assert "transactions" not in summary
    cursor = 0
    for i, expected_id in enumerate(ids):
        page = register_page(
            db, codes, "open", cursor, 1, summary["book_digest"], [owner]
        )
        assert all(page[k] == v for k, v in summary.items() if k != "snapshot_utc")
        (transaction,) = page["transactions"]
        assert transaction["observation"]["id"] == expected_id
        if i == 0:
            assert [r["code"] for r in transaction["selected_flags"]] == [codes[0]] * 2
            opened = [r["code"] for r in transaction["all_open_flags"]]
            assert codes[1] in opened and codes[2] not in opened
        cursor = page["next_after_id"]
        assert cursor == (expected_id if i < 2 else None)
    empty = register_page(
        db, codes, "open", ids[-1], 1, summary["book_digest"], [owner]
    )
    assert empty["flags"] == 265 and not empty["transactions"]
    by_account = register_page(db, None, "open", 0, 1, None, account_ids=[bank])
    assert by_account["flags_without_observation"] == 0
    top = by_account["transactions"][0]
    assert top["selected_flags"] == top["all_open_flags"]
    top["selected_flags"][0]["code"] = "changed-by-caller"
    assert top["selected_flags"] != top["all_open_flags"]


@pytest.mark.parametrize("status", ["resolved", None])
def test_history_counts_match_pages_for_overlapping_filters(db_session, status):
    db = db_session
    owner, bank, ids = synthetic_observations(db, 3)
    peer = entity(db, "PEER")
    flags = []
    for oid, code, holder in [
        (ids[2], "B", owner),
        (ids[1], "A", owner),
        (ids[0], "B", owner),
        (ids[0], "A", owner),
        (ids[1], "A", owner),
        (ids[1], "B", peer),
        (None, "B", owner),
        (None, "A", owner),
        (None, "A", owner),
    ]:
        flags.append(
            m.ReviewItem(
                code=code,
                entity_id=holder,
                observation_id=oid,
                detail="Synthetic history",
                status="resolved",
            )
        )
    db.add_all(flags)
    db.flush()
    args = (db, ["A", "B"], status)
    counts = register_page(*args, 0, 1, None, [owner], counts_only=True)
    assert counts["flags"] == 8 and counts["by_type"] == {"A": 5, "B": 3}
    assert counts["distinct_transactions"] == 3
    assert counts["flags_without_observation"] == 3
    assert counts["multiple_selected_types"] == 1
    assert counts["multiple_selected_flags"] == 2
    cursor = 0
    for index, oid in enumerate(ids):
        page = register_page(*args, cursor, 1, counts["book_digest"], [owner], [bank])
        assert page["flags"] == 5 and page["flags_without_observation"] == 0
        assert page["multiple_selected_types"] == 1
        assert page["multiple_selected_flags"] == 2
        (row,) = page["transactions"]
        assert row["observation"]["id"] == oid
        assert row["selected_flags"] == [
            {"review_id": flag.id, "code": flag.code}
            for flag in flags
            if flag.observation_id == oid and flag.entity_id == owner
        ]
        assert {f["code"] for f in row["all_open_flags"]} == {
            "suspense",
            "unallocated_property",
        }
        cursor = page["next_after_id"]
        assert cursor == (oid if index < 2 else None)
    empty = register_page(*args, 0, 1, None, [owner], [])
    assert not empty["transactions"] and empty["flags"] == 0
    assert empty["flags_without_observation"] == empty["multiple_selected_flags"] == 0


def test_indexed_source_walk_ignores_malformed_and_unrelated_references(db_session):
    from sqlalchemy import select
    from app.portfolio.check_register import _family

    db = db_session
    _, _, ids = synthetic_observations(db, 2)
    originals = [db.get(m.BankObservation, oid).event_id for oid in ids]
    sources = [
        {"observation_id": ids[0], "observation_ids": ids},
        {"observation_ids": [ids[1], ids[1]]},
        {"observation_ids": "not a JSON array"},
        {"observation_ids": {"item": ids[0]}},
        {"observation_ids": [str(ids[1]), {"value": ids[0]}, None]},
        {"observation_id": "not an ID"},
        {"observation_id": 10**40},
    ]
    events = [
        m.Event(
            kind="journal",
            code=f"R{i}",
            actor="test",
            rationale="Synthetic legacy source",
            description="Test",
            date=date(2026, 1, 2),
            source=source,
        )
        for i, source in enumerate(sources)
    ]
    db.add_all(events)
    db.flush()
    expected = [
        [originals[0], events[0].id],
        [originals[1], events[0].id, events[1].id],
    ]
    for selected in [ids, ids[1:], ids[::-1]]:
        assert [row["event_ids"] for row in observation_states(db, selected)] == [
            expected[ids.index(oid)] for oid in selected
        ]
        family = _family(selected, postgres=db.get_bind().dialect.name == "postgresql")
        assert sorted(db.execute(select(family.c.oid, family.c.eid))) == sorted(
            (oid, eid) for oid in selected for eid in expected[ids.index(oid)]
        )


def test_history_counts_and_page_hold_one_snapshot_during_write(tmp_path):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    from app.database import Base

    engine = create_engine(f"sqlite:///{tmp_path / 'register.db'}")
    try:
        with engine.connect() as conn:
            conn.exec_driver_sql("PRAGMA journal_mode=WAL")
        Base.metadata.create_all(engine)

        def resolved(oid):
            return m.ReviewItem(
                code="test", observation_id=oid, detail="History", status="resolved"
            )

        with Session(engine) as db:
            _, _, ids = synthetic_observations(db, 2)
            db.add(resolved(ids[1]))
            db.commit()
        writes = []

        @event.listens_for(engine, "after_cursor_execute")
        def insert_after_first_count(_conn, _cursor, sql, *_args):
            if not writes and "FROM re_review_items" in sql:
                writes.append(True)
                with Session(engine) as writer:
                    writer.add(resolved(ids[0]))
                    writer.commit()

        with Session(engine) as db:
            old = register_page(db, None, "resolved", 0, 1, None)
            assert writes and old["flags"] == old["distinct_transactions"] == 1
            assert old["transactions"][0]["observation"]["id"] == ids[1]
            assert old["next_after_id"] is None
        with Session(engine) as db:
            new = register_page(db, None, "resolved", 0, 1, None)
            assert new["flags"] == new["distinct_transactions"] == 2
            assert new["transactions"][0]["observation"]["id"] == ids[0]
            assert new["next_after_id"] == ids[0]
    finally:
        engine.dispose()


def test_family_history_is_scoped_redacted_paged_and_batched(db_session):
    db = db_session
    owner, _, (oid, other) = synthetic_observations(db)
    event_id = db.get(m.BankObservation, oid).event_id
    flag = m.ReviewItem(
        entity_id=owner, observation_id=oid, status="open", code="extra", detail="Test"
    )
    db.add(flag)
    db.flush()
    history = AuditLog(
        record_id=flag.id,
        table_name="re_review_items",
        action="UPDATE",
        new_values={"nested": {"api_key": "synthetic-private", "reason": "keep"}},
    )
    unrelated = AuditLog(record_id=flag.id, table_name="other", action="UPDATE")
    db.add_all([history, unrelated])
    for i in range(3):
        doc = m.Document(code=f"D{i}", title="Synthetic")
        db.add(doc)
        db.flush()
        db.add(m.DocumentLink(event_id=event_id, document_id=doc.id))
        for n in range(i):
            db.add(m.DocumentLocation(document_id=doc.id, locator=f"version-{n}"))
    old = m.ResearchRecord(
        kind="research", actor="test", observation_id=oid, payload={}
    )
    db.add(old)
    db.flush()
    latest = m.ResearchRecord(
        kind="research",
        actor="test",
        observation_id=other,
        related_observation_id=oid,
        supersedes_id=old.id,
        payload={},
    )
    db.add(latest)
    db.flush()
    queries = []

    def record(*args):
        queries.append(args[2].lower())

    event.listen(db.get_bind(), "before_cursor_execute", record)
    try:
        packet = family_page(db, oid, 0, 200, None)
    finally:
        event.remove(db.get_bind(), "before_cursor_execute", record)
    assert sum("from re_cash_classifications" in sql for sql in queries) == 1
    assert sum("from re_document_locations" in sql for sql in queries) == 1
    assert not any(
        "where re_research_records.supersedes_id =" in sql for sql in queries
    )

    def rows(kind):
        return [r["data"] for r in packet["rows"] if r["kind"] == kind]

    audits = rows("Review history")
    assert all(r["table_name"] == "re_review_items" for r in audits)
    assert [r["id"] for r in audits] == sorted(r["id"] for r in audits)
    assert next(r for r in audits if r["id"] == history.id)["new_values"] == {
        "nested": {"api_key": "***", "reason": "keep"}
    }
    assert [
        [v["locator"] for v in r["locations"]] for r in rows("Linked document")
    ] == [[], ["version-0"], ["version-0", "version-1"]]
    assert [
        (r["id"], r["current"], r["superseded_by"]) for r in rows("Workpaper revision")
    ] == [(old.id, False, latest.id), (latest.id, True, None)]
    effective = {
        basis: rows("Effective " + basis)
        for basis in ("accrual", "modified_cash_bank_posting")
    }
    assert digest(effective) == rows("Effective state")[0]["effective_ledger_digest"]
    offset = 0
    collected = []
    while offset is not None:
        page = family_page(db, oid, offset, 4, packet["book_digest"])
        collected.extend(page["rows"])
        offset = page["next_offset"]
    assert collected == packet["rows"]
    with pytest.raises(Problem, match="Refresh"):
        family_page(db, oid, 4, 4, "outdated")


def test_shared_event_preserves_source_order_and_isolation(db_session):
    db = db_session
    owner, bank, ids = synthetic_observations(db)
    events = [db.get(m.BankObservation, oid).event_id for oid in reversed(ids)]
    journal(
        db,
        owner,
        "2026-01-03",
        [ln(bank, 100), ln(bank, -100)],
        source={"observation_ids": ids, "source_event_ids": events},
    )
    packets = list(observation_packets(db, list(reversed(ids))))
    assert [s["observation"]["id"] for s, _ in packets] == list(reversed(ids))
    for state, projections in packets:
        assert [r["observation_id"] for r in state["source_observations"]] == ids
        assert digest(projections) == state["effective_ledger_digest"]
        assert state == observation_states(db, [state["observation"]["id"]])[0]
    packets[0][0]["source_observations"][0]["amount_cents"] = -999
    assert packets[1][0]["source_observations"][0]["amount_cents"] == 100


def test_register_rejects_oversized_ids_before_binding(db_session):
    with pytest.raises(Problem, match="positive observation IDs"):
        observation_states(db_session, [MAX_ID + 1])
    with pytest.raises(Problem, match="positive scope IDs"):
        register_page(db_session, None, "open", 0, 1, None, account_ids=[MAX_ID + 1])
    with pytest.raises(Problem, match="valid offset"):
        family_page(db_session, 1, MAX_ID, 10, None)
    with pytest.raises(Problem, match="signed cents"):
        receipt_candidates(db_session, 1, None, None, MAX_ID + 1)
    with pytest.raises(Problem, match="cursor"):
        verification_export(db_session, after_id=MAX_ID + 1)


def test_shared_projection_blocks_duplicate_expense_reimbursements(portfolio):
    db, _, bank, expense, _ = portfolio
    ids = bank_rows(
        db,
        bank,
        [
            dict(date="2026-01-02", amount_cents=-300, description="Expense"),
            dict(date="2026-01-03", amount_cents=-250, description="Settlement"),
        ],
    )
    for oid in ids:
        run(
            db,
            "post_bank",
            observation_id=oid,
            offset_account_id=expense,
            rationale="Synthetic proof",
        )
    proof = document(db)
    queries = []

    def record(*args):
        queries.append(args[2].lower())

    event.listen(db.get_bind(), "before_cursor_execute", record)
    try:
        with pytest.raises(Problem, match="Both families recognize expense"):
            run(
                db,
                "link_observation_application",
                source_observation_id=ids[0],
                settlement_observation_id=ids[1],
                kind="reimbursement",
                amount_cents=250,
                evidence=proof,
            )
    finally:
        event.remove(db.get_bind(), "before_cursor_execute", record)
    assert sum("from re_cash_classifications" in sql for sql in queries) == 1
    assert not db.query(m.ResearchRecord).filter_by(kind="application").count()


@pytest.mark.parametrize("ambiguous", [True, False])
def test_card_link_still_requires_unique_identity_and_both_bases(cards, ambiguous):
    db = cards["db"]
    day = "2026-02-05"
    oid = issuer_rows(cards, [dict(date=day, amount_cents=-450, external_id="charge")])[
        "observation_ids"
    ][0]
    lines = [ln(cards["card_account"], -450), ln(cards["expense"], 450)]
    source = {"id": "charge", "status": "settled"}
    eid = journal(db, cards["holder"], day, lines, source=source)["event_id"]
    if ambiguous:
        journal(db, cards["holder"], day, lines, source=source)
        failure = "exactly one journal liability line"
    else:
        # A synthetic legacy adjustment affects only the modified cash basis.
        db.add(
            m.BasisAdjustment(
                event_id=eid,
                entity_id=cards["holder"],
                date=date.fromisoformat(day),
                reason="Synthetic basis conflict",
                lines=lines,
            )
        )
        db.flush()
        failure = "one exact issuer movement on each basis"
    with pytest.raises(Problem, match=failure):
        run(
            db,
            "link_existing_card_journal",
            **reference(db, oid),
            event_id=eid,
            journal_id=db.query(m.JournalScope.transaction_id)
            .filter_by(event_id=eid)
            .scalar(),
            provider_transaction_id="charge",
            evidence="Issuer row",
        )
    assert db.get(m.BankObservation, oid).event_id is None


def test_verification_indexes_preserve_shared_and_mixed_receipt_links(db_session):
    from migrations.versions.bb0011_ledger_indexes import _RECEIPTS

    db = db_session
    owner, bank, ids = synthetic_observations(db)
    first, second = [db.get(m.BankObservation, oid).event_id for oid in ids]
    review = db.query(m.ReviewItem.id).filter_by(observation_id=ids[0]).first()[0]
    shared = journal(
        db,
        owner,
        "2026-01-02",
        [ln(bank, 50), ln(bank, -50)],
        source={"observation_ids": ids},
    )["event_id"]
    receipts = {
        "z": {"event_ids": [shared, first, shared], "review_id": review},
        "d": {"event_id": first, "replayed": True},
        "c": {"validated_event_id": second},
        "b": {"review_id": review},
        "a": {"event_ids": [first, second]},
        "f": {"event_ids": [shared]},
        "e": {"event_id": MAX_ID, "review_id": MAX_ID},
    }
    for key, result in receipts.items():
        db.add(
            m.RequestRecord(
                key=key,
                operation="fixture",
                result=result,
                actor="test",
                digest=digest(result),
            )
        )
    db.flush()
    original = verification_export(db)
    for name, definition in _RECEIPTS.items():
        db.connection().exec_driver_sql(
            f"CREATE INDEX IF NOT EXISTS {name} ON {definition}"
        )
    indexed = verification_export(db)
    assert indexed == original
    for row, expected in zip(indexed["rows"], ("abdfz", "acfz"), strict=True):
        refs = [r for r in row["receipt_references"] if r["operation"] == "fixture"]
        assert [r["key"] for r in refs] == list(expected)
        for ref in refs:
            fields = receipts[ref["key"]]
            assert ref["effect_digest"] == digest(
                {k: v for k, v in fields.items() if k != "replayed"}
            )
    page = verification_export(db, limit=1)
    last = verification_export(db, page["next_after_id"], 1, page["book_digest"])
    assert page["rows"] + last["rows"] == indexed["rows"]
    assert last["complete"]


def test_saved_register_is_private_and_verifiable(db_session, tmp_path):
    synthetic_observations(db_session, 1)
    folder = tmp_path / "Exports"
    report = save_register(db_session, folder)
    path = Path(report["path"])
    assert path.parent == folder and list(folder.iterdir()) == [path]
    assert report["bytes"] == path.stat().st_size
    assert report["sha256"] == sha256(path.read_bytes()).hexdigest()
    workbook = load_workbook(path, read_only=True)
    try:
        assert any(row[0] == "Transaction" for row in workbook.active.values)
    finally:
        workbook.close()
    if os.name == "posix":
        assert not path.stat().st_mode & 0o077
        redirect = tmp_path / "redirect"
        redirect.symlink_to(folder, target_is_directory=True)
        with pytest.raises(Problem, match="symbolic link"):
            save_register(db_session, redirect)
        assert list(folder.iterdir()) == [path]


def test_large_receipt_scopes_fit_legacy_sqlite_bind_limit(db_session):
    db = db_session
    row = {
        "event_ids": list(range(1, 501)),
        "reviews": [{"id": index} for index in range(1, 1101)],
        "receipt_references": [],
    }
    for key, result in (
        ("a", {"event_ids": [500]}),
        ("b", {"event_id": 501}),
        ("c", {"review_id": 1100}),
        ("d", {"validated_event_id": 1}),
    ):
        db.add(
            m.RequestRecord(
                key=key,
                operation="fixture",
                result=result,
                actor="test",
                digest=digest(result),
            )
        )
    db.flush()
    connection = db.connection().connection.driver_connection
    previous = connection.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 999)
    try:
        _attach_receipts(db, [row])
    finally:
        connection.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, previous)
    assert [r["key"] for r in row["receipt_references"]] == ["a", "c", "d"]
