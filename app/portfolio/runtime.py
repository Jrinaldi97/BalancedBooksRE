"""Bounded agent response projections and optional connection preconditions."""

from copy import deepcopy
from functools import lru_cache
from hashlib import sha256
from pathlib import Path
import sys
import json
import uuid
from typing import Literal
from pydantic import Field
from app.portfolio import schemas as s

Projection = Literal["full", "compact"]


class ConnectionExpectation(s.Input):
    company_session_id: str | None = Field(default=None, min_length=1, max_length=200)
    command_schema_digest: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    source_tree_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    executable_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


class CommandInput(s.Command):
    expected_connection: ConnectionExpectation | None = None


class CommitInput(s.Input):
    digest: str
    expected_connection: ConnectionExpectation | None = None


def _build_identity():
    frozen = bool(getattr(sys, "frozen", False))
    result = {
        "mode": "packaged" if frozen else "source",
        "process_instance_id": uuid.uuid4().hex,
        "source_tree_sha256": None,
        "executable_sha256": None,
        "identity_scope": "Process startup file snapshot; not a signature or deployment attestation.",
    }
    try:
        manifest_path = Path(__file__).with_name("build_manifest.json")
        if manifest_path.is_file() and manifest_path.stat().st_size <= 16384:
            manifest = json.loads(manifest_path.read_text())
            if isinstance(manifest, dict):
                result["manifest"] = {
                    key: manifest[key]
                    for key in (
                        "source_commit",
                        "repository_tree",
                        "bundle_inputs_sha256",
                        "public_plugin_sha256",
                        "source_tree_sha256",
                        "built_at",
                        "dirty",
                    )
                    if key in manifest and isinstance(manifest[key], (str, bool))
                }
                result["manifest_scope"] = (
                    "Build-supplied metadata; executable hash is computed independently."
                )
        if frozen:
            with open(sys.executable, "rb") as stream:
                digest = sha256()
                for block in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(block)
            result["executable_sha256"] = digest.hexdigest()
        else:
            root = Path(__file__).resolve().parents[1]
            digest = sha256()
            for path in sorted(root.rglob("*.py")):
                digest.update(path.relative_to(root).as_posix().encode() + b"\0")
                digest.update(sha256(path.read_bytes()).digest())
            result["source_tree_sha256"] = digest.hexdigest()
    except (OSError, ValueError):
        result["identity_scope"] = (
            "Build files unavailable; exact build binding is unavailable."
        )
    return result


# Read once while routes load, rather than claiming a later disk edit changed
# the application already running in this process.
BUILD_IDENTITY = _build_identity()


@lru_cache(maxsize=1)
def _session_lookup():
    from sqlalchemy import select
    from app.models.settings import Settings
    from app.services.auth import COMPANY_SESSION_SETTING

    return select(Settings.value).where(Settings.key == COMPANY_SESSION_SETTING)


def company_session_id(db):
    # Read the current scalar even if a Settings instance is already loaded.
    # An old ORM identity must never satisfy the write precondition.
    return db.execute(_session_lookup()).scalar_one_or_none()


def connection_binding(session_id, schema_digest):
    """Bind to the running build hash, never a build manifest's assertion."""
    return {
        "company_session_id": session_id,
        "command_schema_digest": schema_digest,
        **{
            key: BUILD_IDENTITY[key]
            for key in ("source_tree_sha256", "executable_sha256")
            if BUILD_IDENTITY[key]
        },
    }


def check_connection(db, expected, schema_digest):
    from app.portfolio.service import Problem

    if expected is None:
        return
    current = {
        "company_session_id": company_session_id(db),
        "command_schema_digest": (
            schema_digest()
            if callable(schema_digest) and expected.command_schema_digest is not None
            else schema_digest
        ),
        "source_tree_sha256": BUILD_IDENTITY["source_tree_sha256"],
        "executable_sha256": BUILD_IDENTITY["executable_sha256"],
    }
    mismatches = [
        field
        for field, value in expected.model_dump(exclude_none=True).items()
        if current[field] != value
    ]
    if mismatches:
        raise Problem(
            "connection_precondition_failed",
            "Company or application contract changed; read context and reassess before retrying",
            {"mismatched_fields": mismatches, "required_action": "refresh_context"},
        )


def _omit(record, keys, path, omitted):
    for key in keys:
        if key in record:
            del record[key]
            omitted.append(path + "/" + key)


def _mark_projection(result, omitted, reference):
    result["projection"] = "compact"
    result["omitted_fields"] = sorted(omitted)
    result["full_result_ref"] = reference
    return result


def compact_page(result, endpoint, omitted, after_id, limit, **filters):
    """Bind even the first full-page link to the revision that produced it."""
    from urllib.parse import urlencode

    params = {
        "after_id": after_id,
        "limit": limit,
        "expected_book_digest": result["book_digest"],
        **{k: v for k, v in filters.items() if v is not None},
    }
    # An empty scope cannot be expressed as a query string. Never return a
    # link that could expand it to the entire book.
    if any(value == [] for value in params.values()):
        raise ValueError("Cannot construct an unscoped page reference")
    reference = f"/api/portfolio/{endpoint}?" + urlencode(params, doseq=True)
    return _mark_projection(result, omitted, reference)


def _project_reviews(result, key, omitted):
    reviews = [review.copy() for review in result[key]]
    result[key] = reviews
    for i, review in enumerate(reviews):
        _omit(review, ("detail", "resolution"), f"{key}/{i}", omitted)


def project_state(state, projection):
    if projection == "full":
        return state
    # Raw evidence may dwarf the retained fields. Remove it from shallow
    # copies before taking the independent copy of this response.
    result = {**state, "observation": state["observation"].copy()}
    omitted = []
    _omit(result["observation"], ("source",), "observation", omitted)
    _project_reviews(result, "reviews", omitted)
    # Retain every financial component and both basis residuals; the digest is
    # always the full state digest, not a digest of the shortened response.
    return _mark_projection(
        deepcopy(result),
        omitted,
        f"/api/portfolio/observations/{state['observation']['id']}/state?as_of={state['as_of']}",
    )


def project_event(detail, projection):
    if projection == "full":
        return detail
    result = {**detail, "event": detail["event"].copy()}
    omitted = []
    _omit(result["event"], ("source", "rationale"), "event", omitted)
    for collection in ("reviews_created", "reviews_resolved"):
        if collection in result:
            _project_reviews(result, collection, omitted)
    return _mark_projection(
        deepcopy(result), omitted, f"/api/portfolio/events/{detail['event']['id']}"
    )


def empty_verification():
    return {
        "external_evidence": "not_recorded",
        "latest_attestations": [],
        "history": [],
        "automated_external_validation": False,
        "note": "Reviewer attestations bind the exact committed effects and registered source hashes; the application does not independently fetch or certify external evidence.",
    }


def compact_proofs(output, omitted):
    """Keep exact proof identity and scalar findings; recover full nested evidence."""
    for key in (
        "assessment",
        "allocation_causal_proof",
        "restoration_receipt",
        "obligation_support",
    ):
        value = output.get(key)
        if value is None:
            continue
        encoded = json.dumps(
            value, default=str, separators=(",", ":"), sort_keys=True
        ).encode()
        size = len(encoded)
        if size <= 4096:
            continue
        summary = {}
        if isinstance(value, dict):
            summary = {
                name: item
                for name, item in value.items()
                if item is None
                or isinstance(item, (int, bool))
                or (isinstance(item, str) and len(item) <= 200)
            }
        output.setdefault("proof_summaries", {})[key] = {
            "digest": sha256(encoded).hexdigest(),
            "json_bytes": size,
            "item_count": len(value),
            "summary": summary,
        }
        _omit(output, (key,), "", omitted)


def effect_digest(result):
    from app.portfolio.service import digest

    return digest({k: v for k, v in result.items() if k != "replayed"})


def operation_result(result, execution_state="committed", projection="full"):
    """API boundary states: call 'committed' only after the transaction commits."""
    from urllib.parse import urlencode

    # Keep one independent copy of the fields we actually return. In large
    # batches, copying every child at both levels doubled peak memory.
    output = {k: v for k, v in result.items() if k != "results"}
    omitted = []
    if projection == "compact":
        if "proof_summaries" in output:
            output["proof_summaries"] = dict(output["proof_summaries"])
        compact_proofs(output, omitted)
    output = deepcopy(output)
    output["execution_state"] = execution_state
    output["verification"] = empty_verification()
    if "results" in result:
        output["results"] = [
            operation_result(child, execution_state, projection)
            for child in result["results"]
        ]
    output["effect_digest"] = effect_digest(result)
    if projection == "compact":
        for i, transition in enumerate(
            output.get("review_lifecycle", {}).get("transitions", [])
        ):
            _omit(transition, ("detail",), f"review_lifecycle/transitions/{i}", omitted)
        _mark_projection(
            output,
            omitted,
            "/api/portfolio/requests?" + urlencode({"key": output["key"]}),
        )
    return output


def proposal_result(proposal, projection="full"):
    preview = proposal.preview
    projected = {
        "result": operation_result(preview["result"], "prepared", projection),
        "events": [project_event(item, projection) for item in preview["events"]],
    }
    reference = f"/api/portfolio/proposals/{proposal.id}"
    if projection == "compact":

        def preview_reference(value):
            if isinstance(value, dict):
                if "full_result_ref" in value:
                    value["full_result_ref"] = reference
                for child in value.values():
                    preview_reference(child)
            elif isinstance(value, list):
                for child in value:
                    preview_reference(child)

        preview_reference(projected)
    return {
        "proposal_id": proposal.id,
        "digest": proposal.digest,
        "preview": projected,
        "preview_ids_are_provisional": True,
        "committed": bool(proposal.committed_result),
        "execution_state": "committed" if proposal.committed_result else "prepared",
        "verification": {"external_evidence": "not_recorded"},
        **(
            {
                "result": operation_result(
                    proposal.committed_result, projection=projection
                )
            }
            if proposal.committed_result
            else {}
        ),
    }
