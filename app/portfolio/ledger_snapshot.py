"""Ephemeral immutable ledger inputs shared by exact dated projections."""

from collections import defaultdict
from copy import deepcopy
from functools import cached_property
from sqlalchemy import select
from app.models.accounts import Account
from app.models.transactions import Transaction, TransactionLine
from app.portfolio import models as m
from app.portfolio.service import cents, get


def _latest(history, through):
    for revision in reversed(history):
        if revision[0] <= through:
            return revision
    return None


class LedgerSnapshot:
    """Load one bounded scope once; never cache this packet beyond its request.

    All classification/allocation revisions through the maximum cutoff are kept,
    so earlier cutoffs do not accidentally inherit a later effective revision.
    Returned row dictionaries are independent of these retained inputs.
    Revision reads stream only financial projection fields, excluding evidence
    prose and ORM instances; retained history is still complete for each scope.
    """

    def __init__(
        self,
        db,
        through,
        *,
        event_ids=None,
        entity_ids=None,
        account_id=None,
        candidate_property_id=None,
        adjustments=True,
    ):
        query = (
            db.query(
                TransactionLine.id.label("line_id"),
                TransactionLine.debit,
                TransactionLine.credit,
                Transaction.date,
                Transaction.source_type,
                m.JournalScope.event_id,
                m.JournalScope.entity_id,
                m.LineScope.unit_id,
                m.LineScope.property_id,
                m.LineScope.fund_id,
                m.LineScope.counterparty_id,
                m.LineScope.item,
                m.LineScope.cash_flow,
                m.AccountScope.role,
                Account.id.label("account_id"),
                Account.name,
                Account.account_type,
            )
            .select_from(TransactionLine)
            .join(Transaction, Transaction.id == TransactionLine.transaction_id)
            .join(m.JournalScope, m.JournalScope.transaction_id == Transaction.id)
            .join(m.LineScope, m.LineScope.line_id == TransactionLine.id)
            .join(
                m.AccountScope, m.AccountScope.account_id == TransactionLine.account_id
            )
            .join(Account, Account.id == TransactionLine.account_id)
            .filter(Transaction.date <= through)
        )
        if event_ids is not None:
            query = query.filter(m.JournalScope.event_id.in_(event_ids))
        if entity_ids:
            query = query.filter(m.JournalScope.entity_id.in_(entity_ids))
        if account_id:
            query = query.filter(Account.id == account_id)
        if candidate_property_id is not None:
            # Never filter by the original dimension alone. An allocation can
            # move a line into or out of the property, even multiple times.
            # project() still checks each final component at its own cutoff.
            initial = select(m.LineScope.line_id).where(
                m.LineScope.property_id == candidate_property_id
            )
            revised = select(m.LineAllocation.line_id).where(
                m.LineAllocation.date <= through
            )
            query = query.filter(TransactionLine.id.in_(initial.union_all(revised)))
        scoped_lines = query.with_entities(TransactionLine.id)
        self.classifications = defaultdict(list)
        for row in (
            db.query(
                m.CashClassification.line_id,
                m.CashClassification.date,
                m.CashClassification.event_id,
                m.CashClassification.cash_flow,
            )
            .filter(
                m.CashClassification.date <= through,
                m.CashClassification.line_id.in_(scoped_lines),
            )
            .order_by(m.CashClassification.date, m.CashClassification.id)
            .yield_per(256)
        ):
            self.classifications[row.line_id].append(
                (row.date, row.event_id, row.cash_flow)
            )
        self.allocations = defaultdict(list)
        for row in (
            db.query(
                m.LineAllocation.line_id,
                m.LineAllocation.date,
                m.LineAllocation.event_id,
                m.LineAllocation.components,
            )
            .filter(
                m.LineAllocation.date <= through,
                m.LineAllocation.line_id.in_(scoped_lines),
            )
            .order_by(m.LineAllocation.date, m.LineAllocation.id)
            .yield_per(256)
        ):
            self.allocations[row.line_id].append(
                # Scalar JSON projection decodes a fresh value, independent of
                # the ORM identity map. Retain it without a second full copy.
                (row.date, row.event_id, row.components)
            )
        self.rows = []
        # Unpack the fixed projection once per row. SQLAlchemy named
        # access for every dimension dominates large statement scans.
        for (
            line_id,
            debit,
            credit,
            date,
            source_type,
            event_id,
            entity_id,
            unit_id,
            property_id,
            fund_id,
            counterparty_id,
            item,
            cash_flow,
            role,
            posted_account_id,
            name,
            account_type,
        ) in query.order_by(
            Transaction.date, Transaction.id, TransactionLine.id
        ).yield_per(
            256
        ):
            self.rows.append(
                {
                    "line_id": line_id,
                    "classification_event_id": event_id,
                    "event_id": event_id,
                    "entity_id": entity_id,
                    "date": date.isoformat(),
                    "account_id": posted_account_id,
                    "name": name,
                    "type": account_type.value,
                    "role": role,
                    "cash_flow": cash_flow,
                    "debit_cents": cents(debit),
                    "credit_cents": cents(credit),
                    "unit_id": unit_id,
                    "property_id": property_id,
                    "fund_id": fund_id,
                    "counterparty_id": counterparty_id,
                    "item": item,
                    "opening": source_type == "re_opening",
                    "virtual": False,
                }
            )
        self.adjustments = []
        if adjustments:
            query = db.query(m.BasisAdjustment).filter(
                m.BasisAdjustment.date <= through
            )
            if event_ids is not None:
                query = query.filter(m.BasisAdjustment.event_id.in_(event_ids))
            if entity_ids:
                query = query.filter(m.BasisAdjustment.entity_id.in_(entity_ids))
            selected = list(query)
            account_ids = {
                ln["account_id"]
                for adjustment in selected
                for ln in adjustment.lines
                if not account_id or ln["account_id"] == account_id
            }
            accounts = (
                {
                    a.id: (a.name, a.account_type.value, scope.role)
                    for a, scope in db.query(Account, m.AccountScope)
                    .join(m.AccountScope, m.AccountScope.account_id == Account.id)
                    .filter(Account.id.in_(account_ids))
                }
                if account_ids
                else {}
            )
            for adjustment in selected:
                for ln in adjustment.lines:
                    if account_id and ln["account_id"] != account_id:
                        continue
                    if ln["account_id"] not in accounts:
                        # Preserve the existing explicit missing-account behavior.
                        get(db, Account, ln["account_id"])
                        get(db, m.AccountScope, ln["account_id"])
                    name, kind, role = accounts[ln["account_id"]]
                    self.adjustments.append(
                        {
                            **deepcopy(ln),
                            "line_id": None,
                            "event_id": adjustment.event_id,
                            "entity_id": adjustment.entity_id,
                            "date": adjustment.date.isoformat(),
                            "name": name,
                            "type": kind,
                            "role": role,
                            "opening": False,
                            "virtual": True,
                            "reason": adjustment.reason,
                        }
                    )

    @cached_property
    def rows_by_event(self):
        # Broad statement and fund queries never select an event subset.
        # Build this secondary index only on demand for lineage packets.
        index = defaultdict(list)
        for ordinal, row in enumerate(self.rows):
            index[row["event_id"]].append((ordinal, row))
        return index

    def project_bases(self, through, *, event_ids=None):
        accrual = self.project(through, event_ids=event_ids)
        selected = set(event_ids) if event_ids is not None else None
        cutoff = through.isoformat()
        adjustments = [
            dict(row)
            for row in self.adjustments
            if row["date"] <= cutoff
            and (selected is None or row["event_id"] in selected)
        ]
        return {
            "accrual": accrual,
            "modified_cash_bank_posting": [dict(row) for row in accrual] + adjustments,
        }

    def project(self, through, *, event_ids=None, property_id=None, basis="accrual"):
        selected = set(event_ids) if event_ids is not None else None
        cutoff = through.isoformat()
        result = []
        originals = (
            self.rows
            if selected is None
            else [
                row
                for _, row in sorted(
                    pair
                    for ident in selected
                    for pair in self.rows_by_event.get(ident, ())
                )
            ]
        )
        for original in originals:
            if original["date"] > cutoff or (
                selected is not None and original["event_id"] not in selected
            ):
                continue
            # Avoid creating empty history lists for every unmodified line.
            # Each source list is ordered by effective date, then revision ID.
            line_id = original["line_id"]
            allocations = self.allocations.get(line_id)
            allocation = _latest(allocations, through) if allocations else None
            if (
                not allocation
                and property_id is not None
                and original["property_id"] != property_id
            ):
                continue
            row = dict(original)
            classifications = self.classifications.get(line_id)
            classification = (
                _latest(classifications, through) if classifications else None
            )
            if classification:
                row.update(
                    classification_event_id=classification[1],
                    cash_flow=classification[2],
                )
            if allocation:
                later_classification = (
                    classification and classification[:2] > allocation[:2]
                )
                components = [
                    {
                        **row,
                        **{k: v for k, v in component.items() if k != "amount_cents"},
                        "debit_cents": max(component["amount_cents"], 0),
                        "credit_cents": max(-component["amount_cents"], 0),
                        "allocation_event_id": allocation[1],
                        "cash_flow": (
                            classification[2]
                            if later_classification
                            else component.get("cash_flow")
                        ),
                        "classification_event_id": (
                            classification[1] if later_classification else allocation[1]
                        ),
                    }
                    for component in allocation[2]
                ]
            else:
                result.append(row)
                continue
            result.extend(
                component
                for component in components
                if property_id is None or component.get("property_id") == property_id
            )
        if basis == "modified_cash_bank_posting":
            result.extend(
                dict(row)
                for row in self.adjustments
                if row["date"] <= cutoff
                and (selected is None or row["event_id"] in selected)
                and (not property_id or row.get("property_id") == property_id)
            )
        return result
