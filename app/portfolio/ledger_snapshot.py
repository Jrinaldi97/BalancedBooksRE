"""Ephemeral immutable ledger inputs shared by exact dated projections."""

from collections import defaultdict
from functools import cached_property
from sqlalchemy import and_, or_, select
from app.models.accounts import Account, AccountType
from app.models.transactions import Transaction, TransactionLine
from app.portfolio import models as m
from app.portfolio.service import cents


def _latest(history, through):
    for revision in reversed(history):
        if revision[0] <= through:
            return revision
    return None


class _LedgerRead:
    """A one-shot financial projection. Streaming callers need no second copy."""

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
        property_start=None,
        overview=None,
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
        if overview and candidate_property_id is None and not account_id:
            # A property filter needs every effective event to scope reviews,
            # including events with no bank or intercompany line.
            roles = (
                ("bank",) if overview == "compact" else ("bank", "due_from", "due_to")
            )
            query = query.filter(
                TransactionLine.account_id.in_(
                    select(m.AccountScope.account_id).where(
                        m.AccountScope.role.in_(roles)
                    )
                )
            )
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
        if property_start is not None:
            # Only these two liabilities carry opening balances into property
            # summaries. Keep every dated replacement for final attribution.
            carried = m.AccountScope.role.in_(("deposit", "last_month_rent"))
            if candidate_property_id is None and not entity_ids:
                # An OR between account role and journal date otherwise reads
                # every historical entry. Let each branch use its own index.
                balances = select(TransactionLine.id).where(
                    TransactionLine.account_id.in_(
                        select(m.AccountScope.account_id).where(carried)
                    )
                )
                period = select(TransactionLine.id).where(
                    TransactionLine.transaction_id.in_(
                        select(Transaction.id).where(
                            Transaction.date.between(property_start, through)
                        )
                    )
                )
                query = query.filter(TransactionLine.id.in_(balances.union_all(period)))
            query = query.filter(
                or_(
                    carried,
                    and_(
                        Transaction.date >= property_start,
                        or_(
                            m.AccountScope.role == "bank",
                            Account.account_type.in_(
                                (
                                    AccountType.INCOME,
                                    AccountType.EXPENSE,
                                    AccountType.COGS,
                                )
                            ),
                        ),
                    ),
                )
            )
        scoped_lines = query.with_entities(TransactionLine.id)

        def revision_scope(model):
            # For a whole ledger, start with the sparse revision table and
            # probe the referenced line. Building the full list of qualifying
            # journal lines twice is much more costly. Keep indexed lookups
            # from the opposite direction for narrow reads.
            if (
                event_ids is not None
                or account_id
                or candidate_property_id is not None
                or (entity_ids and len(entity_ids) == 1)
            ):
                return model.line_id.in_(scoped_lines)
            return (
                scoped_lines.filter(TransactionLine.id == model.line_id)
                .correlate(model)
                .exists()
            )

        self.classifications = defaultdict(list)
        # Neither summary consumes the cash-flow section of a bank entry.
        if property_start is None and not overview:
            for line_id, day, event_id, cash_flow in (
                db.query(
                    m.CashClassification.line_id,
                    m.CashClassification.date,
                    m.CashClassification.event_id,
                    m.CashClassification.cash_flow,
                )
                .filter(
                    m.CashClassification.date <= through,
                    revision_scope(m.CashClassification),
                )
                .order_by(m.CashClassification.date, m.CashClassification.id)
                .yield_per(256)
            ):
                self.classifications[line_id].append((day, event_id, cash_flow))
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
                revision_scope(m.LineAllocation),
            )
            .order_by(m.LineAllocation.date, m.LineAllocation.id)
            .yield_per(256)
        ):
            self.allocations[row.line_id].append(
                # Scalar JSON projection decodes a fresh value, independent of
                # the ORM identity map. Retain it without a second full copy.
                (row.date, row.event_id, row.components)
            )
        self.rows = self._raw_rows(
            query, totals_only=property_start is not None or overview == "compact"
        )
        self.adjustments = (
            self._basis_rows(db, through, event_ids, entity_ids, account_id)
            if adjustments
            else []
        )

    @staticmethod
    def _basis_rows(db, through, event_ids, entity_ids, account_id):
        from app.portfolio.reports import _group_accounts

        adjustment = m.BasisAdjustment
        query = db.query(
            adjustment.event_id,
            adjustment.entity_id,
            adjustment.date,
            adjustment.reason,
            adjustment.lines,
        ).filter(adjustment.date <= through)
        if event_ids is not None:
            query = query.filter(adjustment.event_id.in_(event_ids))
        if entity_ids:
            query = query.filter(adjustment.entity_id.in_(entity_ids))
        # An account drill-down can match just a few lines in a long history.
        # Scalar JSON values are fresh and independent of the identity map.
        # Retain only matching lines, without ORM objects or duplicate copies.
        selected = []
        account_ids = set()
        for event, entity, day, reason, lines in query.yield_per(256):
            for line in lines:
                if not account_id or line["account_id"] == account_id:
                    account_ids.add(line["account_id"])
                    selected.append((event, entity, day, reason, line))
        if not selected:
            return []
        accounts = _group_accounts(db, account_ids)
        result = []
        for event, entity, day, reason, line in selected:
            account = accounts[line["account_id"]]
            result.append(
                {
                    **line,
                    "line_id": None,
                    "event_id": event,
                    "entity_id": entity,
                    "date": day.isoformat(),
                    "name": account.name,
                    "type": account.account_type.value,
                    "role": account.role,
                    "opening": False,
                    "virtual": True,
                    "reason": reason,
                }
            )
        return result

    @staticmethod
    def _raw_rows(query, *, totals_only):
        # The same account labels and day recur on many journal lines. Share
        # immutable values within this read only, never across companies.
        last_day = iso_day = None
        accounts = {}
        # Property summaries sort after grouping. A compact overview only
        # adds integer cents. Revision order stays explicit in both cases.
        if not totals_only:
            query = query.order_by(Transaction.date, Transaction.id, TransactionLine.id)
        # The projection contains typed scalars, not mapped instances. Use
        # the session's same transaction and skip a second ORM row wrapper.
        session = query.session
        if session.autoflush:
            # Other session factories may rely on ORM autoflush.
            rows = query.yield_per(256)
        else:
            rows = session.connection().execute(
                query.statement, execution_options={"yield_per": 256}
            )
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
        ) in rows:
            if date != last_day:
                last_day, iso_day = date, date.isoformat()
            labels = accounts.get(posted_account_id)
            if labels is None:
                labels = accounts[posted_account_id] = (name, account_type.value, role)
            yield {
                "line_id": line_id,
                "classification_event_id": event_id,
                "event_id": event_id,
                "entity_id": entity_id,
                "date": iso_day,
                "account_id": posted_account_id,
                "name": labels[0],
                "type": labels[1],
                "role": labels[2],
                "cash_flow": cash_flow,
                "debit_cents": cents(debit) if debit else 0,
                "credit_cents": cents(credit) if credit else 0,
                "unit_id": unit_id,
                "property_id": property_id,
                "fund_id": fund_id,
                "counterparty_id": counterparty_id,
                "item": item,
                "opening": source_type == "re_opening",
                "virtual": False,
            }

    def _project(self, originals, through, selected, property_id, basis, *, copy_rows):
        cutoff = through.isoformat()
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
            classifications = self.classifications.get(line_id)
            classification = (
                _latest(classifications, through) if classifications else None
            )
            # A classification is effective only at this cutoff. Do not apply
            # it to the stored original even when reading an internal view.
            row = dict(original) if copy_rows or classification else original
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
                yield row
                continue
            for component in components:
                if property_id is None or component.get("property_id") == property_id:
                    yield component
        if basis == "modified_cash_bank_posting":
            for row in self.adjustments:
                if (
                    row["date"] <= cutoff
                    and (selected is None or row["event_id"] in selected)
                    and (not property_id or row.get("property_id") == property_id)
                ):
                    yield dict(row) if copy_rows else row


def iter_ledger(
    db,
    through,
    *,
    entity_ids=None,
    property_id=None,
    account_id=None,
    basis="accrual",
    event_ids=None,
    property_start=None,
    overview=None,
):
    """Yield one cutoff within the caller's snapshot.

    Keep journal order except for property totals and compact overviews.
    Summaries need allocations but no cash-flow classification revisions.
    """
    reader = _LedgerRead(
        db,
        through,
        entity_ids=entity_ids,
        candidate_property_id=property_id,
        account_id=account_id,
        event_ids=event_ids,
        property_start=property_start,
        overview=overview,
        adjustments=basis == "modified_cash_bank_posting",
    )
    return reader._project(
        reader.rows, through, None, property_id, basis, copy_rows=False
    )


class LedgerSnapshot(_LedgerRead):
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
        super().__init__(
            db,
            through,
            event_ids=event_ids,
            entity_ids=entity_ids,
            account_id=account_id,
            candidate_property_id=candidate_property_id,
            adjustments=adjustments,
        )
        self.rows = list(self.rows)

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

    def _statement_view(self, through, property_id, basis):
        """Share untouched rows with the statement reader until it finishes."""
        return list(
            self._project(self.rows, through, None, property_id, basis, copy_rows=False)
        )

    def project(self, through, *, event_ids=None, property_id=None, basis="accrual"):
        selected = set(event_ids) if event_ids is not None else None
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
        return list(
            self._project(
                originals, through, selected, property_id, basis, copy_rows=True
            )
        )
