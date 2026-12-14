"""Preserve accounting output, audit snapshots and proof recovery under load."""

from datetime import date
import json

import pytest
from sqlalchemy import event, text

from app.models.audit import AuditLog
from app.portfolio import models as m, reports
from app.portfolio.agent_exports import run_manifest, proof_page
from app.portfolio.ledger_snapshot import LedgerSnapshot
from app.portfolio.proof_storage import AuditSnapshotJSON, ProposalJSON
from app.portfolio.service import digest
from tests.test_portfolio_runtime import synthetic_observations


def test_large_proposal_receipt_replay_and_audit_round_trip(client, db_session):
    db = db_session
    _, _, ids = synthetic_observations(db)
    command = dict(
        key="synthetic-proof",
        operation="record_transaction_research",
        data=dict(
            observation_id=ids[0],
            kind="confirmed_fact",
            description="Exact synthetic proof 🏠 with control\tand newline\n" * 900,
            confidence="high",
            sources=[dict(kind="check_front", reference="Synthetic scan")],
        ),
    )
    prepared = client.post("/api/portfolio/proposals", json=command)
    assert prepared.status_code == 200, prepared.text
    preview = prepared.json()
    ident = preview["proposal_id"]
    path = f"/api/portfolio/proposals/{ident}"
    db.expire_all()
    assert client.get(path).json() == preview
    commit = client.post(path + "/commit", json=dict(digest=preview["digest"]))
    assert commit.status_code == 200, commit.text
    db.expire_all()
    row = db.get(m.Proposal, ident)
    assert {key: row.request[key] for key in command} == command
    assert (
        row.committed_result["record"]["payload"]["description"]
        == command["data"]["description"]
    )
    assert row.digest == digest(
        dict(request=row.request, revisions=row.revisions, preview=row.preview)
    )
    assert proof_page(db, "proposal", str(ident))["sha256"] == digest(row.preview)
    assert (
        run_manifest(db, [command["key"]])["operations"][0]["proposals"][0]["state"]
        == "committed"
    )
    replay = client.post(path + "/commit", json=dict(digest=preview["digest"])).json()
    assert (
        replay["replayed"] and replay["effect_digest"] == commit.json()["effect_digest"]
    )
    assert db.query(m.ResearchRecord).count() == 1
    assert db.get(m.RequestRecord, command["key"]).result == row.committed_result
    raw = db.execute(
        text("SELECT preview,committed_result FROM re_proposals WHERE id=:id"),
        dict(id=ident),
    ).one()
    for packed, original in zip(raw, [row.preview, row.committed_result]):
        assert len(packed) < len(json.dumps(original)) // 2
        assert "_bbre_proof_zlib_v1" in packed
    snapshots = (
        db.query(AuditLog)
        .filter_by(table_name="re_proposals", record_id=ident)
        .order_by(AuditLog.id)
        .all()
    )
    assert [s.action for s in snapshots] == ["INSERT", "UPDATE"]
    assert snapshots[0].new_values["preview"] == str(row.preview)
    assert snapshots[1].new_values["committed_result"] == str(row.committed_result)
    for s in snapshots:
        raw = db.execute(
            text("SELECT new_values FROM audit_log WHERE id=:id"), dict(id=s.id)
        ).scalar_one()
        assert len(raw) < len(json.dumps(s.new_values)) // 2
    assert (
        "_bbre_proof_zlib_v1"
        not in client.get("/api/audit", params={"table_name": "re_proposals"}).text
    )


def test_small_legacy_and_unrelated_audit_json_are_read_without_rewriting():
    codec = ProposalJSON()
    payload = {"result": {"nested": {"_bbre_proof_zlib_v1": "untrusted"}}, "events": []}
    assert codec.process_bind_param(payload, None) == payload
    assert codec.process_result_value(payload, None) == payload
    other = {"employee_id": 42, "notes": "x" * 10240}
    assert AuditSnapshotJSON().process_bind_param(other, None) == other
    legacy = {"large": "no conversion on read" * 2048}
    assert codec.process_result_value(legacy, None) == legacy


def test_corrupt_compressed_proof_fails_closed():
    codec = ProposalJSON()
    original = {"result": {"nested": "x" * 20000}}
    packed = codec.process_bind_param(original, None)
    assert codec.process_result_value(packed, None) == original
    for change in [
        {"bytes": 0},
        {"bytes": 8192},
        {"bytes": 2**50},
        {"sha256": "0" * 64},
        {"_bbre_proof_zlib_v1": "bad base64"},
        {"_bbre_proof_zlib_v1": packed["_bbre_proof_zlib_v1"][:-4]},
    ]:
        with pytest.raises(ValueError, match="Cannot verify"):
            codec.process_result_value({**packed, **change}, None)


def test_property_filter_follows_incoming_and_departing_allocations(db_session):
    db = db_session
    _, bank, ids = synthetic_observations(db)
    prop = m.Property(name="Example", code="PROP")
    db.add(prop)
    db.flush()
    line = next(r for r in reports.ledger(db, date.max) if r["account_id"] == bank)
    previous = None
    for day, property_id in [(2, prop.id), (3, None), (4, prop.id)]:
        allocation = m.LineAllocation(
            line_id=line["line_id"],
            event_id=line["event_id"],
            date=date(2026, 1, day),
            components=[
                {"amount_cents": line["debit_cents"], "property_id": property_id}
            ],
            evidence="Synthetic revision",
            supersedes_id=previous,
        )
        db.add(allocation)
        db.flush()
        previous = allocation.id
    for day in [1, 2, 3, 4]:
        cutoff = date(2026, 1, day)
        expected = [
            r for r in reports.ledger(db, cutoff) if r.get("property_id") == prop.id
        ]
        assert reports.ledger(db, cutoff, property_id=prop.id) == expected
        assert len(expected) == (day in (2, 4))
    snapshot = LedgerSnapshot(db, date.max)
    initial = (len(snapshot.allocations), len(snapshot.classifications))
    snapshot.project(date.max)
    assert initial == (len(snapshot.allocations), len(snapshot.classifications))
    assert "rows_by_event" not in snapshot.__dict__


def test_queries_do_not_scale_per_line_or_per_receipt(db_session):
    db = db_session
    entity, bank, ids = synthetic_observations(db, 40)
    keys = [row.key for row in db.query(m.RequestRecord.key)]
    queries = []

    def count(*args):
        queries.append(args[2])

    event.listen(db.get_bind(), "before_cursor_execute", count)
    try:
        manifest = run_manifest(db, keys)
        assert [r["key"] for r in manifest["operations"]] == keys
        assert len(queries) <= 9
        assert not any("re_proposals.preview" in q for q in queries)
        queries.clear()
        report = reports.statements(db, date(2026, 1, 1), date(2026, 1, 31), [entity])
        assert report["cash_flows"]["ending_cents"] == sum(range(100, 140))
        assert len(queries) <= 18
        assert not any("re_review_items.resolution" in q for q in queries)
    finally:
        event.remove(db.get_bind(), "before_cursor_execute", count)
