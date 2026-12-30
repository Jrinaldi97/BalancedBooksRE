"""Clipped calendar periods and sparse, integer-only BBRE report columns."""

from bisect import bisect_left
from calendar import monthrange
from collections import Counter, defaultdict
from datetime import date, timedelta
from typing import Literal


def _refuse(code, message):
    from app.portfolio.service import fail

    fail(code, message)


Period = Literal["day", "week", "month", "quarter", "year"]
PropertyMetric = Literal[
    "income_cents",
    "expense_cents",
    "cost_of_goods_sold_cents",
    "net_income_cents",
    "bank_management_income_cents",
    "bank_management_expense_cents",
    "bank_management_other_cents",
    "bank_management_net_cents",
    "bank_movement_cents",
    "deposit_opening_cents",
    "deposit_change_cents",
    "deposit_ending_cents",
    "last_month_rent_opening_cents",
    "last_month_rent_change_cents",
    "last_month_rent_ending_cents",
]
PayeeMetric = Literal["outgoing_cents", "incoming_cents", "observations"]
MAX_PERIODS = 366


def boundaries(start, end, period):
    if not start or not end or start > end:
        _refuse("date_range", "Period columns need both inclusive dates in order")
    result = []
    day = start
    while True:
        if len(result) >= MAX_PERIODS:
            _refuse("period_limit", "Use at most 366 columns or choose a wider period")
        if period == "day":
            last = day
        elif period == "week":
            last = day + timedelta(days=min(6 - day.weekday(), (end - day).days))
        elif period in ("month", "quarter", "year"):
            width = {"month": 1, "quarter": 3, "year": 12}[period]
            month = ((day.month - 1) // width + 1) * width
            last = min(end, date(day.year, month, monthrange(day.year, month)[1]))
        else:
            _refuse("period", "Choose day, week, month, quarter or year")
        result.append(dict(start=day.isoformat(), end=last.isoformat()))
        if last == end:
            return result
        day = last + timedelta(days=1)


class Columns:
    """Track a single selected metric alongside the regular whole-range figures.

    Use sparse changes for groups outside the requested page. Opening and closing
    liabilities are snapshots: only changes inside the report can be summed.
    """

    def __init__(self, start, end, period, metric, allowed):
        if metric not in allowed:
            _refuse("metric", "Choose a supported period measure")
        self.period = period
        self.metric = metric
        self.periods = boundaries(start, end, period)
        self.ends = [p["end"] for p in self.periods]
        self.changes = defaultdict(Counter)
        self.total = Counter()
        self.flow = metric.replace("_opening_", "_change_").replace(
            "_ending_", "_change_"
        )
        self.opening = self.flow.replace("_change_", "_opening_")
        self.position = self.flow != metric

    def add(self, key, iso_day, field, value):
        if field != self.flow or not value:
            return
        index = bisect_left(self.ends, iso_day)
        self.changes[key][index] += value
        self.total[index] += value

    def values(self, row, key=None):
        changes = self.total if key is None else self.changes.get(key, {})
        running = row[self.opening] if self.position else 0
        values = []
        for i in range(len(self.ends)):
            before = running
            change = changes.get(i, 0)
            running += change
            if self.position:
                values.append(before if self.metric == self.opening else running)
            else:
                values.append(change)
        control = running
        if self.position and self.metric == self.opening:
            control = values[0]
        if control != row[self.metric]:
            _refuse("period_control", "Period columns differ from the full report")
        return values

    def metadata(self, totals):
        return dict(
            period=self.period,
            metric=self.metric,
            periods=self.periods,
            period_totals=self.values(totals),
            aggregation=(
                "first_opening"
                if self.position and self.metric == self.opening
                else "last_ending" if self.position else "sum"
            ),
            period_scope="Inclusive calendar periods, Monday weeks, clipped to the range. Columns partition the full report at its end cutoff. Zeros do not prove coverage.",
        )

    def page_size(self, limit):
        return min(limit, 3600 // len(self.ends))
