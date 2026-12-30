"""Exact receipt links for SQLite and PostgreSQL verification pages."""

from app.portfolio import models as m
from app.portfolio.schemas import MAX_ID
from app.portfolio.service import digest
from app.portfolio.verification_export import _attach_receipts, verification_export
from tests.test_portfolio_report_reads import _queries
from tests.test_portfolio_runtime import synthetic_observations


def _store(db, receipts):
    for key, result in receipts.items():
        db.add(
            m.RequestRecord(
                key=key,
                operation="fixture",
                actor="test",
                digest=digest(result),
                result=result,
            )
        )
    db.flush()


def _row(events=(), reviews=()):
    return {
        "event_ids": list(events),
        "reviews": [{"id": i} for i in reviews],
        "receipt_references": [],
    }


def test_shared_receipts_keep_original_effect_and_page_order(db_session):
    db = db_session
    _, _, ids = synthetic_observations(db)
    first, second = [db.get(m.BankObservation, i).event_id for i in ids]
    review = (
        db.query(m.ReviewItem.id)
        .filter_by(observation_id=ids[0])
        .order_by(m.ReviewItem.id)
        .first()[0]
    )
    receipts = {
        "z": {"event_ids": [second, first, second], "review_id": review},
        "y": {"validated_event_id": second},
        "c": {"review_id": review},
        "b": {"event_id": first, "replayed": True},
        "a": {"event_id": first, "event_ids": [second]},
    }
    _store(db, receipts)
    full = verification_export(db)
    page = verification_export(db, limit=1)
    last = verification_export(db, page["next_after_id"], 1, page["book_digest"])
    assert page["rows"] + last["rows"] == full["rows"]
    for row, expected in zip(full["rows"], ("bcz", "ayz"), strict=True):
        refs = [r for r in row["receipt_references"] if r["operation"] == "fixture"]
        assert [r["key"] for r in refs] == list(expected)
        assert refs[-1]["event_ids"] == [second, first, second]
        for ref in refs:
            original = receipts[ref["key"]]
            assert ref["effect_digest"] == digest(
                {k: v for k, v in original.items() if k != "replayed"}
            )
            if ref["key"] == "c":
                assert ref["event_ids"] == [None]


def test_malformed_links_never_claim_another_event_or_review(db_session):
    receipts = {
        "array": {"event_ids": [True, "1", 1.0, {}, [], None, MAX_ID + 1, 2, 2]},
        "event": {"event_id": 2, "review_id": True},
        "null": {"event_ids": None, "review_id": 2},
        "object": {"event_ids": {"id": 1}, "review_id": 2},
        "review": {"event_id": {"id": 1}, "review_id": 2},
        "validated": {"validated_event_id": 2, "review_id": [1]},
        "invalid": {"event_ids": "bad", "review_id": "2"},
        "other": {"event_ids": [False, "2", 2.0], "review_id": 1.0},
        "oversized": {"event_id": MAX_ID + 1},
        "quoted": {"validated_event_id": "1"},
    }
    _store(db_session, receipts)
    rows = [_row([1], [1]), _row([2], [2])]
    _attach_receipts(db_session, rows)
    assert not rows[0]["receipt_references"]
    refs = rows[1]["receipt_references"]
    assert [(r["key"], r["event_ids"], r["review_id"]) for r in refs] == [
        ("array", [2, 2], None),
        ("event", [2], None),
        ("null", [], 2),
        ("object", [], 2),
        ("review", [None], 2),
        ("validated", [2], None),
    ]
    assert all(r["effect_digest"] == digest(receipts[r["key"]]) for r in refs)


def test_large_event_only_and_review_only_scopes_use_one_bounded_query(db_session):
    _store(
        db_session,
        {
            "array": {"event_ids": [MAX_ID]},
            "event": {"event_id": MAX_ID},
            "review": {"review_id": MAX_ID},
            "unrelated": {"event_id": 1, "review_id": 1},
        },
    )
    targets = range(MAX_ID - 1200, MAX_ID + 1)
    for row, expected in (
        (_row(events=targets), ["array", "event"]),
        (_row(reviews=targets), ["review"]),
    ):
        with _queries(db_session) as statements:
            _attach_receipts(db_session, [row])
        assert [r["key"] for r in row["receipt_references"]] == expected
        (query,) = statements
        assert query.count("?") + query.count("%(") < 20
