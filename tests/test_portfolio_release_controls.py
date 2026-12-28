"""Fast paths still enforce exact connection, scope, receipt and balance controls."""

from copy import deepcopy
from datetime import date
from decimal import Decimal
import json

import pytest
from sqlalchemy import event, text

from app.models.settings import Settings
from app.portfolio import models as m, routes, runtime, service
from app.portfolio.storage_diagnostics import storage_diagnostics
from tests.test_portfolio_runtime import synthetic_observations


def _entity():
    return {
        "key": "same-key",
        "operation": "create_entity",
        "data": {"code": "EX", "name": "Example"},
    }


def test_identity_response_matches_context_and_binds_the_executing_build(
    db_session, client
):
    db = db_session
    row = db.query(Settings).filter_by(key="company_session_id").first()
    if row is None:
        row = Settings(key="company_session_id")
        db.add(row)
    row.value = "sample-company"
    db.commit()
    brief = client.get("/api/portfolio/context?projection=identity").json()
    compact = client.get("/api/portfolio/context?projection=compact").json()
    assert len(json.dumps(brief)) < len(json.dumps(compact)) // 2
    assert brief["open_review_count"] == compact["open_review_count"]
    assert all(compact["connection"][k] == v for k, v in brief["connection"].items())
    assert brief["expected_connection"] == {
        "company_session_id": row.value,
        "command_schema_digest": routes.schema_digest(),
        "source_tree_sha256": runtime.BUILD_IDENTITY["source_tree_sha256"],
    }
    command = {**_entity(), "expected_connection": brief["expected_connection"]}
    ok = client.post("/api/portfolio/proposals", json=command)
    assert ok.status_code == 200
    for field in brief["expected_connection"]:
        modified = deepcopy(command)
        modified["expected_connection"][field] = "0" * 64
        refused = client.post("/api/portfolio/commands", json=modified)
        assert refused.status_code == 409
        assert refused.json()["detail"]["diagnostics"]["mismatched_fields"] == [field]
    assert db.query(m.Entity).count() == 0


def test_missing_session_identity_never_provides_a_partial_write_binding(
    db_session, monkeypatch
):
    monkeypatch.setattr(runtime, "company_session_id", lambda db: None)
    assert routes.context(db_session, "identity")["expected_connection"] is None


@pytest.mark.parametrize("field", ["request", "revisions", "preview"])
def test_prepared_body_must_still_match_the_digest_at_commit(client, db_session, field):
    prepared = client.post("/api/portfolio/proposals", json=_entity()).json()
    ident = prepared["proposal_id"]
    row = db_session.get(m.Proposal, ident)
    revised = deepcopy(getattr(row, field))
    if field == "request":
        revised["data"]["name"] = "Different name"
    elif field == "preview":
        revised["result"]["entity_id"] = 99
    else:
        revised["2"] = 100
    setattr(row, field, revised)
    db_session.commit()
    result = client.post(
        f"/api/portfolio/proposals/{ident}/commit", json={"digest": prepared["digest"]}
    )
    assert result.status_code == 409
    assert result.json()["detail"]["code"] == "preview_integrity"
    assert (
        db_session.query(m.Entity).count()
        == db_session.query(m.RequestRecord).count()
        == 0
    )


def test_committed_retry_uses_immutable_receipt_or_fails_closed(client, db_session):
    prepared = client.post("/api/portfolio/proposals", json=_entity()).json()
    ident = prepared["proposal_id"]
    url = f"/api/portfolio/proposals/{ident}/commit"
    body = {"digest": prepared["digest"]}
    posted = client.post(url, json=body).json()
    retried = client.post(url, json=body).json()
    assert retried["replayed"] and posted["effect_digest"] == retried["effect_digest"]
    row = db_session.get(m.Proposal, ident)
    row.committed_result = {**row.committed_result, "entity_id": 999}
    db_session.commit()
    refused = client.post(url, json=body)
    assert refused.status_code == 409
    assert refused.json()["detail"]["code"] == "receipt_integrity"
    assert client.get(f"/api/portfolio/proposals/{ident}").status_code == 409
    receipt = client.get("/api/portfolio/requests?key=same-key").json()
    assert receipt["result"]["entity_id"] == posted["entity_id"]
    assert (
        db_session.query(m.Entity).count()
        == db_session.query(m.RequestRecord).count()
        == 1
    )


def test_compact_batch_projection_preserves_authoritative_results():
    proof = {"text": "é" * 5000, "keep": 1, "nested": [{"record": 50}]}
    child = {
        "key": "child-1",
        "assessment": proof,
        "review_lifecycle": {"transitions": [{"detail": "note", "status": "open"}]},
        "result": {"nested": [1, 2, 3]},
    }
    batch = {"key": "batch", "results": [child], "replayed": True}
    original = deepcopy(batch)
    result = runtime.operation_result(batch, projection="compact")
    compact = result["results"][0]
    assert compact["proof_summaries"]["assessment"]["digest"] == service.digest(proof)
    assert compact["proof_summaries"]["assessment"]["summary"] == {"keep": 1}
    assert compact["effect_digest"] == service.digest(child)
    assert result["effect_digest"] == service.digest(
        {"key": "batch", "results": [child]}
    )
    compact["result"]["nested"].clear()
    assert (
        batch == original
        and "detail" not in compact["review_lifecycle"]["transitions"][0]
    )


def test_balance_keeps_each_split_and_uses_a_bounded_number_of_queries(db_session):
    db = db_session
    _, bank, _ = synthetic_observations(db, 30)
    prop = m.Property(code="UNIT", name="Synthetic unit")
    db.add(prop)
    db.flush()
    from app.models.transactions import TransactionLine

    original = (
        db.query(TransactionLine.id, m.JournalScope.event_id)
        .join(
            m.JournalScope,
            m.JournalScope.transaction_id == TransactionLine.transaction_id,
        )
        .filter(TransactionLine.account_id == bank)
        .order_by(TransactionLine.id)
        .first()
    )
    parent = None
    for day, n in [(3, 45), (4, 90), (4, 35)]:
        row = m.LineAllocation(
            line_id=original.id,
            event_id=original.event_id,
            date=date(2026, 1, day),
            components=[
                {"property_id": prop.id, "amount_cents": n, "item": "one"},
                {"property_id": None, "amount_cents": 100 - n},
            ],
            evidence="Synthetic split",
            supersedes_id=parent,
        )
        db.add(row)
        db.flush()
        parent = row.id
    prop_id = prop.id
    db.expire_all()
    assert service.balance(db, bank, date(2026, 1, 1)) == 0
    assert service.balance(db, bank, date(2026, 1, 2), property_id=prop_id) == 0
    assert service.balance(db, bank, date(2026, 1, 3), property_id=prop_id) == 45
    assert service.balance(db, bank, date(2026, 1, 4), item="one") == 35
    assert service.balance(db, bank) == sum(range(100, 130))
    calls = []

    def observe(*args):
        calls.append(args[2])

    event.listen(db.get_bind(), "before_cursor_execute", observe)
    try:
        assert service.balance(db, bank, property_id=prop_id, item="one") == 35
    finally:
        event.remove(db.get_bind(), "before_cursor_execute", observe)
    assert len(calls) == 2
    assert all("SELECT" in sql for sql in calls)


@pytest.mark.parametrize(
    "amount",
    [
        None,
        "0",
        "1.05",
        0.07,
        75,
        Decimal("-0.15"),
        Decimal("9999999999999.99"),
        Decimal("0.0099"),
    ],
)
def test_exact_cents_still_use_decimal_semantics(amount):
    assert service.cents(amount) == int(Decimal(str(amount or 0)) * 100)


@pytest.mark.parametrize(
    "name", ["account_id", "entity_id", "property_id", "observation_id", "event_id"]
)
def test_record_filter_with_invalid_ids_never_expands_to_the_whole_company(
    client, name
):
    for n in (0, -1, 2**63):
        assert (
            client.get("/api/portfolio/records/reviews", params={name: n}).status_code
            == 422
        )


def test_audit_limit_cannot_accidentally_load_the_entire_history(client):
    assert client.get("/api/audit?limit=-1").status_code == 422
    for field in ("offset", "record_id"):
        refused = client.get("/api/audit", params={field: 2**63})
        assert refused.status_code == 422
        detail = refused.json()["detail"][0]
        assert str(2**63 - 1) in detail["message"]
        assert detail["ctx"]["le"] == 2**63 - 1


def test_aggregate_footprints_match_page_level_results(db_session):
    result = storage_diagnostics(db_session)
    if result["dbstat_available"]:
        rows = db_session.execute(
            text(
                "SELECT name,count(*),sum(pgsize),sum(payload),sum(unused) FROM dbstat GROUP BY name"
            )
        )
        expected = {name: tuple(rest) for name, *rest in rows}
        assert {
            r["name"]: (
                r["pages"],
                r["allocated_bytes"],
                r["payload_bytes"],
                r["unused_bytes"],
            )
            for r in result["object_footprints"]
        } == expected


@pytest.mark.parametrize(
    ("path", "field"),
    [
        ("identity-mappings", "account_id"),
        ("identity-mappings", "property_id"),
        ("overview", "bank_id"),
        ("overview", "entity_id"),
        ("statements?start=2026-01-01&end=2026-01-31", "entity_id"),
        ("ownership-as-of?day=2026-01-01", "unit_id"),
        ("books-check", "entity_id"),
        ("reviews/1/shortage-assessment", "corrective_event_ids"),
        ("transaction-register", "account_ids"),
        ("observation-states", "ids"),
    ],
)
def test_bad_scope_cannot_turn_into_an_unfiltered_read(client, path, field):
    for value in (0, -1, 2**63):
        separator = "&" if "?" in path else "?"
        result = client.get(f"/api/portfolio/{path}{separator}{field}={value}")
        assert result.status_code == 422
        assert field in result.json()["detail"][0]["loc"]


def test_command_validation_never_echoes_an_invalid_discriminator():
    from typing import Annotated, Literal
    from pydantic import BaseModel, Field, TypeAdapter, ValidationError

    class First(BaseModel):
        kind: Literal["first"]

    class Second(BaseModel):
        kind: Literal["second"]

    adapter = TypeAdapter(Annotated[First | Second, Field(discriminator="kind")])
    with pytest.raises(ValidationError) as caught:
        adapter.validate_python({"kind": "private-value", "source": "private-text"})
    result = routes.error(caught.value)
    assert result.status_code == 422
    assert result.detail[0]["type"] == "union_tag_invalid"
    assert "private-" not in json.dumps(result.detail)


def test_dbstat_fallback_uses_individual_pages_only_on_older_builds(db_session):
    from app.portfolio.storage_diagnostics import _footprints
    from sqlalchemy.exc import OperationalError

    class IndividualPages:
        def exec_driver_sql(self, sql):
            if "aggregate=1" in sql:
                raise OperationalError(
                    sql, None, Exception("no such column: aggregate")
                )
            return db_session.connection().exec_driver_sql(sql)

    if storage_diagnostics(db_session)["dbstat_available"]:
        assert list(_footprints(IndividualPages())) == list(
            _footprints(db_session.connection())
        )


def test_ledger_migration_reuses_pk_pages_and_preserves_history(
    db_session, monkeypatch
):
    from migrations.versions import bb0011_ledger_indexes as upgrade

    conn = db_session.connection()
    monkeypatch.setattr(upgrade.op, "get_bind", lambda: conn)
    conn.exec_driver_sql("""INSERT INTO re_requests(key,digest,operation,result,actor)
            VALUES ('example', 'digest', 'test', '{"event_ids":[7,9]}', 'example')""")

    def indexes():
        return set(
            conn.exec_driver_sql(
                "SELECT name FROM sqlite_schema WHERE type='index'"
            ).scalars()
        )

    conn.exec_driver_sql(
        "INSERT INTO audit_log (table_name,record_id,action,username) "
        "VALUES ('example',123,'UPDATE','Operator')"
    )
    redundant = {f"ix_{table}_{column}" for table, column in upgrade._RETIRE}
    names = upgrade._LOOKUPS.keys() | upgrade._RECEIPTS.keys()
    for _ in range(2):
        upgrade.upgrade()
        assert names <= indexes()
        assert not redundant & indexes()
        assert conn.exec_driver_sql("PRAGMA integrity_check").scalar() == "ok"
    for _ in range(2):
        upgrade.downgrade()
        assert redundant <= indexes()
        assert not upgrade._RECEIPTS.keys() & indexes()
        assert upgrade._LOOKUPS.keys() <= indexes()
    # Never discard a custom index merely because its name matches.
    conn.exec_driver_sql("DROP INDEX ix_audit_log_id")
    conn.exec_driver_sql("CREATE INDEX ix_audit_log_id ON audit_log(action)")
    conn.exec_driver_sql("DROP INDEX ix_audit_log_username")
    conn.exec_driver_sql(
        "CREATE INDEX ix_audit_log_username ON audit_log(username COLLATE NOCASE)"
    )
    conn.exec_driver_sql("CREATE UNIQUE INDEX ix_re_receipt_event_id ON audit_log(id)")
    upgrade.upgrade()
    custom = {"ix_audit_log_id", "ix_audit_log_username", "ix_re_receipt_event_id"}
    assert custom <= indexes()
    upgrade.downgrade()
    assert custom <= indexes()
    assert (
        conn.exec_driver_sql(
            "SELECT username FROM audit_log WHERE table_name='example'"
        ).scalar_one()
        == "Operator"
    )
    assert (
        conn.exec_driver_sql(
            "SELECT result FROM re_requests WHERE key='example'"
        ).scalar_one()
        == '{"event_ids":[7,9]}'
    )


def test_proposal_commit_after_same_key_command_can_always_be_recovered(
    client, db_session
):
    command = {
        "operation": "create_property",
        "key": "property",
        "data": {"code": "UNIT", "name": "Example"},
    }
    request = client.post("/api/portfolio/proposals", json=command).json()
    ident = request["proposal_id"]
    path = f"/api/portfolio/proposals/{ident}"
    body = {"digest": request["digest"]}
    actual = client.post("/api/portfolio/commands", json=command).json()
    for _ in range(2):
        r = client.post(path + "/commit", json=body).json()
        assert r["replayed"] and r["effect_digest"] == actual["effect_digest"]
    row = db_session.get(m.Proposal, ident)
    assert "replayed" not in row.committed_result
    # Older versions could store a top-level transient marker on a replay.
    row.committed_result = {**row.committed_result, "replayed": True}
    db_session.commit()
    assert client.get(path).json()["result"]["effect_digest"] == actual["effect_digest"]
    r = client.post(path + "/commit", json=body).json()
    assert r["replayed"] and r["effect_digest"] == actual["effect_digest"]
    assert db_session.query(m.Property).count() == 1
    assert db_session.query(m.RequestRecord).count() == 1
