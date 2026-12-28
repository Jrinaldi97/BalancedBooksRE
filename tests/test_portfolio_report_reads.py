"""Equivalence and bounded-read checks for statement, property and payee reports."""

from contextlib import contextmanager
from datetime import date
import pytest
from sqlalchemy import event

from app.portfolio import models as m, payee_payments, payees, reports
from app.portfolio.property_summary import summary
from app.portfolio.service import Problem, control
from app.portfolio.statement_pack import compile_pack
from tests.test_balancedbooks_portfolio import (
    account,
    bank_rows,
    entity,
    journal,
    ln,
    portfolio as _portfolio,
    run,
)
from tests.test_portfolio_payees import assign, create
from tests.test_portfolio_payee_payments import _spend
from tests.test_portfolio_property_summary import _entries

portfolio = _portfolio
JAN = date(2026, 1, 1)
JAN_END = date(2026, 1, 31)
FEB = date(2026, 2, 1)
FEB_END = date(2026, 2, 28)


@contextmanager
def _queries(db):
    seen = []

    def collect(conn, cursor, sql, params, context, many):
        seen.append(sql)

    event.listen(db.get_bind(), "before_cursor_execute", collect)
    try:
        yield seen
    finally:
        event.remove(db.get_bind(), "before_cursor_execute", collect)


@pytest.mark.parametrize("basis", ["accrual", "modified_cash_bank_posting"])
@pytest.mark.parametrize("latest_first", [True, False])
def test_compare_matches_independent_cutoffs_in_either_order(
    portfolio, basis, latest_first
):
    db, _, bank, *_ = portfolio
    pid = _entries(portfolio)
    source = next(
        r for r in reports.ledger(db, JAN_END, account_id=bank) if not r["opening"]
    )
    db.add_all(
        [
            m.LineAllocation(
                line_id=source["line_id"],
                event_id=source["event_id"],
                date=FEB,
                components=[
                    {
                        "property_id": pid,
                        "cash_flow": "investing",
                        "amount_cents": 1200,
                    },
                    {"property_id": None, "cash_flow": "operating", "amount_cents": 34},
                ],
                evidence="Split confirmed in February",
            ),
            m.CashClassification(
                line_id=source["line_id"],
                event_id=source["event_id"],
                date=FEB_END,
                cash_flow="financing",
                reason="Later classification",
            ),
        ]
    )
    db.flush()
    early = reports.statements(db, JAN, JAN_END, property_id=pid, basis=basis)
    late = reports.statements(db, JAN, FEB_END, property_id=pid, basis=basis)
    assert early["cash_flows"]["ending_cents"] == 1234
    assert late["cash_flows"]["sections_cents"]["financing"] == 1200
    first, second = (FEB_END, JAN_END) if latest_first else (JAN_END, FEB_END)
    with _queries(db) as sql:
        pair = reports.comparative_statements(
            db, JAN, first, JAN, second, None, pid, basis, None
        )
    assert pair == ((late, early) if latest_first else (early, late))
    assert sum("transaction_lines.id AS line_id" in query for query in sql) == 1
    assert sum("FROM re_cash_classifications " in query for query in sql) == 1


def test_property_rollforward_keeps_old_reassigned_deposit(portfolio):
    db, owner, bank, *_ = portfolio
    pid = run(db, "create_property", code="NEW", name="New site")["property_id"]
    deposit = control(db, owner, "deposit")
    journal(db, owner, "2026-01-10", [ln(bank, 600), ln(deposit, -600)])
    line = reports.ledger(db, JAN_END, account_id=deposit)[0]
    db.add(
        m.LineAllocation(
            line_id=line["line_id"],
            event_id=line["event_id"],
            date=FEB,
            components=[{"property_id": pid, "amount_cents": -600}],
            evidence="Deposit attribution confirmed in February",
        )
    )
    db.flush()
    assert not summary(db, JAN, JAN_END, property_id=pid)["rows"]
    with _queries(db) as sql:
        (row,) = summary(db, FEB, FEB_END, property_id=pid)["rows"]
    assert row["deposit_opening_cents"] == row["deposit_ending_cents"] == 600
    assert row["deposit_change_cents"] == row["bank_movement_cents"] == 0
    assert not any("re_cash_classifications" in q for q in sql)


def test_group_workpapers_resolve_accounts_in_batches(portfolio):
    db, owner, _, expense, _ = portfolio
    sub = entity(db, "SUB")
    equity = control(db, sub, "equity")
    group = run(
        db,
        "create_reporting_group",
        code="GROUP",
        name="Combined",
        entity_ids=[owner, sub],
        start=JAN,
        control_assessment="Ownership reviewed",
        reviewed_by="Reviewer",
        evidence="Synthetic records",
    )["group_id"]
    for n in range(1, 11):
        run(
            db,
            "group_adjustment",
            group_id=group,
            date=JAN,
            basis="accrual",
            lines=[ln(expense, n), ln(equity, -n)],
            reason="Workpaper",
            evidence="Synthetic support",
            reviewed_by="Reviewer",
        )
    db.expunge_all()
    with _queries(db) as sql:
        result = compile_pack(db, JAN, JAN_END, group_id=group, for_export=True)
    lines = result["sections"]["group_adjustments"]
    assert len(lines) == 20
    assert {r["entity_id"] for r in lines} == {owner, sub}
    assert result["current"]["totals"]["income_statement"]["net_income_cents"] == -55
    assert sum("FROM accounts " in q for q in sql) <= 3


def test_bulk_event_batches_preserve_ancestry_and_missing_id_guard(portfolio):
    db, _, bank, *_ = portfolio
    root = reports.ledger(db, JAN_END, account_id=bank)[0]["event_id"]
    selected = list(range(10000, 10600))
    db.execute(
        m.Event.__table__.insert(),
        [
            dict(
                id=i,
                code=f"F{i}",
                kind="journal",
                date=JAN,
                description="Synthetic",
                rationale="Reviewed",
                actor="Test",
                corrects_id=root if i == selected[-1] else None,
            )
            for i in selected
        ],
    )
    with _queries(db) as sql:
        result = reports._settlement_accounts(db, selected, JAN_END)
    assert result == {selected[-1]: {bank: "bank"}}
    assert len(sql) <= 5
    with pytest.raises(Problem, match="does not exist"):
        reports._settlement_accounts(db, selected + [999999], JAN_END)


def test_candidate_preselection_keeps_implicit_transfer_and_retractions(portfolio):
    db, owner, bank, *_ = portfolio
    other = entity(db, "PEER")
    target = account(db, other, "peer-bank", "asset", "bank")
    holder = db.query(m.Payee.id).filter_by(entity_id=other).scalar()
    vendor = create(db)
    out = bank_rows(db, bank, [dict(date=JAN_END, amount_cents=-500)])[0]
    inc = bank_rows(db, target, [dict(date=FEB, amount_cents=500)], "in.csv")[0]
    run(
        db,
        "match_transfer",
        withdrawal_id=out,
        deposit_id=inc,
        purpose="advance",
        item="advance",
        evidence="Paired statements",
    )

    def counts(pid):
        return payees.register(db, payee_id=pid, counts_only=True)["observations"]

    assert counts(holder) == 1 and not counts(vendor)
    assert payee_payments.review(db, 2026, payee_id=holder)["observations"] == 1
    run(db, "assign_payee", **assign(db, out, vendor))
    assert not counts(holder) and counts(vendor) == 1
    run(db, "assign_payee", **assign(db, out, None))
    assert not counts(holder) and not counts(vendor)
    assert not payees.register(db, status="confirmed")["transactions"]
    assert (
        payees.register(db, observation_id=out)["transactions"][0]["payee"]["status"]
        == "unresolved"
    )
    assert payee_payments.review(db, 2026, payee_id=vendor)["observations"] == 0


@pytest.mark.parametrize("relative", ["child", "sibling"])
def test_proof_queries_run_once_only_for_candidates_and_include_later_revisions(
    portfolio, monkeypatch, relative
):
    db, owner, bank, expense, _ = portfolio
    vendor = create(db)
    calls = []
    real = payee_payments._expense_proofs

    def load(*args):
        calls.append(True)
        return real(*args)

    monkeypatch.setattr(payee_payments, "_expense_proofs", load)
    _spend(db, bank, expense, None, 1500)
    assert payee_payments.review(db, 2026)["reason_counts"] == {"unresolved_payee": 1}
    assert not calls
    _spend(db, bank, expense, vendor, 501)
    oid = _spend(db, bank, None, vendor, 502)
    original = db.get(m.BankObservation, oid).event_id
    flag = db.query(m.ReviewItem).filter_by(observation_id=oid, code="suspense").one()
    correction = run(
        db,
        "correct_suspense",
        review_id=flag.id,
        account_id=expense,
        date="2027-01-01",
        evidence="Expense invoice",
    )["event_id"]
    assert payee_payments.review(db, 2026)["reason_counts"]["expense_payment"] == 2
    assert len(calls) == 1
    journal(
        db,
        owner,
        "2027-02-01",
        [ln(expense, 1), ln(control(db, owner, "equity"), -1)],
        corrects_id=correction if relative == "child" else original,
    )
    result = payee_payments.review(db, 2026, view="transactions")
    assert len(calls) == 2
    assert result["reason_counts"]["mixed_or_revised_posting"] == 1
    assert result["payment_screen"]["direct_outgoing_cents"] == 501


def test_directory_search_and_direct_screen_do_not_load_extra_private_fields(portfolio):
    db, _, bank, expense, _ = portfolio
    vendor = create(db)
    db.expunge_all()
    with _queries(db) as sql:
        (profile,) = payees.directory(db, search="Tools")["payees"]
    assert profile["payee_id"] == vendor and not profile["has_tax_id"]
    for column in (
        "re_payee_profiles.contact",
        "re_payee_profiles.evidence",
        "re_payee_tax.sealed",
    ):
        assert not any(column in q for q in sql)
    (detailed,) = payees.directory(db, payee_id=vendor)["payees"]
    assert detailed["contact"]["city"] == "Boston"
    _spend(db, bank, expense, vendor, 240)
    _spend(db, bank, expense, None, 260)
    with _queries(db) as sql:
        direct = payee_payments.review(db, 2026, view="transactions", bucket="direct")
    assert direct["observations"] == 1
    assert not any("re_bank_observations.description" in q for q in sql)
    with _queries(db) as sql:
        held = payee_payments.review(db, 2026, view="transactions", bucket="review")
    (row,) = held["transactions"]
    assert row["amount_cents"] == -260
    assert row["source_clues"]["description"] == "private memo *****0101"
    assert sum("re_bank_observations.description" in q for q in sql) == 1


def test_overlapping_comparisons_keep_returned_source_lines_independent(portfolio):
    db, owner, *_ = portfolio
    fixed = account(db, owner, "equipment", "asset", "fixed_asset")
    debt = account(db, owner, "debt", "liability", "debt")
    journal(db, owner, "2026-01-10", [ln(fixed, 1200), ln(debt, -1200)])
    pair = reports.comparative_statements(
        db, JAN, JAN_END, JAN, FEB_END, None, None, "accrual", None
    )
    first, second = [
        period["cash_flows"]["noncash_events"][0]["lines"] for period in pair
    ]
    assert first == second and first[0]["debit_cents"] == 1200
    first[0]["debit_cents"] = 0
    assert second[0]["debit_cents"] == 1200
