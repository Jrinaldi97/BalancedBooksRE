"""Bounded, revision-bound audit export. A changed book requires a new export."""

from collections import defaultdict
import json
from operator import itemgetter

from sqlalchemy import or_, exists, select, func, literal_column, true
from app.portfolio import models as m
from app.portfolio.observation_state import observation_packets
from app.portfolio.reports import read_snapshot
from app.portfolio.schemas import MAX_ID
from app.portfolio.service import digest, fail


def _receipt_filter(db, event_ids, review_ids):
    request = m.RequestRecord
    result = request.result
    dialect = db.get_bind().dialect.name
    if dialect == "postgresql":
        from sqlalchemy import ARRAY, Text, any_, case, cast

        # Compare the original JSON tokens, not coerced numbers. Quoted IDs,
        # booleans and oversized integers cannot match or cause cast errors.
        def tokens(ids):
            return any_(cast([str(ident) for ident in ids], ARRAY(Text)))

        filters = []
        if review_ids:
            filters.append(cast(result["review_id"], Text) == tokens(review_ids))
        if event_ids:
            targets = tokens(event_ids)
            array = result["event_ids"]
            linked = func.json_array_elements(
                case((func.json_typeof(array) == "array", array))
            ).table_valued("value")
            filters.extend(
                (
                    cast(result["event_id"], Text) == targets,
                    cast(result["validated_event_id"], Text) == targets,
                    exists(
                        select(1)
                        .select_from(linked)
                        .where(cast(linked.c.value, Text) == targets)
                    ),
                )
            )
        return or_(*filters)
    if dialect != "sqlite":
        linked = func.json_each(result, "$.event_ids").table_valued("value")
        return or_(
            result["event_id"].as_integer().in_(event_ids),
            result["validated_event_id"].as_integer().in_(event_ids),
            result["review_id"].as_integer().in_(review_ids),
            exists(select(1).select_from(linked).where(linked.c.value.in_(event_ids))),
        )

    # Match the four partial expression indexes in bb0011. Keep the array
    # lookup independent of the outer query so SQLite expands only the stored
    # event-ID arrays. One parameter per ID list also keeps a 200-observation
    # page with thousands of related records under SQLite's variable limit.
    def bound_ids(ids):
        values = func.json_each(json.dumps(ids)).table_valued("value")
        return select(values.c.value)

    filters = []
    if review_ids:
        review = func.json_extract(result, literal_column("'$.review_id'"))
        filters.append(review.in_(bound_ids(review_ids)))
    if event_ids:
        targets = bound_ids(event_ids)
        event = func.json_extract(result, literal_column("'$.event_id'"))
        validated = func.json_extract(result, literal_column("'$.validated_event_id'"))
        path = literal_column("'$.event_ids'")
        linked = func.json_each(func.json_extract(result, path)).table_valued("value")
        batches = (
            select(request.key)
            .select_from(request)
            .join(linked, true())
            .where(
                func.json_type(result, path) == literal_column("'array'"),
                linked.c.value.in_(targets),
            )
            .correlate(None)
        )
        filters.extend(
            (event.in_(targets), validated.in_(targets), request.key.in_(batches))
        )
    return or_(*filters)


def _receipt_links(result):
    # Preserve batch precedence, order, duplicates and the [None] marker on
    # review-only receipts. A malformed ID must never become another claim.
    def valid(ident):
        return type(ident) is int and 0 < ident <= MAX_ID

    if "event_ids" in result:
        batch = result["event_ids"]
        event_ids = [i for i in batch if valid(i)] if isinstance(batch, list) else []
    else:
        event = result.get("event_id", result.get("validated_event_id"))
        event_ids = [event if valid(event) else None]
    review = result.get("review_id")
    return event_ids, review if valid(review) else None


def _attach_receipts(db, rows):
    # A shared event can support more than one observation. A receipt that
    # matches both a review and an event must still appear just once per row.
    events = defaultdict(list)
    reviews = {}
    for index, row in enumerate(rows):
        for ident in row["event_ids"]:
            events[ident].append(index)
        for review in row["reviews"]:
            reviews[review["id"]] = index
    if not events and not reviews:
        return
    request = m.RequestRecord
    for key, operation, result in (
        db.query(request.key, request.operation, request.result)
        .filter(_receipt_filter(db, list(events), list(reviews)))
        .yield_per(16)
    ):
        event_ids, review_id = _receipt_links(result)
        targets = {i for ident in event_ids for i in events.get(ident, ())}
        if review_id in reviews:
            targets.add(reviews[review_id])
        if not targets:
            continue
        reference = {
            "key": key,
            "effect_digest": digest(
                {k: v for k, v in result.items() if k != "replayed"}
            ),
            "operation": operation,
            "event_ids": event_ids,
            "review_id": review_id,
        }
        for index in targets:
            rows[index]["receipt_references"].append(reference)
    # Sort only compact references. Sorting full JSON results in SQLite can
    # spool large receipts or force a key-order table scan on older books.
    for row in rows:
        row["receipt_references"].sort(key=itemgetter("key"))


def verification_export(
    db, after_id=0, limit=100, expected_book_digest=None, *, projection="full"
):
    if projection not in ("full", "compact"):
        fail("invalid_projection", "Choose a full or compact export")
    if (
        type(after_id) is not int
        or not 0 <= after_id <= MAX_ID
        or type(limit) is not int
        or not 1 <= limit <= 200
    ):
        fail("export_bounds", "Use a nonnegative cursor and a page size from 1 to 200")
    read_snapshot(db)
    revision = digest(
        [
            (i, rev)
            for i, rev in db.query(m.Entity.id, m.Entity.revision).order_by(m.Entity.id)
        ]
    )
    if (after_id and not expected_book_digest) or (
        expected_book_digest is not None and expected_book_digest != revision
    ):
        fail(
            "stale_export",
            "Book changed or cursor lacks its revision; restart the export",
        )
    ids = [
        i
        for (i,) in db.query(m.BankObservation.id)
        .filter(m.BankObservation.id > after_id)
        .order_by(m.BankObservation.id)
        .limit(limit + 1)
    ]
    more = len(ids) > limit
    ids = ids[:limit]
    # The state digest covers the complete review, including the proof text.
    # Project only after assembly. Avoid a second list of complete states.
    packets = observation_packets(db, ids) if ids else ()
    rows = [
        {
            "observation_id": row["observation"]["id"],
            "state_digest": row["state_digest"],
            "event_ids": row["event_ids"],
            "suspense_residuals": row["suspense_residuals"],
            "reviews": (
                row["reviews"]
                if projection == "full"
                else [
                    {
                        k: v
                        for k, v in review.items()
                        if k not in ("detail", "resolution")
                    }
                    for review in row["reviews"]
                ]
            ),
            "receipt_references": [],
        }
        for row, _ in packets
    ]
    _attach_receipts(db, rows)
    result = {
        "book_digest": revision,
        "rows": rows,
        "next_after_id": ids[-1] if more else None,
        "complete": not more,
        "count": len(rows),
        "verification_scope": "Application state only; not independent source verification",
    }
    if projection == "full":
        return result
    from app.portfolio.runtime import compact_page

    return compact_page(
        result,
        "verification-export",
        ["rows/*/reviews/*/detail", "rows/*/reviews/*/resolution"],
        after_id,
        limit,
    )
