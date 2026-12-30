"""Agent discovery is shared by contract, never by company or database content."""

from concurrent.futures import ThreadPoolExecutor
from datetime import date
from threading import Barrier, Event

import pytest
from fastapi.encoders import jsonable_encoder

from app.models.settings import Settings
from app.portfolio import models as m, routes, runtime, schemas, service
from app.portfolio.check_register import register
from tests.test_balancedbooks_portfolio import account, bank_rows, entity


def test_startup_obeys_the_normal_authenticated_gate(unauthed_client):
    response = unauthed_client.get("/api/portfolio/context?projection=startup")
    assert response.status_code == 401
    assert "expected_connection" not in response.text


def test_startup_uses_fresh_controls_and_never_issues_a_partial_binding(db_session):
    db = db_session
    session_id = Settings(key="company_session_id", value="first")
    name = Settings(key="company_name", value="Sample")
    db.add_all([session_id, name])
    db.flush()
    first = routes.context(db, "startup")
    assert (
        first["expected_connection"]
        == routes.context(db, "identity")["expected_connection"]
    )
    assert first["command_schemas"] == routes.commands(names_only=True)
    assert "entities" not in first and "banks" not in first
    first["command_schemas"]["operations"].clear()
    first["agent_contract"]["mutation_preconditions"].clear()
    name.value = "Updated"
    db.add(m.ReviewItem(code="synthetic", detail="New review"))
    db.flush()
    # Exercise a changed value even with the old Settings row still loaded.
    db.execute(
        Settings.__table__.update().where(Settings.id == session_id.id).values(value="")
    )
    assert session_id.value == "first"
    second = routes.context(db, "startup")
    assert second["connection"]["company_name"] == "Updated"
    assert second["open_review_count"] == first["open_review_count"] + 1
    assert second["expected_connection"] is None
    with pytest.raises(service.Problem) as stale:
        runtime.check_connection(
            db,
            runtime.ConnectionExpectation(**first["expected_connection"]),
            routes.schema_digest,
        )
    assert stale.value.code == "connection_precondition_failed"
    assert second["command_schemas"]["operations"] == sorted(schemas.CONTRACTS)
    assert (
        second["agent_contract"]["mutation_preconditions"]
        == runtime.ConnectionExpectation.model_json_schema()
    )


def test_concurrent_discovery_compiles_each_contract_once(monkeypatch):
    start = Barrier(4, timeout=10)
    compiling, release = Event(), Event()
    calls = []

    class Contract:
        @staticmethod
        def model_json_schema():
            calls.append(True)
            compiling.set()
            assert release.wait(10)
            return {"type": "object"}

    def discover(index):
        start.wait()
        if index % 2:
            return routes.commands(names_only=True)["command_schema_digest"]
        return routes.schema_digest()

    monkeypatch.setattr(schemas, "CONTRACTS", {"one": Contract})
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [pool.submit(discover, i) for i in range(4)]
        try:
            assert compiling.wait(10)
        finally:
            release.set()
    expected = service.digest({"one": {"type": "object"}})
    assert all(f.result() == expected for f in futures)
    assert calls == [True]
    monkeypatch.setattr(schemas, "CONTRACTS", {"two": Contract})
    assert routes.schema_digest() != expected
    assert routes.commands(names_only=True)["operations"] == ["two"]


def test_fast_read_wire_preserves_text_dates_null_and_signed_cents(client, db_session):
    db = db_session
    owner = entity(db, "EXAMPLE")
    bank = account(db, owner, "checking", "asset", "bank")
    description = "Café 高\nSecond line"
    bank_rows(
        db,
        bank,
        [
            dict(
                date="2026-02-12",
                amount_cents=-12345,
                description=description,
                reference="0007",
                payment_rail="Check",
            )
        ],
    )
    db.commit()
    params = {"start": "2026-02-01", "end": "2026-02-28"}
    actual = client.get("/api/portfolio/check-register", params=params).json()
    expected = register(db, date(2026, 2, 1), date(2026, 2, 28))
    assert actual == jsonable_encoder(expected)
    row = actual["rows"][0]
    assert row["amount_cents"] == -12345 and type(row["amount_cents"]) is int
    assert row["date"] == "2026-02-12" and row["check_number"] == "0007"
    assert row["event_id"] is None
    payees = client.get("/api/portfolio/payee-register", params=params).json()
    assert payees["transactions"][0]["description"] == description


def test_compact_projection_omits_source_before_copying_retained_values():
    class Omitted:
        def __deepcopy__(self, memo):
            raise AssertionError("Omitted evidence must not be copied")

    review = {"id": 4, "detail": Omitted(), "resolution": Omitted()}
    observation = {"id": 2, "source": Omitted()}
    state = {
        "observation": observation,
        "reviews": [review],
        "as_of": "2026-01-01",
        "nested": [[4]],
    }
    detail = {
        "event": {"id": 3, "source": Omitted(), "rationale": Omitted()},
        "reviews_created": [review],
    }
    compact = runtime.project_state(state, "compact")
    event = runtime.project_event(detail, "compact")
    assert compact["omitted_fields"] == [
        "observation/source",
        "reviews/0/detail",
        "reviews/0/resolution",
    ]
    assert event["omitted_fields"] == [
        "event/rationale",
        "event/source",
        "reviews_created/0/detail",
        "reviews_created/0/resolution",
    ]
    compact["nested"][0].clear()
    event["reviews_created"][0].clear()
    assert state["nested"] == [[4]] and review["id"] == 4
    assert "source" in observation and "rationale" in detail["event"]
