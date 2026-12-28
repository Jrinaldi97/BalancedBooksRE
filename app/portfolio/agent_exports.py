"""Compact registers and canonical continuation state with recoverable full proofs."""

import hashlib
import json
from urllib.parse import urlencode
from collections import defaultdict
from sqlalchemy import func, literal_column, Text
from sqlalchemy.orm import aliased

from app.portfolio import models as m
from app.portfolio.reports import read_snapshot
from app.portfolio.service import digest, fail, get
from app.portfolio.schemas import MAX_ID


def book_digest(db):
    return digest(list(db.query(m.Entity.id, m.Entity.revision).order_by(m.Entity.id)))


def review_register(
    db, after_id=0, limit=100, expected_book_digest=None, status=None, code=None
):
    if (
        type(after_id) is not int
        or not 0 <= after_id <= MAX_ID
        or type(limit) is not int
        or not 1 <= limit <= 200
    ):
        fail("export_bounds", "Choose a nonnegative cursor and 1 to 200 reviews")
    read_snapshot(db)
    revision = book_digest(db)
    if (after_id and not expected_book_digest) or (
        expected_book_digest and expected_book_digest != revision
    ):
        fail("stale_export", "Restart the register at the current book revision")
    query = db.query(m.ReviewItem).filter(m.ReviewItem.id > after_id)
    if status:
        query = query.filter(m.ReviewItem.status == status)
    if code:
        query = query.filter(m.ReviewItem.code == code)
    # Long resolutions can each contain an entire statement proof.
    # Keep only a small source window alongside the compact output.
    records = query.order_by(m.ReviewItem.id).limit(limit + 1).yield_per(8)
    more = False
    rows = []
    for row in records:
        if len(rows) == limit:
            more = True
            break
        raw = row.resolution or ""
        encoded = raw.encode()
        reason = None
        try:
            decoded = json.loads(raw)
            if isinstance(decoded, dict):
                reason = decoded.get("reason") or decoded.get("method")
        except (ValueError, TypeError):
            pass
        rows.append(
            {
                "review_id": row.id,
                "code": row.code,
                "status": row.status,
                "entity_id": row.entity_id,
                "observation_id": row.observation_id,
                "event_id": row.event_id,
                "resolved_event_id": row.resolved_event_id,
                "reason": str(reason)[:200] if reason else None,
                "detail_excerpt": row.detail[:240],
                "excerpt_only": True,
                "resolution_bytes": len(encoded),
                "resolution_sha256": hashlib.sha256(encoded).hexdigest(),
                "full_proof_ref": "/api/portfolio/proof?"
                + urlencode({"kind": "review", "identity": str(row.id)}),
                "source_verification": "Not inferred from database closure",
            }
        )
    return {
        "book_digest": revision,
        "rows": rows,
        "complete": not more,
        "next_after_id": rows[-1]["review_id"] if more else None,
    }


def proof_page(db, kind, identity, offset=0, limit=8192, expected_digest=None):
    if (
        type(offset) is not int
        or offset < 0
        or type(limit) is not int
        or not 1 <= limit <= 32768
    ):
        fail(
            "proof_bounds",
            "Use nonnegative character offsets and at most 32768 characters",
        )
    read_snapshot(db)
    if kind == "request":
        raw = json.dumps(
            get(db, m.RequestRecord, identity).result,
            sort_keys=True,
            separators=(",", ":"),
        )
    elif kind in {"proposal", "review"}:
        try:
            ident = int(identity)
        except (TypeError, ValueError):
            fail("proof_identity", "Use a numeric proposal or review ID")
        if not 1 <= ident <= MAX_ID:
            fail("proof_identity", "Use a positive proposal or review ID in range")
        if kind == "proposal":
            projection = db.query(m.Proposal.preview).filter_by(id=ident).first()
            if projection is None:
                fail("not_found", f"Proposal {ident} does not exist")
            raw = json.dumps(projection.preview, sort_keys=True, separators=(",", ":"))
        else:
            raw = get(db, m.ReviewItem, ident).resolution or ""
    else:
        fail("proof_kind", "Choose request, proposal or review proof")
    encoded = raw.encode()
    proof_digest = hashlib.sha256(encoded).hexdigest()
    if (offset and not expected_digest) or (
        expected_digest and expected_digest != proof_digest
    ):
        fail(
            "stale_proof",
            "The proof changed or the cursor is unbound; start from offset zero",
        )
    if offset > len(raw):
        fail("proof_bounds", "Offset exceeds the proof length")
    end = min(len(raw), offset + limit)
    return {
        "kind": kind,
        "identity": identity,
        "sha256": proof_digest,
        "total_chars": len(raw),
        "total_bytes": len(encoded),
        "offset": offset,
        "text": raw[offset:end],
        "next_offset": end if end < len(raw) else None,
        "complete": end == len(raw),
        "encoding": "UTF-8; offsets count Unicode characters",
    }


def run_manifest(db, keys):
    from app.portfolio.operations import operation_status
    from app.portfolio.operation_models import OperationVerification

    if (
        not isinstance(keys, list)
        or not 1 <= len(keys) <= 200
        or any(not isinstance(key, str) or not 1 <= len(key) <= 120 for key in keys)
        or len(set(keys)) != len(keys)
    ):
        fail("manifest_keys", "Choose 1 to 200 unique exact operation keys")
    read_snapshot(db)
    revision = book_digest(db)
    current_revisions = {
        str(e.id): e.revision for e in db.query(m.Entity.id, m.Entity.revision)
    }
    # Compute full effect digests without collecting as many as 200
    # decoded batch results. Only the compact manifest fields survive.
    request = m.RequestRecord
    receipts = {}
    by_key = {}
    for receipt in (
        db.query(request.key, request.operation, request.digest, request.result)
        .filter(request.key.in_(keys))
        .yield_per(1)
    ):
        by_key[receipt.key] = sorted(
            set(
                receipt.result.get("review_lifecycle", {}).get(
                    "preexisting_closed_ids", []
                )
            )
            | set(receipt.result.get("resolved_review_ids", []))
        )
        receipts[receipt.key] = {
            "body_digest": receipt.digest,
            "effect_digest": digest(
                {k: v for k, v in receipt.result.items() if k != "replayed"}
            ),
            "operation": receipt.operation,
        }
    proposals = {key: [] for key in keys}
    # Keep the JSON path literal on SQLite so the lookup can use the
    # expression index. Never decode a preview or a full result for status.
    request_key = (
        func.json_extract(m.Proposal.request, literal_column("'$.key'"))
        if db.get_bind().dialect.name == "sqlite"
        else m.Proposal.request["key"].as_string()
    )
    committed = m.Proposal.committed_result
    for row in (
        db.query(
            m.Proposal.id,
            m.Proposal.digest,
            m.Proposal.revisions,
            request_key.label("request_key"),
            (
                committed.is_not(None) & committed.cast(Text).notin_(("null", "{}"))
            ).label("committed"),
        )
        .filter(request_key.in_(keys))
        .order_by(m.Proposal.id)
    ):
        proposals[row.request_key].append(
            {
                "proposal_id": row.id,
                "digest": row.digest,
                "state": (
                    "committed"
                    if row.committed
                    else "stale" if row.revisions != current_revisions else "prepared"
                ),
            }
        )
    # A manifest requires current status only, including current attestations
    # outside the compact history window. Fetch both dimensions in batches.
    review_ids = sorted({rid for ids in by_key.values() for rid in ids})
    reviews = {}
    for start in range(0, len(review_ids), 500):
        for row in db.query(
            m.ReviewItem.id, m.ReviewItem.status, m.ReviewItem.resolved_event_id
        ).filter(m.ReviewItem.id.in_(review_ids[start : start + 500])):
            reviews[row.id] = {
                "review_id": row.id,
                "status": row.status,
                "resolved_event_id": row.resolved_event_id,
            }
    attestations = defaultdict(list)
    if receipts:
        v = OperationVerification
        successor = aliased(v)
        superseded = (
            db.query(successor.id)
            .filter(successor.key == v.key, successor.supersedes_id == v.id)
            .exists()
        )
        for row in (
            db.query(
                v.id,
                v.key,
                v.scope,
                v.status,
                v.effect_digest,
                v.proof_reference,
                v.source_documents,
            )
            .filter(v.key.in_(receipts), ~superseded)
            .order_by(v.id)
        ):
            entry = dict(row._mapping)
            attestations[entry.pop("key")].append(entry)
    durable_by_key = (
        {
            row.key: row
            for row in db.query(m.AgentOperation.key, m.AgentOperation.digest).filter(
                m.AgentOperation.key.in_(set(keys) - receipts.keys())
            )
        }
        if len(keys) > len(receipts)
        else {}
    )
    rows = []
    for key in keys:
        receipt = receipts.get(key)
        if receipt:
            rows.append(
                {
                    "key": key,
                    "state": "committed",
                    **receipt,
                    "proposals": proposals[key],
                    "review_states": [
                        dict(reviews[rid]) for rid in by_key[key] if rid in reviews
                    ],
                    "attestations": attestations[key],
                    "full_result_ref": "/api/portfolio/requests?"
                    + urlencode({"key": key}),
                }
            )
        else:
            durable = durable_by_key.get(key)
            status = operation_status(db, key, "compact") if durable else None
            rows.append(
                {
                    "key": key,
                    "state": (
                        status["execution_state"]
                        if status
                        else (
                            proposals[key][-1]["state"]
                            if proposals[key]
                            else "not_found"
                        )
                    ),
                    "body_digest": durable.digest if durable else None,
                    "proposals": proposals[key],
                    "durable_status": status,
                }
            )
    return {
        "manifest_version": 1,
        "book_digest": revision,
        "operations": rows,
        "authority": "Current native receipts and review states supersede intermediate prepared notes. Missing receipts do not prove an in-flight operation stopped.",
        "verification_scope": "Reviewer attestations are separate from execution and are not automatic external evidence certification.",
    }
