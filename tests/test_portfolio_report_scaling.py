"""Report projections keep effective scopes, complete proofs and journal order."""

from datetime import date

import pytest

from app.portfolio import ledger_snapshot, models as m, reports
from app.portfolio.schemas import MAX_ID
from app.portfolio.service import Problem
from tests.reference_portfolio_readers import ledger as reference_ledger
from tests.test_balancedbooks_portfolio import (
    account,
    bank_rows,
    entity,
    journal,
    ln,
    portfolio as _portfolio,
    run,
)
from tests.test_portfolio_report_reads import _queries

portfolio = _portfolio
START = date(2026, 1, 1)
END = date(2026, 1, 31)


@pytest.mark.parametrize("autoflush", [False, True])
def test_typed_stream_matches_reference_across_batches(
    portfolio, monkeypatch, autoflush
):
    db, owner, bank, expense, income = portfolio
    # Out-of-order posting dates, a large exact amount and both directions
    # of a one-cent movement. One journal crosses the streaming boundary.
    amounts = [1, 29, 101, 99999999999999] + list(range(101, 244))
    journal(
        db,
        owner,
        END,
        [
            line
            for amount in amounts
            for line in (ln(bank, amount), ln(income, -amount))
        ],
    )
    journal(db, owner, "2026-01-02", [ln(bank, -1), ln(expense, 1)])
    monkeypatch.setattr(db, "autoflush", autoflush)
    assert reports.ledger(db, END) == reference_ledger(db, END)
    result = reports.overview(db, START, END)
    assert result["bank_cash_cents"] == 100000 + sum(amounts) - 1


def test_filtered_basis_rows_are_independent_and_validate_account_scopes(portfolio):
    db, owner, bank, _, income = portfolio
    event = db.query(m.Event.id).scalar()
    basis = "modified_cash_bank_posting"
    adjustment = m.BasisAdjustment(
        event_id=event,
        entity_id=owner,
        date=END,
        reason="Synthetic basis adjustment",
        lines=[ln(bank, 29), ln(income, -29)],
    )
    db.add(adjustment)
    db.flush()
    packet = ledger_snapshot.LedgerSnapshot(db, END, account_id=bank)
    expected = reference_ledger(db, END, account_id=bank, basis=basis)
    assert packet.project(END, basis=basis) == expected
    assert packet.project(START, basis=basis) == expected[:-1]
    adjustment.lines[0]["debit_cents"] = 10
    packet.project(END, basis=basis)[-1]["debit_cents"] = 20
    assert packet.project(END, basis=basis) == expected
    db.add(
        m.BasisAdjustment(
            event_id=event,
            entity_id=owner,
            date=END,
            reason="Unknown account",
            lines=[ln(MAX_ID, 1), ln(income, -1)],
        )
    )
    db.flush()
    with pytest.raises(Problem, match="Account .* does not exist"):
        reports.ledger(db, END, basis=basis)


def test_overview_includes_effective_nonbank_reviews_only_in_scope(portfolio):
    db, owner, bank, expense, income = portfolio
    pid = run(db, "create_property", name="Site", code="P")["property_id"]
    ident = journal(db, owner, "2026-01-02", [ln(expense, 29), ln(income, -29)])[
        "event_id"
    ]
    line = reports.ledger(db, END, account_id=expense)[0]
    db.add(
        m.ReviewItem(
            code="evidence_gap",
            detail="Noncash review",
            entity_id=owner,
            event_id=ident,
        )
    )
    for day, selected in [(3, pid), (4, None)]:
        db.add(
            m.LineAllocation(
                line_id=line["line_id"],
                event_id=ident,
                date=date(2026, 1, day),
                components=[dict(property_id=selected, amount_cents=29)],
                evidence="Dated allocation",
            )
        )
    db.flush()
    with _queries(db) as sql:
        whole = reports.overview(db, START, END)
    assert whole["review_count"] == 1
    assert not any("re_cash_classifications" in query for query in sql)
    assert reports.overview(db, START, END, bank_id=bank)["review_count"] == 0
    for day, count in [(2, 0), (3, 1), (4, 0)]:
        part = reports.overview(db, START, date(2026, 1, day), property_id=pid)
        assert part["review_count"] == len(part["review_items"]) == count
        assert not part["banks"]


def test_bank_overview_large_event_filter_preserves_reviews(portfolio, monkeypatch):
    db, _, bank, *_ = portfolio
    oid = bank_rows(db, bank, [dict(date=END, amount_cents=500)])[0]
    run(db, "post_bank", observation_id=oid, rationale="Bank evidence")
    expected = reports.overview(db, START, END, bank_id=bank)
    assert any(row["observation_id"] == oid for row in expected["review_items"])
    original = ledger_snapshot.iter_ledger

    def extended(*args, **kwargs):
        rows = list(original(*args, **kwargs))
        yield from rows
        # More event IDs than a low SQLite bind ceiling; each pair nets to zero.
        for ident in range(10000, 11000):
            yield dict(rows[0], event_id=ident, debit_cents=29, credit_cents=0)
            yield dict(rows[0], event_id=ident, debit_cents=0, credit_cents=29)

    monkeypatch.setattr(ledger_snapshot, "iter_ledger", extended)
    with _queries(db) as sql:
        assert reports.overview(db, START, END, bank_id=bank) == expected
    if db.get_bind().dialect.name == "sqlite":
        assert all(query.count("?") < 500 for query in sql)


def test_report_id_batches_do_not_truncate_high_ids_or_the_last_batch(portfolio):
    db, *_ = portfolio
    ident = db.query(m.Event.id).scalar()
    absent = list(range(MAX_ID - 8200, MAX_ID + 1))
    for ids in ([ident, *absent], [*absent, ident]):
        with _queries(db) as sql:
            matches = [
                key
                for batch in reports._id_batches(db, ids)
                for (key,) in db.query(m.Event.id).filter(m.Event.id.in_(batch))
            ]
        assert matches == [ident]
        if db.get_bind().dialect.name in ("sqlite", "postgresql"):
            assert len(sql) == 2


def test_combined_and_single_entity_transfer_fields(portfolio):
    db, owner, bank, *_ = portfolio
    peer = entity(db, "PEER")
    other = account(db, peer, "peer", "asset", "bank")
    out = bank_rows(db, bank, [dict(date=END, amount_cents=-700)])[0]
    inc = bank_rows(db, other, [dict(date=END, amount_cents=700)], "in.csv")[0]
    run(
        db,
        "match_transfer",
        withdrawal_id=out,
        deposit_id=inc,
        purpose="advance",
        item="advance",
        evidence="Both statements",
    )
    with _queries(db) as sql:
        single = reports.statements(db, START, END, entity_ids=[owner])
    assert single["cash_flows"]["net_change_cents"] == -700
    assert any("FROM re_events" in q for q in sql)
    assert not any("re_events.source" in q for q in sql)
    combined = reports.statements(db, START, END)
    assert combined["cash_flows"]["sections_cents"]["internal_transit"] == 0
    overview = reports.overview(db, START, END)
    assert [row["balance_cents"] for row in overview["intercompany"]] == [700, 700]


def test_financing_retains_other_lines_in_their_original_order(portfolio):
    db, owner, _, expense, _ = portfolio
    debt = account(db, owner, "debt", "liability", "debt")
    fixed = account(db, owner, "fixed", "asset", "fixed_asset")
    ident = journal(
        db,
        owner,
        "2026-01-10",
        [ln(expense, 1), ln(fixed, 99), ln(debt, -100)],
    )["event_id"]
    report = reports.statements(db, START, END)
    (disclosure,) = report["cash_flows"]["noncash_events"]
    assert disclosure["event_id"] == ident
    assert [row["account_id"] for row in disclosure["lines"]] == [expense, fixed, debt]
