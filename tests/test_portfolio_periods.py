"""Native, one-cutoff period columns and reviewed private exports."""

import asyncio
import csv
from datetime import date
from hashlib import sha256
from pathlib import Path
from typing import get_args

from pypdf import PdfReader
import pytest

from app.portfolio import mcp_server, models as m, payees, reports
from app.portfolio.periods import boundaries, PropertyMetric, PayeeMetric
from app.portfolio.property_summary import summary
from app.portfolio.service import Problem
from tests.test_balancedbooks_portfolio import (
    portfolio as _portfolio,
    bank_rows,
    run,
    journal,
    ln,
)
from tests.test_portfolio_payees import assign, create
from tests.test_portfolio_property_summary import _entries
from tests.test_portfolio_report_reads import _queries

portfolio = _portfolio
JAN, FEB, MAR = date(2026, 1, 1), date(2026, 2, 1), date(2026, 3, 18)


@pytest.mark.parametrize(
    "period, end_dates",
    [
        ("day", ["2024-02-28", "2024-02-29", "2024-03-01"]),
        ("week", ["2024-03-01"]),
        ("month", ["2024-02-29", "2024-03-01"]),
        ("quarter", ["2024-03-01"]),
        ("year", ["2024-03-01"]),
    ],
)
def test_boundaries_clip_first_last_and_date_max(period, end_dates):
    periods = boundaries(date(2024, 2, 28), date(2024, 3, 1), period)
    assert (
        periods[0]["start"] == "2024-02-28" and [p["end"] for p in periods] == end_dates
    )
    assert boundaries(date.max, date.max, period) == [
        dict(start="9999-12-31", end="9999-12-31")
    ]


def test_annual_quarter_week_and_bounds():
    assert [p["start"] for p in boundaries(date(2025, 12, 28), JAN, "week")] == [
        "2025-12-28",
        "2025-12-29",
    ]
    assert [p["start"] for p in boundaries(MAR, date(2026, 7, 1), "quarter")] == [
        "2026-03-18",
        "2026-04-01",
        "2026-07-01",
    ]
    assert len(boundaries(date(2024, 1, 1), date(2024, 12, 31), "day")) == 366
    with pytest.raises(Problem, match="366"):
        boundaries(date(2024, 1, 1), date(2025, 1, 1), "day")


@pytest.mark.parametrize("metric", get_args(PropertyMetric))
@pytest.mark.parametrize("basis", ["accrual", "modified_cash_bank_posting"])
def test_columns_control_to_group_and_full_range(portfolio, metric, basis):
    _entries(portfolio)
    db = portfolio[0]
    base = summary(db, JAN, MAR, basis=basis)
    assert "periods" not in base
    options = dict(basis=basis, period="month", metric=metric, view="property_entity")
    with _queries(db) as sql:
        report = summary(db, JAN, MAR, **options)
    assert sum("transaction_lines.id AS line_id" in q for q in sql) == 1
    assert base["totals"] == report["totals"]
    assert report["period_totals"] == [
        sum(row["period_values"][i] for row in report["rows"]) for i in range(3)
    ]
    for row in report["rows"]:
        values = row["period_values"]
        whole = {
            "sum": sum(values),
            "first_opening": values[0],
            "last_ending": values[-1],
        }
        assert row[metric] == whole[report["aggregation"]]
    controls = {
        "deposit_opening_cents": [0, 1234, 1000],
        "deposit_change_cents": [1234, -234, 0],
        "deposit_ending_cents": [1234, 1000, 1000],
        "last_month_rent_ending_cents": [0, 1400, 1400],
        "bank_management_net_cents": [0, 6664, 0],
        "income_cents": [0, 8045, 0],
        "expense_cents": [0, 1226 if basis == "accrual" else 426, 0],
    }
    if metric in controls:
        assert report["period_totals"] == controls[metric]
    part = summary(db, JAN, MAR, **options, limit=1)
    assert part["period_totals"] == report["period_totals"] and part["next_offset"] == 1
    assert (
        summary(
            db, JAN, MAR, **options, offset=1, expected_book_digest=part["book_digest"]
        )["rows"]
        == report["rows"][1:]
    )


def test_column_uses_report_cutoff_not_an_independent_earlier_cutoff(portfolio):
    db, _, bank, *_ = portfolio
    pid = _entries(portfolio)
    end = date(2026, 1, 31)
    orig = next(r for r in reports.ledger(db, end, account_id=bank) if not r["opening"])
    db.add(
        m.LineAllocation(
            line_id=orig["line_id"],
            event_id=orig["event_id"],
            date=FEB,
            components=[
                {"property_id": pid, "cash_flow": "operating", "amount_cents": 1200},
                {"property_id": None, "cash_flow": "operating", "amount_cents": 34},
            ],
            evidence="Reassigned in February",
        )
    )
    db.flush()
    args = dict(property_id=pid, period="month", metric="bank_movement_cents")
    assert summary(db, JAN, end, **args)["period_totals"] == [1234]
    assert summary(db, JAN, MAR, **args)["period_totals"] == [1200, 8490 - 234 + 955, 0]


@pytest.mark.parametrize("metric", get_args(PayeeMetric))
def test_payee_columns_by_holder_and_identity(portfolio, metric):
    db, owner, bank, *_ = portfolio
    ids = bank_rows(
        db,
        bank,
        [
            dict(date=day, amount_cents=amount, description="Same")
            for day, amount in [
                ("2026-01-10", -201),
                ("2026-02-19", 35),
                ("2026-02-19", -44),
            ]
        ],
    )
    pid = create(db)
    for oid in ids[:2]:
        run(db, "assign_payee", **assign(db, oid, pid))

    def read(**kw):
        return payees.summary(
            db,
            owner,
            bank,
            JAN,
            MAR,
            None,
            0,
            1,
            None,
            period="month",
            metric=metric,
            **kw
        )

    report = read()
    assert report["group_count"] == 2 and report["next_offset"] == 1
    assert report["totals"] == dict(
        incoming_cents=35, outgoing_cents=245, observations=3
    )
    assert (
        report["period_totals"]
        == {
            "incoming_cents": [0, 35, 0],
            "outgoing_cents": [201, 44, 0],
            "observations": [1, 2, 0],
        }[metric]
    )
    known = read(payee_id=pid)
    assert known["group_count"] == 1
    assert known["period_totals"] == known["groups"][0]["period_values"]
    assert known["totals"]["outgoing_cents"] == 201
    assert not read(payee_id=99999)["group_count"]


def test_mcp_period_exports_and_stale_guards(client, portfolio, monkeypatch, tmp_path):
    db, owner, bank, expense, _ = portfolio
    pid = _entries(portfolio)
    db.get(m.Property, pid).name = "=Site & café"
    db.flush()
    monkeypatch.setenv("SLOWBOOKS_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SLOWBOOKS_DESKTOP", "1")

    async def request(method, path, params):
        response = client.request(method, "/api/portfolio" + path, params=params)
        assert response.status_code == 200, response.text
        return response.json()

    monkeypatch.setattr(mcp_server, "request", request)
    args = dict(
        start="2026-01-01", end="2026-12-31", period="month", metric="net_income_cents"
    )
    report = asyncio.run(mcp_server.property_summary(**args, limit=1))
    assert report["period_totals"][1] == 6819
    assert (
        asyncio.run(
            mcp_server.payee_summary(
                start=args["start"], end=args["end"], period="quarter", payee_id=123
            )
        )["period_totals"]
        == [0] * 4
    )
    args.update(expected_book_digest=report["book_digest"])
    for fmt in ("csv", "pdf"):
        result = asyncio.run(
            mcp_server.export_property_summary(**args, file_format=fmt)
        )
        path = Path(result["path"])
        assert result["sha256"] == sha256(path.read_bytes()).hexdigest()
        assert not path.stat().st_mode & 0o077
        assert result["row_count"] == 2 and path.parent == tmp_path / "Exports"
        if fmt == "csv":
            with path.open() as stream:
                rows = list(csv.DictReader(stream))
            assert len(rows) == 3 and rows[0]["property_name"] == "'=Site & café"
            assert rows[-1]["whole_range_cents"] == "6819"
            assert rows[-1]["2026-02-01/2026-02-28"] == "6819"
        else:
            pages = PdfReader(path).pages
            assert len(pages) == 3
            assert all(
                "68.19" in p.extract_text() and "PROVISIONAL" in p.extract_text()
                for p in pages
            )
    journal(db, owner, "2026-01-10", [ln(bank, -11), ln(expense, 11)])
    assert (
        client.post(
            "/api/portfolio/property-summary/export",
            params=dict(**args, file_format="pdf"),
        ).status_code
        == 409
    )
    assert len(list((tmp_path / "Exports").iterdir())) == 2


def test_invalid_ranges_and_metric_do_not_broaden_reports(client, portfolio):
    db = portfolio[0]
    with pytest.raises(Problem, match="period"):
        summary(db, JAN, MAR, metric="net_income_cents")
    with pytest.raises(Problem, match="dates"):
        payees.summary(db, None, None, JAN, None, None, 0, 50, None, period="month")
    for name in ("property-summary", "payee-summary"):
        assert (
            client.get(
                "/api/portfolio/" + name, params=dict(start=JAN, end=FEB, period="hour")
            ).status_code
            == 422
        )
        assert (
            client.get(
                "/api/portfolio/" + name,
                params=dict(start=JAN, end=FEB, period="day", metric="wrong"),
            ).status_code
            == 422
        )
