"""Posting dates, whole months and register reconciliation (#1588, #1802, #1803)."""

from datetime import date
from decimal import Decimal

import pytest

from app.models.transactions import Transaction
from app.services.accounting import create_journal_entry, reversing_lines
from app.services.fixed_assets import _full_months_between, _months_after
from tests.test_fixed_asset_acquisition import _register, equipment_type as _equipment

equipment_type = _equipment


def _run(client, day):
    r = client.post("/api/fixed-assets/run-depreciation", json={"run_date": day})
    assert r.status_code == 200, r.text
    return Decimal(str(r.json()["total"]))


def _report(client):
    r = client.get("/api/fixed-assets/reports/reconciliation")
    assert r.status_code == 200, r.text
    return r.json()["gl_reconciliation"]


def _dispose(client, aid, bank, day):
    return client.post(
        f"/api/fixed-assets/{aid}/dispose",
        json={"disposal_date": day, "proceeds": 9000, "deposit_account_id": bank},
    )


def test_uneven_runs_keep_days_cents_and_ledger_dates(
    client, db_session, seed_accounts, equipment_type
):
    bank = seed_accounts["1000"].id
    asset = _register(
        client,
        equipment_type,
        {"method": "paid_from", "account_id": bank},
        purchase_date="2026-01-01",
    ).json()
    # (12,000 - 2,000) / 60 = 166.666... per month.
    assert _run(client, "2026-02-28") == Decimal("166.67")
    assert _run(client, "2026-03-31") == Decimal("166.66")
    assert _run(client, "2026-04-15") == Decimal("166.67")
    assert _run(client, "2026-04-15") == 0
    gl = _report(client)
    assert gl["register_last_depreciation_date"] == "2026-04-01"
    assert gl["gl_cutoff_date"] == "2026-04-15"
    assert gl["gl_total_book_value"] == 11500
    assert gl["nbv_variance"] == gl["cost_variance"] == gl["accum_variance"] == 0
    cost, accum = gl["accounts"]
    assert cost["register_amount"] == cost["gl_balance"] == 12000
    assert accum["gl_at_last_depr"] == accum["gl_balance"] == 500
    assert accum["variance"] == 0

    for day, message in [
        ("2025-12-30", "purchase on 2026-01-01"),
        ("2026-04-14", "entry is dated 2026-04-15"),
    ]:
        r = _dispose(client, asset["id"], bank, day)
        assert r.status_code == 400 and message in r.json()["detail"]
        assert (
            not db_session.query(Transaction)
            .filter_by(source_type="asset_disposal")
            .count()
        )
        assert _report(client) == gl
    assert (
        _dispose(client, asset["id"], bank, "2026-04-15").json()["gain_loss"] == -2500
    )
    disposed = _report(client)
    assert disposed["nbv_variance"] == disposed["gl_total_book_value"] == 0


@pytest.mark.parametrize("opening", [False, True])
def test_a_short_february_preserves_the_original_anniversary(
    client, equipment_type, opening
):
    if opening:
        acq = {
            "method": "opening_balance",
            "as_of": "2026-01-31",
            "accumulated_depreciation": 500,
        }
    else:
        acq = None
    result = _register(
        client,
        equipment_type,
        acq,
        purchase_date="2023-05-10" if opening else "2026-01-31",
        salvage_value=0,
    )
    assert result.status_code == 201, result.text
    assert _run(client, "2026-02-28") == 0
    assert _run(client, "2026-03-30") == 200
    assert _run(client, "2026-03-31") == 200
    assert _run(client, "2026-04-01") == 0
    assert _report(client)["register_last_depreciation_date"] == "2026-03-31"


def test_month_boundary_is_the_first_day_counted_including_leap_years():
    for start in (date(2027, 12, 30), date(2028, 1, 31), date(2028, 2, 29)):
        for months in range(1, 61):
            through = _months_after(start, months)
            before = date.fromordinal(through.toordinal() - 1)
            assert _full_months_between(start, through) == months
            assert _full_months_between(start, before) == months - 1


def test_opening_and_voided_dates_are_distinguished(
    client, db_session, seed_accounts, equipment_type
):
    bank = seed_accounts["1000"].id
    asset = _register(
        client,
        equipment_type,
        {
            "method": "opening_balance",
            "as_of": "2026-04-01",
            "accumulated_depreciation": 500,
        },
        purchase_date="2025-05-10",
    ).json()
    txn = create_journal_entry(
        db_session,
        date(2026, 8, 15),
        "Reversed depreciation",
        [
            {"account_id": seed_accounts["6810"].id, "debit": 50},
            {"account_id": seed_accounts["1510"].id, "credit": 50},
        ],
        source_type="depreciation",
        source_id=asset["id"],
    )
    create_journal_entry(
        db_session,
        txn.date,
        "Mirror",
        reversing_lines(txn.lines),
        source_type="manual_void",
        source_id=txn.id,
    )
    db_session.commit()
    assert _report(client)["gl_cutoff_date"] == "2026-04-01"
    refused = _dispose(client, asset["id"], bank, "2026-03-31")
    assert refused.status_code == 400
    assert "through 2026-04-01" in refused.json()["detail"]
    assert _dispose(client, asset["id"], bank, "2026-04-01").status_code == 200


def test_shared_accounts_once_and_incomplete_mappings_disclosed(
    client, seed_accounts, equipment_type
):
    paid = {"method": "paid_from", "account_id": seed_accounts["1000"].id}
    assert _register(client, equipment_type, paid).status_code == 201
    assert _run(client, "2026-03-31") == Decimal("333.33")
    shared = client.post(
        "/api/fixed-assets/types",
        json={
            "name": "Other machines",
            "asset_account_id": equipment_type["asset_account_id"],
            "accumulated_depreciation_account_id": equipment_type[
                "accumulated_depreciation_account_id"
            ],
            "depreciation_expense_account_id": equipment_type[
                "depreciation_expense_account_id"
            ],
            "effective_life_years": 7,
        },
    ).json()
    assert (
        _register(
            client,
            shared,
            paid,
            purchase_price="1000.01",
            salvage_value=0,
            purchase_date="2026-04-01",
        ).status_code
        == 201
    )
    # A registered purchase with no posting produces a real discrepancy.
    assert (
        _register(
            client,
            shared,
            purchase_price="0.09",
            salvage_value=0,
            purchase_date="2026-04-02",
        ).status_code
        == 201
    )
    gl = _report(client)
    assert gl["mapping_issues"] == []
    cost, accum = gl["accounts"]
    assert cost["gl_at_last_depr"] == 12000
    assert cost["gl_balance"] == 13000.01 and cost["register_amount"] == 13000.1
    assert cost["variance"] == gl["nbv_variance"] == -0.09
    assert accum["variance"] == 0
    for account in [None, shared["accumulated_depreciation_account_id"]]:
        changed = client.put(
            f"/api/fixed-assets/types/{shared['id']}",
            json={"asset_account_id": account},
        )
        assert changed.status_code == 200, changed.text
        incomplete = _report(client)
        assert incomplete["mapping_issues"]
        assert incomplete["nbv_variance"] is None
