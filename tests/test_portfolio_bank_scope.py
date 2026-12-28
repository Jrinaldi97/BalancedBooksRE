"""Scoped reports retain source links without multiplying settlement amounts."""

from datetime import date

import pytest

from app.portfolio import models as m, reports
from app.portfolio.agent_exports import book_digest
from app.portfolio.property_summary import summary
from app.portfolio.statement_exports import csv_bytes
from app.portfolio.statement_pack import compile_pack
from tests.test_balancedbooks_portfolio import (
    account,
    bank_rows,
    journal,
    ln,
    portfolio as _portfolio,
    run,
)

portfolio = _portfolio
START = date(2026, 2, 1)
END = date(2026, 2, 28)
DAY = "2026-02-03"


def allocation(owner, account_id, amount):
    return dict(entity_id=owner, account_id=account_id, date=DAY, amount_cents=amount)


@pytest.mark.parametrize("correction_day", [DAY, "2026-03-01"])
def test_management_correction_follows_the_one_bank_and_its_settlement_date(
    portfolio, correction_day
):
    db, owner, bank, expense, _ = portfolio
    other = account(db, owner, "second", "asset", "bank")
    prop = run(db, "create_property", code="P", name="Site")["property_id"]
    obs = bank_rows(db, bank, [dict(date=DAY, amount_cents=-12000)])[0]
    original = run(db, "post_bank", observation_id=obs, rationale="Bank statement")
    review = db.query(m.ReviewItem).filter_by(code="suspense").one()
    correction = run(
        db,
        "correct_suspense",
        review_id=review.id,
        date=correction_day,
        account_id=expense,
        property_id=prop,
        evidence="Invoice",
    )
    stamp = book_digest(db)
    assert reports.overview(db, START, END)["expense_cents"] == 12000
    scoped = reports.overview(db, START, END, bank_id=bank, property_id=prop)
    assert scoped["expense_cents"] == 12000
    assert not scoped["bank_scope"]["ambiguous_allocation_count"]
    assert reports.overview(db, START, END, bank_id=other)["expense_cents"] == 0
    assert (
        reports.overview(db, date(2026, 3, 1), date(2026, 3, 31), bank_id=bank)[
            "expense_cents"
        ]
        == 0
    )
    report = reports.statements(db, START, END)
    assert {original["event_id"], correction["event_id"]} <= set(
        report["source_event_ids"]
    )
    assert report["basis_reconciliation"]["bank_management_net_cents"] == -12000
    assert compile_pack(db, START, END)["current"]["source_events"] == len(
        report["source_event_ids"]
    )
    assert book_digest(db) == stamp
    assert db.get(m.BankObservation, obs).event_id == original["event_id"]


@pytest.mark.parametrize(
    "role, kind",
    [("bank", "asset"), ("cash_equivalent", "asset"), ("credit_card", "liability")],
)
def test_shared_settlement_is_not_attributed_in_full_to_each_bank(
    portfolio, role, kind
):
    db, owner, bank, _, income = portfolio
    second = account(db, owner, "other", kind, role)
    unrelated = account(db, owner, "other bank", "asset", "bank")
    shared = journal(
        db,
        owner,
        DAY,
        [ln(bank, 2000), ln(second, 3000), ln(income, -5000)],
        management=[allocation(owner, income, 5000)],
    )["event_id"]
    journal(
        db,
        owner,
        DAY,
        [ln(bank, 100), ln(bank, 200), ln(income, -300)],
        management=[allocation(owner, income, 300)],
    )
    assert reports.overview(db, START, END)["income_cents"] == 5300
    for source in ([bank, second] if role == "bank" else [bank]):
        part = reports.overview(db, START, END, bank_id=source)
        assert part["income_cents"] == (300 if source == bank else 0)
        scope = part["bank_scope"]
        assert scope["bank_id"] == source
        assert (
            scope["ambiguous_allocation_count"] == scope["ambiguous_event_count"] == 1
        )
        assert scope["ambiguous_event_ids"] == [shared]
        assert scope["more_ambiguous_events"] is False
        assert scope["selected_allocation_count"] == int(source == bank)
        assert scope["selected_net_cents"] == part["income_cents"]
        before = scope["before_bank_filter"]
        assert before["allocation_count"] == 2 and before["net_cents"] == 5300
        assert before["by_source"]["ambiguous"]["net_cents"] == 5000
        assert "multiple settlement accounts" in part["note"]
    assert not reports.overview(db, START, END, bank_id=unrelated)["bank_scope"][
        "ambiguous_event_ids"
    ]


def test_correction_chain_cannot_hide_a_second_physical_bank(portfolio):
    db, owner, bank, _, income = portfolio
    second = account(db, owner, "other", "asset", "bank")
    original = journal(db, owner, DAY, [ln(bank, 100), ln(income, -100)])["event_id"]
    later = journal(
        db,
        owner,
        DAY,
        [ln(second, 100), ln(income, -100)],
        corrects_id=original,
        management=[allocation(owner, income, 100)],
    )["event_id"]
    for bank_id in (bank, second):
        part = reports.overview(db, START, END, bank_id=bank_id)
        assert part["income_cents"] == 0
        assert part["bank_scope"]["ambiguous_event_ids"] == [later]


def test_physical_bank_movement_excludes_virtual_basis_entries(portfolio):
    db, owner, bank, _, income = portfolio
    prop = run(db, "create_property", code="P", name="Site")["property_id"]
    journal(
        db,
        owner,
        DAY,
        [
            ln(bank, 12000, property_id=prop, cash_flow="operating"),
            ln(income, -12000, property_id=prop),
        ],
        adjustments=[
            dict(
                date=DAY,
                entity_id=owner,
                reason="Virtual basis example",
                lines=[
                    ln(bank, -12000, property_id=prop, cash_flow="operating"),
                    ln(income, 12000, property_id=prop),
                ],
            )
        ],
    )
    for basis in ("accrual", "modified_cash_bank_posting"):
        part = summary(db, START, END, basis=basis, property_id=prop)
        assert part["totals"]["bank_movement_cents"] == 12000
        assert part["totals"]["net_income_cents"] == (
            12000 if basis == "accrual" else 0
        )
        report = reports.statements(db, START, END, property_id=prop, basis=basis)
        assert any("virtual basis adjustment" in t for t in report["limitations"]) == (
            basis == "modified_cash_bank_posting"
        )


@pytest.mark.parametrize(
    "visible", [{"fixed_asset", "bank"}, {"debt"}, {"bank"}, {"fixed_asset", "debt"}]
)
def test_mixed_financing_is_identified_on_the_full_event_but_scoped_to_the_property(
    portfolio, visible
):
    db, owner, bank, *_ = portfolio
    prop = run(db, "create_property", code="P", name="Site")["property_id"]
    fixed = account(db, owner, "asset details", "asset", "fixed_asset")
    debt = account(db, owner, "debt details", "liability", "debt")
    event = journal(
        db,
        owner,
        DAY,
        [
            ln(fixed, 99000, property_id=prop if "fixed_asset" in visible else None),
            ln(
                bank,
                -19000,
                property_id=prop if "bank" in visible else None,
                cash_flow="investing",
            ),
            ln(debt, -80000, property_id=prop if "debt" in visible else None),
        ],
    )["event_id"]
    report = compile_pack(db, START, END, property_id=prop, for_export=True)
    assert report["current"]["mixed_financing_events"] == 1
    assert report["current"]["noncash_events"] == 0
    assert any(
        "outside this scope" in note for note in report["current"]["limitations"]
    )
    lines = report["sections"]["mixed_financing"]
    assert {row["role"] for row in lines} == visible
    assert {row["event_id"] for row in lines} == {event}
    assert all(row["property_id"] == prop for row in lines)
    assert report["current"]["totals"]["cash_flows"]["investing_cents"] == (
        -19000 if "bank" in visible else 0
    )
    if "debt" not in visible:
        assert "debt details" not in csv_bytes(report).decode("utf-8-sig")


def test_source_ids_follow_only_the_effective_scope_and_cash_classification(portfolio):
    db, owner, bank, expense, income = portfolio
    prop = run(db, "create_property", code="P", name="Site")["property_id"]
    original = journal(db, owner, DAY, [ln(bank, 200), ln(income, -200)])["event_id"]
    bankline = next(
        r["line_id"]
        for r in reports.ledger(db, END, account_id=bank)
        if r["event_id"] == original
    )
    changes = []
    for day in (4, 5, 6):
        changes.append(
            journal(
                db, owner, f"2026-02-{day:02d}", [ln(expense, 100), ln(income, -100)]
            )["event_id"]
        )
    db.add(
        m.LineAllocation(
            line_id=bankline,
            event_id=changes[0],
            date=date(2026, 2, 4),
            components=[
                dict(property_id=prop, amount_cents=200, cash_flow="operating")
            ],
            evidence="Synthetic",
        )
    )
    for index in (1, 2):
        db.add(
            m.CashClassification(
                line_id=bankline,
                event_id=changes[index],
                date=date(2026, 2, 4 + index),
                cash_flow="investing",
                reason="Synthetic",
            )
        )
    db.flush()
    for day, expected in [
        (3, []),
        (4, [original, changes[0]]),
        (5, [original, changes[0], changes[1]]),
        (6, [original, changes[0], changes[2]]),
    ]:
        report = reports.statements(db, START, date(2026, 2, day), property_id=prop)
        assert report["source_event_ids"] == expected


def test_bank_breakdown_reconciles_before_bank_filter_without_guessing_source_links(
    portfolio, client
):
    db, owner, bank, expense, income = portfolio
    prop = run(db, "create_property", code="P", name="Site")["property_id"]
    second = account(db, owner, "second", "asset", "bank")
    card = account(db, owner, "card", "liability", "credit_card")
    cash = account(db, owner, "equivalent", "asset", "cash_equivalent")
    clearing = account(db, owner, "clearing", "asset", "asset")
    # A real physical entry is not enough to link an unrelated allocation
    # merely mentioning that observation and account in free-form metadata.
    obs = bank_rows(db, bank, [dict(date=DAY, amount_cents=200)])[0]
    original = run(
        db,
        "post_bank",
        observation_id=obs,
        offset_account_id=income,
        property_id=prop,
        rationale="Receipt",
    )
    for source, amount in [(second, 100), (cash, 50), (card, -450), (clearing, 200)]:
        target = income if amount > 0 else expense
        journal(
            db,
            owner,
            DAY,
            [
                ln(source, amount, property_id=prop),
                ln(target, -amount, property_id=prop),
            ],
            management=[dict(allocation(owner, target, amount), property_id=prop)],
            source={
                "observation_id": obs,
                "bank_id": bank,
                "source_event_ids": [original["event_id"]],
            },
        )
    journal(
        db,
        owner,
        DAY,
        [ln(bank, 999), ln(income, -999)],
        management=[allocation(owner, income, 999)],
    )
    params = dict(start=START, end=END, entity_id=owner, property_id=prop)
    whole = reports.overview(db, **params)
    assert whole["bank_scope"] is None
    for source, selected in [(bank, 200), (second, 100)]:
        out = client.get("/api/portfolio/overview", params=dict(params, bank_id=source))
        assert out.status_code == 200, out.text
        part = out.json()
        assert "1 allocation lacks a supported settlement account link" in part["note"]
        scope = part["bank_scope"]
        assert scope["selected_net_cents"] == part["income_cents"] == selected
        before = scope["before_bank_filter"]
        assert "before filtering by bank" in before["scope"]
        assert before["allocation_count"] == 5
        assert (
            before["net_cents"] == whole["income_cents"] - whole["expense_cents"] == 100
        )
        assert before["by_source"] == {
            "bank": {"allocation_count": 2, "net_cents": 300},
            "credit_card": {"allocation_count": 1, "net_cents": -450},
            "cash_equivalent": {"allocation_count": 1, "net_cents": 50},
            "ambiguous": {"allocation_count": 0, "net_cents": 0},
            "unlinked": {"allocation_count": 1, "net_cents": 200},
        }
