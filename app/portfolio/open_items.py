"""Read dated native items and their signed applications (SlowBooks d9bcee7b).

A recognition window and an application cutoff answer different questions.
This evidence register cannot certify a payable or a cash movement.
"""

from collections import Counter, defaultdict
from itertools import chain, groupby

from sqlalchemy import or_, select

from app.portfolio import models as m
from app.portfolio.check_register import _LONG_NUMBER
from app.portfolio.schemas import MAX_ID
from app.portfolio.service import fail, get
from app.portfolio.statement_pack import report_snapshot

_KINDS = {
    "expense",
    "income",
    "asset",
    "party_payable",
    "party_receivable",
    "owner_custody",
}
_STATUSES = ("open", "applied", "exception")
_TOTAL_FIELDS = (
    "amount_cents",
    "application_count",
    "positive_application_cents",
    "negative_application_cents",
    "applied_cents",
    "remaining_cents",
)


def _records(db, as_of, start, end, entity_id, property_id, item_id, kind):
    item, event, application = m.OpenItem, m.Event, m.ItemApplication
    # Apply the cutoff *before* the left join. A later payment must not
    # remove an item that had no applications at the requested cutoff.
    history = (
        select(
            application.id.label("application_id"),
            application.item_id,
            application.amount_cents.label("application_cents"),
            application.event_id.label("application_event_id"),
            event.date.label("application_date"),
            event.kind.label("application_kind"),
        )
        .select_from(application)
        .outerjoin(event, event.id == application.event_id)
        .where(or_(event.date <= as_of, event.date.is_(None)))
        .subquery()
    )
    h = history.c
    query = (
        db.query(
            item.id.label("item_id"),
            item.code,
            item.date,
            item.kind,
            item.entity_id,
            item.property_id,
            item.account_id,
            item.control_id,
            item.amount_cents,
            item.event_id,
            event.kind.label("event_kind"),
            event.date.label("event_date"),
            h.application_id,
            h.application_cents,
            h.application_event_id,
            h.application_kind,
            h.application_date,
        )
        .select_from(item)
        .outerjoin(event, event.id == item.event_id)
        .outerjoin(history, h.item_id == item.id)
        .filter(item.date <= end)
    )
    if start is not None:
        query = query.filter(item.date >= start)
    for column, value in (
        (item.entity_id, entity_id),
        (item.property_id, property_id),
        (item.id, item_id),
        (item.kind, kind),
    ):
        if value is not None:
            query = query.filter(column == value)
    return query.order_by(
        item.date, item.id, h.application_date, h.application_id
    ).yield_per(512)


def _summarize(records, skip, capacity):
    """Keep only the requested detail rows while checking every end of day."""
    item = next(records)
    selected = []
    reasons = set()
    if item.kind not in _KINDS or item.amount_cents <= 0:
        reasons.add("invalid_item")
    if item.date != item.event_date:
        reasons.add("recognition_event_date_mismatch")
    positive = negative = count = 0
    last_day = first_difference = None
    daily = groupby(chain((item,), records), key=lambda r: r.application_date)
    for day, group in daily:
        if day is None:
            if any(r.application_id is not None for r in group):
                fail(
                    "item_history",
                    "An application cannot be dated. Inspect its missing event before reporting",
                )
            continue
        if day < item.date:
            reasons.add("application_before_recognition")
        for row in group:
            if count >= skip and len(selected) < capacity:
                selected.append(row)
            count += 1
            amount = row.application_cents
            if amount == 0:
                reasons.add("zero_application")
            positive += max(0, amount)
            negative += min(0, amount)
        # Events are dated, with no reliable within-day sequence. Keep a
        # historical breach visible even when a later return offsets it.
        if not 0 <= positive + negative <= item.amount_cents:
            reasons.add(
                "applications_exceed_item"
                if positive + negative > item.amount_cents
                else "returns_exceed_applications"
            )
            first_difference = first_difference or day.isoformat()
        last_day = day.isoformat()
    remaining = item.amount_cents - positive - negative
    status = "exception" if reasons else "open" if remaining else "applied"
    summary = dict(
        item_id=item.item_id,
        code=item.code,
        kind=item.kind,
        entity_id=item.entity_id,
        property_id=item.property_id,
        date=item.date.isoformat(),
        event_id=item.event_id,
        event_kind=item.event_kind,
        account_id=item.account_id,
        control_id=item.control_id,
        amount_cents=item.amount_cents,
        application_count=count,
        positive_application_cents=positive,
        negative_application_cents=negative,
        applied_cents=positive + negative,
        remaining_cents=remaining,
        last_application_date=last_day,
        status=status,
        exceptions=sorted(reasons),
        first_out_of_range_date=first_difference,
    )
    return summary, selected


def _application(item, row):
    return dict(
        item_id=item["item_id"],
        code=item["code"],
        kind=item["kind"],
        entity_id=item["entity_id"],
        property_id=item["property_id"],
        item_status=item["status"],
        recognition_date=item["date"],
        recognition_event_id=item["event_id"],
        application_id=row.application_id,
        date=row.application_date.isoformat(),
        event_id=row.application_event_id,
        event_kind=row.application_kind,
        amount_cents=row.application_cents,
    )


def _id(value):
    return value if type(value) is int and 0 < value <= MAX_ID else None


def _pointers(row, source):
    """Use only typed source references. No raw descriptions, addresses or files."""
    if row["event_kind"] == "card_supplier_invoice":
        invoice = source.get("supplier_invoice")
        if (
            isinstance(invoice, dict)
            and invoice.get("code") == row["code"]
            and invoice.get("invoice_date") == row["date"]
            and invoice.get("entity_id") == row["entity_id"]
            and invoice.get("account_id") == row["account_id"]
            and invoice.get("property_id") == row["property_id"]
        ):
            proof = invoice.get("source")
            if isinstance(proof, dict):
                row["invoice_document_id"] = _id(proof.get("document_id"))
            row.update(party_role="supplier", party_id=_id(invoice.get("supplier_id")))
    elif (
        row["event_kind"] == "posted_party_balance"
        and source.get("party_balance_kind") == row["kind"]
    ):
        row.update(party_role=row["kind"], party_id=_id(source.get("party_id")))
    elif row["kind"] == "owner_custody" or row["event_kind"] == "card_purchase":
        custody = row["kind"] == "owner_custody"
        if custody and (
            source.get("owner_distribution_version") != 1
            or source.get("owner_distribution_leg") != "holder"
            or source.get("holder_entity_id") != row["entity_id"]
        ):
            return
        entries = source.get("beneficiaries" if custody else "components")
        if not isinstance(entries, list):
            return
        matches = [
            entry
            for entry in entries
            if isinstance(entry, dict)
            and entry.get("item") == row["code"]
            and entry.get("amount_cents") == row["amount_cents"]
            and entry.get("property_id") == row["property_id"]
            and (custody or entry.get("beneficiary_kind") == "external_party")
        ]
        if len(matches) == 1:
            row.update(
                party_role="owner_beneficiary" if custody else "party_receivable",
                party_id=_id(matches[0].get("party_id")),
            )
            if custody:
                row["fund_id"] = _id(matches[0].get("fund_id"))


def _evidence(db, page, view):
    if not page:
        return
    # Fetch only the page's references. A correction can name an observation
    # whose original posting is a different event.
    by_event = defaultdict(list)
    for row in page:
        by_event[row["event_id"]].append(row)
    event = m.Event
    column = event.source if view == "items" else event.source["observation_id"]
    for event_id, value in (
        db.query(event.id, column).filter(event.id.in_(by_event)).yield_per(16)
    ):
        for row in by_event[event_id]:
            if view == "items":
                if isinstance(value, dict):
                    _pointers(row, value)
            else:
                row["source_observation_id"] = _id(value)
    for row in page:
        code = row["code"]
        if (
            not code.isprintable()
            or _LONG_NUMBER.search(code)
            or any(t in code for t in ("/", "\\", "@"))
        ):
            row.update(code=None, code_withheld=True)


def register(
    db,
    as_of,
    *,
    start=None,
    end=None,
    entity_id=None,
    property_id=None,
    item_id=None,
    kind=None,
    status=None,
    view="items",
    offset=0,
    limit=50,
    expected_book_digest=None,
):
    """List recognition records or their dated applications without changing the book."""
    end = as_of if end is None else end
    if end > as_of or (start is not None and start > end):
        fail("date_range", "Recognition dates must be ordered and no later than as_of")
    if (
        (kind is not None and kind not in _KINDS)
        or (status is not None and status not in _STATUSES)
        or view not in ("items", "applications")
    ):
        fail("report_scope", "Choose a supported item kind, status and view")
    if type(offset) is not int or offset > MAX_ID or type(limit) is not int:
        fail("export_bounds", "Use an integer offset and limit")
    stamp = report_snapshot(db, offset, limit, expected_book_digest)
    for model, ident in (
        (m.Entity, entity_id),
        (m.Property, property_id),
        (m.OpenItem, item_id),
    ):
        if ident is not None:
            if _id(ident) is None:
                fail("invalid_id", "Use positive record IDs")
            get(db, model, ident)
    rows = _records(db, as_of, start, end, entity_id, property_id, item_id, kind)
    counts, totals = Counter(), defaultdict(Counter)
    row_count = item_count = 0
    page = []
    for _, group in groupby(rows, key=lambda r: r.item_id):
        item, details = _summarize(
            group,
            max(0, offset - row_count),
            limit - len(page) if view == "applications" else 0,
        )
        counts[item["status"]] += 1
        if status is not None and item["status"] != status:
            continue
        item_count += 1
        total = totals[item["kind"]]
        total["item_count"] += 1
        total["exception_count"] += int(item["status"] == "exception")
        total["open_remaining_cents"] += (
            item["remaining_cents"] if item["status"] == "open" else 0
        )
        for key in _TOTAL_FIELDS:
            total[key] += item[key]
        if view == "items":
            if row_count >= offset and len(page) < limit:
                page.append(item)
            row_count += 1
        else:
            page.extend(_application(item, row) for row in details)
            row_count += item["application_count"]
    _evidence(db, page, view)
    return dict(
        as_of=as_of.isoformat(),
        start=start.isoformat() if start else None,
        end=end.isoformat(),
        view=view,
        book_digest=stamp,
        filters=dict(
            entity_id=entity_id,
            property_id=property_id,
            item_id=item_id,
            kind=kind,
            status=status,
        ),
        item_count=item_count,
        row_count=row_count,
        status_counts_before_filter={s: counts[s] for s in _STATUSES},
        totals_by_kind={key: dict(value) for key, value in totals.items()},
        rows=page,
        next_offset=offset + limit if offset + limit < row_count else None,
        notes=[
            "Native open items only. Start and end select original recognition dates and recorded property. Applications use their own event dates through as_of, inclusive. Omit start to retain earlier items.",
            "Totals repeat on each page. Group amount_cents counts each selected item's recognized amount once, including items without applications. Keep kinds separate. Application rows carry signed amounts and are ordered by item recognition date and ID, then application date and ID.",
            "Remaining is recognized less net applied. A positive remainder is open and zero is applied. Exceptions take precedence even after later offsets. Open remaining excludes those exceptions.",
            "These figures are application arithmetic. They cannot establish the current ledger balance, an unpaid bill, due date, cash movement or available funds. Modified cash can omit unpaid operating recognition. A card application can settle an invoice while issuer debt remains.",
            "Use event_detail and statement_activity to check postings and corrections. Use invoice_state or owner_custody_state for current evidence. Party IDs identify recorded roles. Verify the actual payment recipient separately.",
        ],
    )
