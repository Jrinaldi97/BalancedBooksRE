"""Trace explicitly identified bank checks to native evidence (SlowBooks c33c496b).

The register reads identifiers and current links. It never opens a document,
chooses an image, or links observations by similar amounts or check numbers.
"""

from collections import Counter, defaultdict
from datetime import date
import re

from sqlalchemy import func, literal_column, null, select, true, union_all

from app.portfolio import models as m
from app.portfolio.agent_exports import book_digest
from app.portfolio.payees import slots
from app.portfolio.reports import read_snapshot
from app.portfolio.service import fail, get

# Keep each nested list bounded independently of the page size.
_LINK_LIMIT = 6
_REVIEW_LIMIT = 12
_SPACE = " \t\n\r\v\f\u00a0"
_LONG_NUMBER = re.compile(r"\d(?:[ .()/_-]*\d){8,}")
_PAGE = re.compile(
    r"(?:p(?:p|age|ages)?\.?\s*#?\s*)?\d{1,5}(?:(?:\s*[-,–/]\s*|\s+of\s+)\d{1,5})*|front|back",
    re.I,
)


def _number(value):
    """Withhold free text, paths and possible account numbers in generic references."""
    if (
        not value
        or not re.fullmatch(r"[\w#-]{1,40}", value)
        or _LONG_NUMBER.search(value)
    ):
        return None
    return value


def _payee(slot):
    # Retain assignment provenance without a statement-derived name, contact,
    # tax fields, raw assignment evidence, or unrestricted bank narrative.
    result = {
        key: slot[key]
        for key in (
            "payee_id",
            "status",
            "direction",
            "assignment_revision",
            "profile_revision",
            "paired_observation_id",
            "payee_digest",
        )
        if key in slot
    }
    name = " ".join((slot.get("display_name") or "").split())
    if name and not any(token in name for token in ("/", "\\", "://")):
        result["display_name"] = _LONG_NUMBER.sub("[redacted]", name)[:120]
    return result


def _family(ids):
    """Follow indexed observation references and their correction descendants.

    UNION deduplicates shared roots, including an event that names both a
    single observation and a batch. Paired observations and funding sources
    do not, by themselves, link their own documents to this check.
    """
    obs, event = m.BankObservation, m.Event
    key = literal_column("'$.observation_id'")
    scalar = func.json_extract(event.source, key)
    batch = literal_column("'$.observation_ids'")
    plural = func.json_each(event.source, batch).table_valued("value", "type")
    roots = union_all(
        select(obs.id.label("oid"), obs.event_id.label("eid")).where(
            obs.id.in_(ids), obs.event_id.is_not(None)
        ),
        select(scalar, event.id).where(
            scalar.in_(ids), func.json_type(event.source, key) == "integer"
        ),
        select(plural.c.value, event.id)
        .select_from(event)
        .join(plural, true())
        .where(
            func.json_type(event.source, batch) == "array",
            plural.c.type == "integer",
            plural.c.value.in_(ids),
        ),
    ).subquery()
    family = select(roots.c.oid, roots.c.eid).cte("check_events", recursive=True)
    return family.union(
        select(family.c.oid, event.id).join_from(
            family, event, event.corrects_id == family.c.eid
        )
    )


def _references(db, ids):
    """Fetch page evidence in batches. No document names, locations or file reads."""
    family = _family(ids)
    link = m.DocumentLink
    documents = defaultdict(list)
    counts = Counter()
    # Share one recursive family walk. Separate UNION ALL branches avoid
    # multiplying documents by alerts, even when an event carries many of both.
    linked = (
        select(
            family.c.oid.label("oid"),
            link.id.label("record_id"),
            link.event_id,
            link.document_id,
            func.substr(link.page, 1, 49),
        )
        .select_from(family)
        .join(link, link.event_id == family.c.eid)
    )
    # A review explicitly attached to another observation stays there.
    # Include event-only alerts (e.g. shortages) for the same holder.
    obs, review, scope = m.BankObservation, m.ReviewItem, m.AccountScope
    direct = select(review.observation_id, review.id, null(), null(), null()).where(
        review.observation_id.in_(ids), review.status == "open"
    )
    related = (
        select(family.c.oid, review.id, null(), null(), null())
        .select_from(family)
        .join(review, review.event_id == family.c.eid)
        .join(obs, obs.id == family.c.oid)
        .join(scope, scope.account_id == obs.account_id)
        .where(
            review.status == "open",
            review.observation_id.is_(None),
            review.entity_id == scope.entity_id,
        )
    )
    reviews = defaultdict(list)
    review_counts = Counter()
    records = union_all(linked, direct, related).order_by("oid", "record_id")
    for oid, ident, event_id, document_id, page in db.execute(records).yield_per(256):
        # Only linked documents join on a non-null event ID.
        if event_id is None:
            review_counts[oid] += 1
            if review_counts[oid] <= _REVIEW_LIMIT:
                reviews[oid].append(ident)
            continue
        counts[oid] += 1
        if counts[oid] <= _LINK_LIMIT:
            if page:
                page = page.strip()
                if (
                    len(page) > 48
                    or _LONG_NUMBER.search(page)
                    or not _PAGE.fullmatch(page)
                ):
                    page = None
            documents[oid].append(
                dict(
                    event_id=event_id,
                    document_id=document_id,
                    page=page or None,
                )
            )

    rec, revision = m.Reconciliation, m.ReconciliationRevision
    statements = defaultdict(list)
    statement_counts = Counter()
    for oid, ident, start, end, document_id, sources in (
        db.query(
            obs.id,
            rec.id,
            rec.start,
            rec.end,
            rec.document_id,
            revision.source_documents,
        )
        .select_from(obs)
        .join(rec, rec.account_id == obs.account_id)
        .outerjoin(revision, revision.replacement_id == rec.id)
        .filter(
            obs.id.in_(ids),
            obs.date.between(rec.start, rec.end),
            ~rec.id.in_(select(revision.supersedes_id)),
        )
        .order_by(obs.id, rec.end, rec.id)
        .yield_per(256)
    ):
        statement_counts[oid] += 1
        if statement_counts[oid] <= _LINK_LIMIT:
            source_ids = list(
                dict.fromkeys(
                    d["document_id"]
                    for d in sources or []
                    if isinstance(d, dict) and type(d.get("document_id")) is int
                )
            )
            statements[oid].append(
                dict(
                    reconciliation_id=ident,
                    start=start.isoformat(),
                    end=end.isoformat(),
                    document_id=document_id,
                    revision_document_ids=source_ids[:_LINK_LIMIT],
                    revision_document_count=len(source_ids),
                )
            )
    return {
        oid: dict(
            open_review_ids=reviews[oid],
            open_review_count=review_counts[oid],
            linked_documents=documents[oid],
            linked_document_count=counts[oid],
            covering_statements=statements[oid],
            covering_statement_count=statement_counts[oid],
            evidence_plan_ref=f"/api/portfolio/evidence-plan?observation_id={oid}",
        )
        for oid in ids
    }


def register(
    db,
    start,
    end,
    *,
    entity_id=None,
    account_id=None,
    check_number=None,
    missing_reference=False,
    offset=0,
    limit=50,
    expected_book_digest=None,
):
    """Page check observations in statement-date order, preserving exact references."""
    if type(start) is not date or type(end) is not date or start > end:
        fail("date_range", "Choose an ordered range of statement dates")
    if (
        type(offset) is not int
        or offset < 0
        or type(limit) is not int
        or not 1 <= limit <= 200
    ):
        fail("export_bounds", "Choose a nonnegative offset and a page of 1 to 200")
    if any(
        v is not None and (type(v) is not int or v <= 0)
        for v in (entity_id, account_id)
    ):
        fail("check_scope", "Choose a positive holder or bank ID")
    if type(missing_reference) is not bool or (
        check_number is not None
        and (
            missing_reference
            or not isinstance(check_number, str)
            or not check_number.strip()
            or len(check_number) > 200
        )
    ):
        fail(
            "check_number",
            "Choose one nonempty text reference or the missing-reference filter",
        )
    read_snapshot(db)
    stamp = book_digest(db)
    if (offset or expected_book_digest is not None) and expected_book_digest != stamp:
        fail("stale_export", "Restart the check register at the current book revision")
    if entity_id is not None:
        get(db, m.Entity, entity_id)
    if account_id is not None:
        holder = get(db, m.AccountScope, account_id)
        if holder.role != "bank" or (
            entity_id is not None and holder.entity_id != entity_id
        ):
            fail("check_scope", "Choose a bank belonging to the selected holder")

    obs, scope = m.BankObservation, m.AccountScope
    reference = func.nullif(func.trim(obs.reference, _SPACE), "")
    q = (
        db.query(
            obs.id,
            obs.date,
            obs.account_id,
            scope.entity_id,
            obs.event_id,
            obs.status,
            obs.amount_cents,
            reference.label("number"),
        )
        .select_from(obs)
        .join(scope, scope.account_id == obs.account_id)
        .filter(
            scope.role == "bank",
            obs.date.between(start, end),
            func.lower(func.trim(obs.payment_rail, _SPACE)).in_(("check", "cheque")),
            obs.status.in_(("imported", "posted")),
            obs.amount_cents != 0,
            *(
                func.lower(
                    func.trim(func.coalesce(obs.source[key].as_string(), ""), _SPACE)
                ).notin_(("pending", "declined"))
                for key in ("activity_status", "status", "transaction_status")
            ),
        )
    )
    if entity_id is not None:
        q = q.filter(scope.entity_id == entity_id)
    if account_id is not None:
        q = q.filter(obs.account_id == account_id)
    if missing_reference:
        q = q.filter(reference.is_(None))
    if check_number is not None:
        check_number = check_number.strip(_SPACE)
        q = q.filter(reference == check_number)

    # Stream only scalar fields once. Keep reference multiplicities and one page.
    page = []
    copies = Counter()
    count = incoming = outgoing = missing = 0
    for row in q.order_by(obs.date, obs.id).yield_per(512):
        if row.number is None:
            missing += 1
        else:
            copies[(row.account_id, row.number)] += 1
        incoming += max(row.amount_cents, 0)
        outgoing += max(-row.amount_cents, 0)
        if offset <= count < offset + limit:
            page.append(row)
        count += 1

    ids = [r.id for r in page]
    payees = slots(db, ids)
    links = _references(db, ids) if ids else {}
    rows = []
    for row in page:
        number = _number(row.number)
        seen = copies[(row.account_id, row.number)] if row.number else None
        rows.append(
            dict(
                observation_id=row.id,
                account_id=row.account_id,
                entity_id=row.entity_id,
                event_id=row.event_id,
                observation_status=row.status,
                date=row.date.isoformat(),
                amount_cents=row.amount_cents,
                check_number=number,
                missing_reference=row.number is None,
                reference_withheld=row.number is not None and number is None,
                same_account_count=seen,
                repeated_number=bool(seen and seen > 1),
                payee=_payee(payees[row.id]),
                **links[row.id],
            )
        )
    return dict(
        book_digest=stamp,
        start=start.isoformat(),
        end=end.isoformat(),
        filters=dict(
            entity_id=entity_id,
            account_id=account_id,
            check_number=_number(check_number),
            reference_filter_applied=check_number is not None,
            missing_reference=missing_reference,
        ),
        totals=dict(
            observations=count,
            incoming_cents=incoming,
            outgoing_cents=outgoing,
            net_cents=incoming - outgoing,
            missing_reference_count=missing,
            repeated_number_count=sum(n > 1 for n in copies.values()),
            repeated_observation_count=sum(n for n in copies.values() if n > 1),
        ),
        rows=rows,
        next_offset=offset + limit if offset + limit < count else None,
        limitations=[
            "Only nonzero imported or posted bank observations explicitly marked Check or Cheque are included. Duplicates, possible duplicates, pending and declined rows are excluded.",
            "Totals cover all filtered pages in USD cents. Incoming and outgoing are positive magnitudes. A repeated reference on one bank account requires review. Leading zeros are significant.",
            "Some free-text and long numeric references are withheld. Missing references have no same-account count.",
            "Current links cover direct events, explicit observation references and correction descendants, including later corrections. Statement intervals match account and date only. Neither proves a paid check, image, payee or purpose.",
            f"Each row shows up to {_REVIEW_LIMIT} open reviews and {_LINK_LIMIT} links per list. Compare counts and use evidence_plan or transaction_family with the observation ID for further review.",
        ],
    )
