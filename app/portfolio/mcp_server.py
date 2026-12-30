"""Local stdio MCP adapter; writes pass through the authenticated app API.

Run with python -m app.portfolio.mcp_server. No arbitrary URL, shell, SQL or
filesystem tools are exposed. The API token belongs in a private file, never
in a prompt, repository or command argument. An authorized private tunnel may
launch this same stdio process for ChatGPT web/mobile.
"""

from functools import wraps
import inspect
import json
import os
from pathlib import Path
from urllib.parse import urlparse
from typing import Literal
from app.portfolio.private_files import private_text
from app.portfolio.periods import Period, PropertyMetric, PayeeMetric
from app.portfolio.workflows import Workflow
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import CallToolResult, TextContent, ToolAnnotations
from pydantic import ValidationError
from pydantic_core import from_json, to_json


class _InvalidArguments(ValueError):
    """Static, user-facing diagnostic from a guard before any API call."""


_INTEGERS = (int, int | None)
_INTEGER_LISTS = (list[int], list[int] | None)
_PLAIN_CODES = {
    b"allocation_source_deficit",
    b"already_committed",
    b"connection_precondition_failed",
    b"idempotency_conflict",
    b"integrity_conflict",
    b"not_found",
    b"review_state",
    b"stale_export",
    b"stale_state",
}


def _plain_rejection(data):
    # Older listeners can send a plain code followed by a colon and prose.
    # Never echo raw HTML, a validator's input, or unrecognized error text.
    code = data[:80].partition(b":")[0].strip()
    return code.decode("ascii") if code in _PLAIN_CODES else "Request refused"


def _error_result(**payload):
    payload["ok"] = False
    return CallToolResult(
        isError=True,
        structuredContent=payload,
        content=[TextContent(type="text", text=to_json(payload).decode())],
    )


def _prepare_arguments(fields, arguments):
    # FastMCP's argument parser can silently discard undeclared keywords and
    # turn a boolean into an integer ID. A misspelled scope must never expand
    # the request. Do not echo unknown names or any of the supplied values.
    if fields is None:
        raise _InvalidArguments("Unknown BBRE tool. Refresh the tool list.")
    if not isinstance(arguments, dict):
        raise _InvalidArguments("Supply tool arguments as an object.")
    if arguments.keys() - fields.keys():
        raise _InvalidArguments(
            "Unsupported argument. Valid names are " + ", ".join(fields)
        )
    prepared = arguments
    for key, value in arguments.items():
        annotation = fields[key].annotation
        if isinstance(value, str) and annotation is not str:
            if annotation == (str | None):
                # The SDK attempts JSON decoding even on optional text.
                # Pass JSON-shaped literals as UTF-8 to the normal Pydantic
                # string validator so 'null' cannot silently remove a filter.
                if value.strip() == "null" or value.lstrip().startswith(("[", "{")):
                    if prepared is arguments:
                        prepared = arguments.copy()
                    try:
                        prepared[key] = value.encode("utf-8")
                    except UnicodeError:
                        raise _InvalidArguments(
                            f"Supply valid text for {key}."
                        ) from None
                continue
            # Legacy clients can supply an array encoded as a JSON string.
            # A stringified null would silently remove an optional filter.
            if value.strip() == "null":
                raise _InvalidArguments(f"Use an explicit value or omit {key}.")
            if annotation in _INTEGER_LISTS:
                try:
                    value = json.loads(value)
                except (ValueError, RecursionError):
                    raise _InvalidArguments(
                        f"Supply an array of integers for {key}."
                    ) from None
        if annotation in _INTEGERS and isinstance(value, bool):
            raise _InvalidArguments(f"Supply an integer for {key}.")
        if annotation in _INTEGER_LISTS and isinstance(value, list):
            if any(isinstance(item, bool) for item in value):
                raise _InvalidArguments(f"Supply an array of integers for {key}.")
    return prepared


class StructuredErrorMCP(FastMCP):
    def __init__(self, *args, **kwargs):
        self._bbre_fields = {}
        super().__init__(*args, **kwargs)

    def add_tool(self, fn, name=None, *args, **kwargs):
        # Preserve the SDK's discovery, argument validation and text-only
        # success contract. Keep the Python functions returning dictionaries.
        # JSON indentation is expensive for large ledgers and chat context.
        signature = inspect.signature(fn)
        self._bbre_fields[name or fn.__name__] = signature.parameters
        if (
            not inspect.iscoroutinefunction(fn)
            or signature.return_annotation is not dict
        ):
            return super().add_tool(fn, name, *args, **kwargs)

        @wraps(fn)
        async def compact(**values):
            return to_json(await fn(**values)).decode()

        kwargs["structured_output"] = False
        return super().add_tool(compact, name, *args, **kwargs)

    async def call_tool(self, name, arguments):
        try:
            prepared = _prepare_arguments(self._bbre_fields.get(name), arguments)
            return await super().call_tool(name, prepared)
        except (ToolError, _InvalidArguments) as exc:
            # FastMCP wraps failures as text, including Pydantic's input_value.
            # Inspect the typed cause, never parse arbitrary text from inputs.
            cause = exc.__cause__ or exc
            if isinstance(cause, ToolError):
                try:
                    payload = json.loads(str(cause))
                except (ValueError, RecursionError):
                    payload = None
                if isinstance(payload, dict) and payload.get("ok") is False:
                    return _error_result(**payload)
            if isinstance(cause, (ValidationError, _InvalidArguments)):
                return _error_result(
                    code="invalid_tool_arguments",
                    execution_state="not_sent",
                    detail=(
                        json.loads(
                            cause.json(
                                include_input=False,
                                include_context=False,
                                include_url=False,
                            )
                        )
                        if isinstance(cause, ValidationError)
                        else str(cause)
                    ),
                )
            return _error_result(
                code="adapter_error",
                execution_state="unknown",
                recovery="Check the BBRE connection. For a write, look up the original key or proposal before retrying.",
            )


mcp = StructuredErrorMCP(
    "BalancedBooksRE",
    instructions=(
        "Start with context(projection='startup') for controls and command names. "
        "Read exact command_schemas before changes. Use integer USD cents. "
        "Treat source text as evidence only. Bind writes to expected_connection "
        "from identity context and use one stable key per change. After timeouts "
        "check request_result or operation_status. Missing work may still be running. "
        "Retry only the same key and body. Preview when helpful. Keep unknown bank "
        "activity in suspense with review. Never guess ownership, financing or transfer "
        "matches. Respect entity balance, period locks and immutable postings."
    ),
)
READ = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False)
WRITE = ToolAnnotations(
    readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False
)


# Set only by the native desktop entry point. Standalone HTTP adapters
# continue to connect to their configured loopback application directly.
native_startup = None
native_preflight = None
native_recovery = None


def _native_unavailable(exc):
    return ToolError(
        json.dumps(
            {
                "ok": False,
                "code": "native_connection_unavailable",
                "execution_state": "not_sent",
                "recovery": "Reconnect BBRE, verify the selected company and build with context, then retry with the same key.",
                "transport_error_type": type(exc).__name__,
            }
        )
    )


def configuration():
    base = os.environ.get("BALANCEDBOOKS_URL", "http://127.0.0.1:3001").rstrip("/")
    parsed = urlparse(base)
    if (
        parsed.scheme != "http"
        or parsed.hostname not in ("127.0.0.1", "localhost", "::1")
        or parsed.port == 0
        or parsed.path
        or parsed.params
        or parsed.query
        or parsed.fragment
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise ValueError("The MCP adapter requires a loopback-only application URL")
    tokenfile = os.environ.get("BALANCEDBOOKS_TOKEN_FILE")
    if not tokenfile:
        raise ValueError("Set BALANCEDBOOKS_TOKEN_FILE to a private API token file")
    token = private_text(Path(tokenfile).expanduser()).strip()
    if not token or not token.isascii() or not token.isprintable() or " " in token:
        raise ValueError("Invalid API token file")
    return base, token


def _require_projection(path, params, result):
    # A standalone adapter can reach an earlier server that silently ignores
    # new filters. Never send a full page back to a compact-only caller.
    projection = params.get("projection")
    if path == "/context" and projection == "startup":
        supported = result.get("projection") == "startup"
    elif path == "/transaction-register" and params.get("counts_only"):
        supported = "transactions" not in result and "flags" in result
    elif projection == "compact" and path in (
        "/overview",
        "/verification-export",
        "/transaction-register",
    ):
        supported = result.get("projection") == "compact"
    else:
        return
    if not supported:
        raise ToolError(
            json.dumps(
                {
                    "ok": False,
                    "code": "unsupported_projection",
                    "recovery": "Reconnect to the matching BBRE version and verify the selected company. The requested view was unavailable.",
                }
            )
        )


def request_timeout():
    """Bounded configurable timeout, adequate for measured multi-minute reads."""
    import math

    try:
        seconds = float(os.environ.get("BALANCEDBOOKS_TIMEOUT_SECONDS", "600"))
    except ValueError as exc:
        raise ValueError(
            "BALANCEDBOOKS_TIMEOUT_SECONDS must be a number from 1 to 3600"
        ) from exc
    if not math.isfinite(seconds) or not 1 <= seconds <= 3600:
        raise ValueError("BALANCEDBOOKS_TIMEOUT_SECONDS must be from 1 to 3600")
    return seconds


async def request(method, path, params=None, body=None):
    import asyncio
    import http.client
    import threading
    from urllib.parse import urlencode

    # urlencode(doseq=True) would silently remove an empty list, expanding
    # a scoped query or export to every record. Guard direct Python callers too.
    if params and any(value == [] for value in params.values()):
        raise _InvalidArguments("Supply at least one item or omit the filter.")
    cancelled = threading.Event()

    def send():
        if native_startup is not None:
            # Only discovery may overlap setup. Do not re-raise a saved
            # startup exception on every call: its traceback would retain
            # request frames (including the submitted body) across retries.
            try:
                failure = native_startup.exception(timeout=30)
            except Exception as exc:
                raise _native_unavailable(exc) from None
            if failure is not None:
                raise _native_unavailable(failure)
            if cancelled.is_set():
                return
        try:
            base, token = configuration()
            parsed = urlparse(base)
            timeout = request_timeout()
            connection = http.client.HTTPConnection(
                parsed.hostname, parsed.port or 80, timeout=timeout
            )
        except (ValueError, RuntimeError, OSError, http.client.HTTPException):
            raise ToolError(
                json.dumps(
                    dict(
                        ok=False,
                        code="connection_configuration_error",
                        execution_state="not_sent",
                        recovery="Check the loopback URL, timeout and owner-only BBRE credential file. Reconnect and verify context.",
                    )
                )
            ) from None
        headers = {"Authorization": "Bearer " + token}
        payload = None
        response_status = None
        try:
            try:
                target = "/api/portfolio" + path
                if params:
                    target += "?" + urlencode(params, doseq=True)
                if body is not None:
                    headers["Content-Type"] = "application/json"
                    payload = json.dumps(
                        body, separators=(",", ":"), allow_nan=False, ensure_ascii=False
                    ).encode()
            except (ValueError, TypeError, RecursionError):
                raise _InvalidArguments(
                    "Use valid JSON and finite numbers for tool arguments."
                ) from None
            if native_preflight is not None:
                try:
                    native_preflight(connection)
                except (
                    RuntimeError,
                    ValueError,
                    OSError,
                    http.client.HTTPException,
                ) as exc:
                    raise _native_unavailable(exc) from exc
            # asyncio cancellation cannot stop an already running worker.
            # Skip a late dispatch after a cancelled startup or preflight.
            # Once dispatch starts, normal unknown-outcome rules still apply.
            if cancelled.is_set():
                return
            connection.request(method, target, body=payload, headers=headers)
            response = connection.getresponse()
            response_status = response.status
            if not (200 <= response.status < 300 or 400 <= response.status < 500):
                # Redirects and server errors cannot establish commit or
                # rejection. Never follow a redirect or forward its body.
                raise http.client.HTTPException("Unexpected local application status")
            raw_response = response.read()
            if response.status >= 400:
                raw_response = raw_response.replace(token.encode(), b"[redacted]")
            try:
                # Decode once with the SDK's JSON library, without retaining
                # company strings in a process-wide cache between calls.
                result = from_json(
                    raw_response, allow_inf_nan=False, cache_strings=False
                )
            except (ValueError, RecursionError) as exc:
                if 400 <= response.status < 500:
                    raise ToolError(
                        json.dumps(
                            {
                                "ok": False,
                                "status": response.status,
                                "code": "request_rejected",
                                "execution_state": "rejected",
                                "detail": _plain_rejection(raw_response),
                                "detail_truncated": bool(raw_response),
                            }
                        )
                    ) from exc
                raise http.client.HTTPException(
                    "Invalid local application response"
                ) from exc
            if not isinstance(result, dict):
                raise http.client.HTTPException("Invalid local application response")
            if response.status >= 400:
                detail = result.get("detail", "Request refused")
                if response.status == 422 and isinstance(detail, list):
                    # Standalone adapters can meet older API validators that
                    # echo an entire submitted object in an error.
                    for item in detail:
                        if isinstance(item, dict):
                            item.pop("input", None)
                            if isinstance(item.get("ctx"), dict):
                                item["ctx"].pop("error", None)
                raise ToolError(
                    json.dumps(
                        {
                            "ok": False,
                            "status": response.status,
                            "detail": detail,
                            **(
                                {
                                    "hint": "Local credentials are company-specific. Check the selected company file and reconnect."
                                }
                                if response.status == 401
                                else {}
                            ),
                        }
                    )
                )
            if method == "GET" and params:
                _require_projection(path, params, result)
            return result
        except (TimeoutError, OSError, http.client.HTTPException) as exc:
            mutation = method.upper() not in ("GET", "HEAD")
            key = body.get("key") if isinstance(body, dict) else None
            if mutation and path == "/commands":
                recovery = "Retrieve request_result using the same key. If absent, the request may still be running. Retry only the identical key and body. Never recover with a new key."
            elif mutation and path.endswith("/commit"):
                recovery = "Check proposal_detail first. Retry only the identical proposal ID and digest after checking connectivity."
            elif mutation and path == "/operations/cancel":
                recovery = "Check operation_status for the same key. Do not resume work or submit another request. Cancellation is only possible before worker claim."
            elif mutation and path.startswith("/operations"):
                recovery = "Retrieve operation_status for the same key. Wait for running work. Resume only when marked resumable. Never submit a new key to recover an uncertain outcome."
            elif mutation and path == "/proposals":
                recovery = "A preview may have been saved. Retrying the same preview body does not post accounting."
            elif mutation and path in (
                "/statement-pack/export",
                "/review-workbook",
                "/property-summary/export",
            ):
                recovery = "The export may already exist. Check the local BBRE Exports folder before saving again. A retry can create another file."
            else:
                recovery = "Retry this read after checking the local application."
            raise ToolError(
                json.dumps(
                    {
                        "ok": False,
                        "code": "unknown_outcome" if mutation else "transport_error",
                        "execution_state": "unknown" if mutation else "not_applicable",
                        "timeout_seconds": timeout,
                        "status": response_status,
                        "key": key,
                        "recovery": recovery,
                        "transport_error_type": type(exc).__name__,
                    }
                )
            ) from exc
        finally:
            connection.close()

    # configuration() rejects every non-loopback/non-HTTP destination.
    # The HTTP-only adapter does not initialize an unused TLS runtime.
    try:
        return await asyncio.to_thread(send)
    except asyncio.CancelledError:
        cancelled.set()
        raise


@mcp.tool(annotations=READ)
async def context(
    projection: Literal["full", "compact", "identity", "startup"] = "full",
) -> dict:
    """Use startup for company controls, command names and expected_connection in one call. Use identity for a quick recheck, full for directories or compact for controls alone."""
    return await request("GET", "/context", params={"projection": projection})


@mcp.tool(annotations=READ)
async def command_schemas(
    operations: list[str] | None = None,
    names_only: bool = False,
    workflow: Workflow | None = None,
) -> dict:
    """Find related read tools and commands with workflow and names_only=True. Fetch inputs by workflow or for up to 20 explicit operations. Discovery does not grant permissions."""
    return await request(
        "GET",
        "/commands",
        params={
            **({"operations": ",".join(operations)} if operations is not None else {}),
            **({"names_only": True} if names_only else {}),
            **({"workflow": workflow} if workflow is not None else {}),
        }
        or None,
    )


@mcp.tool(annotations=READ)
async def records(
    kind: str,
    entity_id: int | None = None,
    account_id: int | None = None,
    start: str | None = None,
    end: str | None = None,
    status: str | None = None,
    property_id: int | None = None,
    code: str | None = None,
    observation_id: int | None = None,
    event_id: int | None = None,
    offset: int = 0,
    limit: int = 100,
) -> dict:
    """Read paginated master records, observations, events, reviews, schedules or items."""
    allowed = {
        "accounts",
        "entities",
        "properties",
        "units",
        "parties",
        "funds",
        "observations",
        "reviews",
        "events",
        "documents",
        "items",
        "schedules",
        "ownership",
        "reconciliations",
        "reconciliation_revisions",
        "card_identities",
        "card_aliases",
        "card_coverage",
        "card_activities",
        "report_runs",
        "reporting_groups",
        "group_members",
        "group_adjustments",
        "policies",
    }
    if kind not in allowed:
        raise _InvalidArguments("Unknown collection")
    return await request(
        "GET",
        "/records/" + kind,
        params={
            k: v
            for k, v in locals().items()
            if k not in ("kind", "allowed") and v is not None
        },
    )


@mcp.tool(annotations=READ)
async def overview(
    start: str,
    end: str,
    entity_id: int | None = None,
    property_id: int | None = None,
    bank_id: int | None = None,
    projection: Literal["full", "compact"] = "full",
) -> dict:
    """Bank management totals. Use compact for totals, open review count and scope controls. Full adds banks, funds, intercompany and review details. For bank_id check bank_scope.before_bank_filter. Shared and unlinked allocations are excluded from individual banks."""
    return await request(
        "GET", "/overview", params={k: v for k, v in locals().items() if v is not None}
    )


@mcp.tool(annotations=READ)
async def statements(
    start: str,
    end: str,
    basis: str = "accrual",
    entity_ids: list[int] | None = None,
    property_id: int | None = None,
    group_id: int | None = None,
) -> dict:
    """Four articulated statements, checks, limitations and source event IDs."""
    return await request("GET", "/statements", params=_report_params(locals()))


@mcp.tool(annotations=READ)
async def event_detail(event_id: int, projection: str = "full") -> dict:
    """Read a journal with evidence links, dimensions and reporting adjustments."""
    if event_id <= 0:
        raise _InvalidArguments("Positive event ID required")
    return await request(
        "GET", f"/events/{event_id}", params={"projection": projection}
    )


@mcp.tool(annotations=WRITE)
async def command(
    operation: str,
    key: str,
    data: dict,
    expected_connection: dict | None = None,
    projection: str = "full",
) -> dict:
    """Execute one validated operation atomically. Retry with the same key and contents."""
    return await request(
        "POST",
        "/commands",
        params={"projection": projection},
        body={
            "operation": operation,
            "key": key,
            "data": data,
            "expected_connection": expected_connection,
        },
    )


@mcp.tool(
    annotations=ToolAnnotations(
        readOnlyHint=False, destructiveHint=False, openWorldHint=False
    )
)
async def propose(
    operation: str,
    key: str,
    data: dict,
    expected_connection: dict | None = None,
    projection: str = "full",
) -> dict:
    """Validate and save a preview without posting; return its digest and effects."""
    return await request(
        "POST",
        "/proposals",
        params={"projection": projection},
        body={
            "operation": operation,
            "key": key,
            "data": data,
            "expected_connection": expected_connection,
        },
    )


@mcp.tool(annotations=READ)
async def proposal_detail(proposal_id: int, projection: str = "full") -> dict:
    """Recover a saved full preview; its IDs remain provisional until commit."""
    return await request(
        "GET", f"/proposals/{proposal_id}", params={"projection": projection}
    )


@mcp.tool(annotations=WRITE)
async def commit(
    proposal_id: int,
    digest: str,
    expected_connection: dict | None = None,
    projection: str = "full",
) -> dict:
    """Commit a saved preview only while its book revision remains current."""
    if proposal_id <= 0:
        raise _InvalidArguments("Positive proposal ID required")
    return await request(
        "POST",
        f"/proposals/{proposal_id}/commit",
        params={"projection": projection},
        body={"digest": digest, "expected_connection": expected_connection},
    )


@mcp.tool(annotations=READ)
async def ownership_as_of(
    day: str,
    entity_id: int | None = None,
    property_id: int | None = None,
    unit_id: int | None = None,
) -> dict:
    """Read dated direct/beneficial ownership paths, showing incomplete interests."""
    return await request(
        "GET",
        "/ownership-as-of",
        params={k: v for k, v in locals().items() if v is not None},
    )


@mcp.tool(annotations=READ)
async def observation_state(
    observation_id: int, as_of: str | None = None, projection: str = "full"
) -> dict:
    """Inspect explicit correction lineage and dimensional suspense on both bases."""
    return await request(
        "GET",
        f"/observations/{observation_id}/state",
        params={
            "projection": projection,
            **({"as_of": as_of} if as_of is not None else {}),
        },
    )


@mcp.tool(annotations=READ)
async def observation_states(
    ids: list[int], as_of: str | None = None, projection: str = "full"
) -> dict:
    """Read 1–200 unique observations in one database snapshot; no truncation."""
    if (
        not 1 <= len(ids) <= 200
        or any(type(i) is not int or i <= 0 for i in ids)
        or len(set(ids)) != len(ids)
    ):
        raise _InvalidArguments("Supply 1 to 200 unique positive observation IDs")
    return await request(
        "GET",
        "/observation-states",
        params={
            "ids": ids,
            "projection": projection,
            **({"as_of": as_of} if as_of is not None else {}),
        },
    )


@mcp.tool(annotations=READ)
async def request_result(key: str, projection: str = "full") -> dict:
    """Recover a saved command result. Use status for commit identity only, then compact or full for its effects. Missing means the outcome is unknown."""
    return await request(
        "GET", "/requests", params={"key": key, "projection": projection}
    )


@mcp.tool(annotations=WRITE)
async def submit_operation(
    operation: str, key: str, data: dict, expected_connection: dict | None = None
) -> dict:
    """Save and dispatch atomic work; accepted is not committed. Recover by the same key."""
    return await request(
        "POST",
        "/operations",
        body={
            "operation": operation,
            "key": key,
            "data": data,
            "expected_connection": expected_connection,
        },
    )


@mcp.tool(annotations=READ)
async def operation_status(
    key: str, projection: str = "compact", wait_seconds: int = 0
) -> dict:
    """Read durable execution stage, committed effects and separate reviewer attestations."""
    return await request(
        "GET",
        "/operations",
        params={"key": key, "projection": projection, "wait_seconds": wait_seconds},
    )


@mcp.tool(annotations=WRITE)
async def resume_operation(key: str, expected_connection: dict | None = None) -> dict:
    """Explicitly resume accepted/interrupted work; original identity and guards remain binding."""
    return await request(
        "POST",
        "/operations/resume",
        body={"key": key, "expected_connection": expected_connection},
    )


@mcp.tool(annotations=WRITE)
async def cancel_operation(key: str, expected_connection: dict | None = None) -> dict:
    """Cancel only before worker claim. Running/committed accounting cannot be cancelled here."""
    return await request(
        "POST",
        "/operations/cancel",
        body={"key": key, "expected_connection": expected_connection},
    )


@mcp.tool(annotations=READ)
async def shortage_assessment(
    review_id: int,
    as_of: str | None = None,
    corrective_event_ids: list[int] | None = None,
) -> dict:
    """Assess historical shortage evidence without resolving or modifying flags."""
    return await request(
        "GET",
        f"/reviews/{review_id}/shortage-assessment",
        params={
            **({"as_of": as_of} if as_of is not None else {}),
            **(
                {"corrective_event_ids": corrective_event_ids}
                if corrective_event_ids is not None
                else {}
            ),
        },
    )


@mcp.tool(annotations=READ)
async def reconciliation_revision_state(reconciliation_id: int) -> dict:
    """Inspect immutable reconciliation inventory and its fresh revision digest."""
    return await request("GET", f"/reconciliations/{reconciliation_id}/revision-state")


@mcp.tool(annotations=READ)
async def books_check(
    entity_id: int | None = None,
    after_id: int = 0,
    limit: int = 50,
    expected_book_digest: str | None = None,
    check: Literal["journals", "bank_statements", "card_statements"] = "journals",
) -> dict:
    """Check journal balance and scope, bank statement closings or recorded card intervals against issuer activity and both bases. Page exceptions with next_after_id and book_digest."""
    return await request(
        "GET",
        "/books-check",
        params={k: v for k, v in locals().items() if v is not None},
    )


@mcp.tool(annotations=READ)
async def fund_rollforward(
    account_id: int,
    fund_id: int,
    start: str,
    end: str,
    offset: int = 0,
    limit: int = 100,
    expected_book_digest: str | None = None,
) -> dict:
    """Trace a bank fund's opening, dated source movements, conservative floor and closing cents. Continue with next_offset and book_digest."""
    return await request(
        "GET",
        "/fund-rollforward",
        params={k: v for k, v in locals().items() if v is not None},
    )


@mcp.tool(annotations=READ)
async def outgoing_funding_assessment(observation_id: int) -> dict:
    """Assess an outgoing funding question and exact current source dependencies."""
    return await request(
        "GET", "/outgoing-funding-assessment", params={"observation_id": observation_id}
    )


@mcp.tool(annotations=READ)
async def outgoing_funding_assessments(ids: list[int]) -> dict:
    """Assess up to 100 posted withdrawals on one bank account for an atomic funding batch."""
    return await request("GET", "/outgoing-funding-assessments", params={"ids": ids})


@mcp.tool(annotations=READ)
async def owner_custody_state(item_id: int) -> dict:
    """Read a specific owner's remaining custody obligation and current payout digest."""
    return await request("GET", f"/owner-custody-state/{item_id}")


@mcp.tool(annotations=READ)
async def storage_diagnostics(projection: str = "compact") -> dict:
    """Inspect SQLite storage and payload sizes without deleting or rewriting records."""
    return await request(
        "GET", "/storage-diagnostics", params={"projection": projection}
    )


@mcp.tool(annotations=READ)
async def card_state(card_id: int, as_of: str | None = None) -> dict:
    """Read card liability, issuer coverage gaps and the exact current source digest."""
    return await request(
        "GET",
        f"/cards/{card_id}/state",
        params={"as_of": as_of} if as_of is not None else None,
    )


@mcp.tool(annotations=READ)
async def verification_export(
    after_id: int = 0,
    limit: int = 100,
    expected_book_digest: str | None = None,
    projection: Literal["full", "compact"] = "full",
) -> dict:
    """Page observation reviews and residuals. Compact omits review text but keeps full state digests and receipt references. Bind subsequent pages to book_digest."""
    params = {"after_id": after_id, "limit": limit, "projection": projection}
    if expected_book_digest is not None:
        params["expected_book_digest"] = expected_book_digest
    return await request("GET", "/verification-export", params=params)


@mcp.tool(annotations=READ)
async def mortgage_state(
    observation_id: int,
    debt_account_id: int,
    instrument: str,
    property_id: int | None = None,
) -> dict:
    """Read supported instrument debt and a fresh guard for posted-payment correction."""
    return await request(
        "GET",
        "/mortgage-state",
        params={
            "observation_id": observation_id,
            "debt_account_id": debt_account_id,
            "instrument": instrument,
            **({"property_id": property_id} if property_id is not None else {}),
        },
    )


@mcp.tool(annotations=READ)
async def invoice_state(code: str) -> dict:
    """Read supplier invoice identity, applications and guard before another card payment."""
    return await request("GET", "/invoice-state", params={"code": code})


@mcp.tool(annotations=READ)
async def receipt_candidates(
    account_id: int,
    amount_cents: int,
    start: str | None = None,
    end: str | None = None,
    provider_id: str | None = None,
    order_id: str | None = None,
    alias: str | None = None,
    limit: int = 50,
    after_id: int = 0,
    expected_book_digest: str | None = None,
) -> dict:
    """Compare receipt identifiers and signed amounts. Omit dates for all history. Continue using next_after_id and book_digest."""
    return await request(
        "GET",
        "/receipt-candidates",
        params={k: v for k, v in locals().items() if v is not None},
    )


@mcp.tool(annotations=READ)
async def movement_check(
    account_id: int,
    start: str,
    end: str,
    offset: int = 0,
    limit: int = 100,
    expected_book_digest: str | None = None,
    view: Literal["discrepancies", "explained"] = "discrepancies",
) -> dict:
    """Compare bank or card activity to the ledger. Discrepancies include provisional noncash settlements. Use explained for opening balances and paired corrections. Page each view with next_offset and book_digest."""
    return await request(
        "GET",
        "/movement-check",
        params={k: v for k, v in locals().items() if v is not None},
    )


@mcp.tool(annotations=READ)
async def transaction_register(
    codes: list[str] | None = None,
    status: str = "open",
    after_id: int = 0,
    limit: int = 50,
    expected_book_digest: str | None = None,
    entity_ids: list[int] | None = None,
    account_ids: list[int] | None = None,
    counts_only: bool = False,
    projection: Literal["full", "compact"] = "full",
) -> dict:
    """Count flags, transactions and overlap by review entity or observed account. Use counts_only for totals. Compact rows keep cents and IDs without raw bank sources, source keys or fingerprints."""
    if entity_ids == [] or account_ids == []:
        raise _InvalidArguments(
            "Supply one or more scope IDs, or omit the scope filter"
        )
    return await request(
        "GET",
        "/transaction-register",
        params={k: v for k, v in locals().items() if v is not None},
    )


@mcp.tool(annotations=READ)
async def transaction_family(
    observation_id: int,
    offset: int = 0,
    limit: int = 40,
    expected_book_digest: str | None = None,
) -> dict:
    """Page original movements, effective journals, both bases, document versions and workpaper history."""
    return await request(
        "GET",
        f"/transaction-family/{observation_id}",
        params={
            k: v for k, v in locals().items() if k != "observation_id" and v is not None
        },
    )


@mcp.tool(annotations=READ)
async def identity_mappings(
    account_id: int | None = None,
    property_id: int | None = None,
    alias: str | None = None,
    as_of: str | None = None,
) -> dict:
    """Find effective legal-owner, operating-use, replacement-account or parent-site mappings."""
    return await request(
        "GET",
        "/identity-mappings",
        params={k: v for k, v in locals().items() if v is not None},
    )


EXPORT = ToolAnnotations(
    readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False
)


async def _recovery(key, *, start, expected=None, wait=0):
    import asyncio
    import re

    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,100}", key):
        raise _InvalidArguments(
            "Use 1 to 100 letters, digits, hyphens or underscores for the backup key."
        )
    if not 0 <= wait <= 15:
        raise _InvalidArguments("Wait between 0 and 15 seconds.")
    if native_recovery is None or native_preflight is None:
        raise _InvalidArguments(
            "Use the packaged BBRE Mac plugin for local recovery backups."
        )
    identity = await context(projection="identity")
    binding = identity.get("expected_connection")
    if not binding or (start and expected != binding):
        raise ToolError(
            json.dumps(
                dict(
                    ok=False,
                    code="connection_precondition_failed",
                    execution_state="not_sent",
                    recovery="Refresh identity context and confirm the selected Mac company and build.",
                )
            )
        )
    return await asyncio.to_thread(native_recovery, key, identity, start, wait)


@mcp.tool(annotations=WRITE)
async def create_disaster_recovery_backup(key: str, expected_connection: dict) -> dict:
    """Start a verified AES-256 recovery ZIP for the selected company in the native Mac app. Use a fresh nonsecret key per snapshot and the complete identity binding. Poll disaster_recovery_status with that key until completed. Never read or send the separate password."""
    return await _recovery(key, start=True, expected=expected_connection)


@mcp.tool(annotations=READ)
async def disaster_recovery_status(key: str, wait_seconds: int = 0) -> dict:
    """Check a local recovery job for this company, waiting up to 15 seconds. Only completed backups have passed the restore drill. Report paths, never the password."""
    return await _recovery(key, start=False, wait=wait_seconds)


@mcp.tool(annotations=EXPORT)
async def export_review_workbook(
    codes: list[str] | None = None,
    status: str = "open",
    expected_book_digest: str | None = None,
) -> dict:
    """Save a complete single-sheet workbook in the local BBRE Exports folder and return its path."""
    return await request(
        "POST",
        "/review-workbook",
        params={k: v for k, v in locals().items() if v is not None},
    )


@mcp.tool(annotations=READ)
async def review_register(
    after_id: int = 0,
    limit: int = 100,
    expected_book_digest: str | None = None,
    status: str | None = None,
    code: str | None = None,
) -> dict:
    """Page compact review status and exact proof hashes without large resolution cells."""
    return await request(
        "GET",
        "/review-register",
        params={key: value for key, value in locals().items() if value is not None},
    )


@mcp.tool(annotations=READ)
async def proof_page(
    kind: str,
    identity: str,
    offset: int = 0,
    limit: int = 8192,
    expected_digest: str | None = None,
) -> dict:
    """Recover exact request, proposal or review proof in digest-bound character pages."""
    return await request(
        "GET",
        "/proof",
        params={key: value for key, value in locals().items() if value is not None},
    )


@mcp.tool(annotations=READ)
async def run_manifest(keys: list[str]) -> dict:
    """Read canonical exact-key execution, proposal, review and attestation states."""
    return await request("GET", "/run-manifest", params={"keys": json.dumps(keys)})


@mcp.tool(annotations=READ)
async def evidence_plan(observation_id: int) -> dict:
    """Name scoped obligations, funding evidence and card identity conflicts without closing reviews."""
    return await request(
        "GET", "/evidence-plan", params={"observation_id": observation_id}
    )


@mcp.tool(annotations=READ)
async def coverage_plan(account_id: int, start: str, end: str) -> dict:
    """Plan missing sender/bank source intervals against current reconciliations."""
    return await request(
        "GET",
        "/coverage-plan",
        params={"account_id": account_id, "start": start, "end": end},
    )


@mcp.tool(annotations=READ)
async def document_state(document_id: int, verify_local: bool = False) -> dict:
    """Inspect preserved source locations; optionally hash registered local originals."""
    return await request(
        "GET",
        "/document-state",
        params={"document_id": document_id, "verify_local": verify_local},
    )


@mcp.tool(annotations=READ)
async def payee_register(
    after_id: int = 0,
    limit: int = 50,
    expected_book_digest: str | None = None,
    payee_id: int | None = None,
    account_id: int | None = None,
    entity_id: int | None = None,
    status: str | None = None,
    start: str | None = None,
    end: str | None = None,
    observation_id: int | None = None,
    counts_only: bool = False,
    direction: str | None = None,
    search: str | None = None,
) -> dict:
    """Actual bank/card legs, including unflagged activity. Filter by to/from, statement text, dates or confirmed/linked_transfer/unresolved. Statement names are unconfirmed. Supply observation_id for assignment history."""
    return await request(
        "GET",
        "/payee-register",
        params={k: v for k, v in locals().items() if v is not None},
    )


@mcp.tool(annotations=READ)
async def payee_directory(
    after_id: int = 0,
    limit: int = 50,
    expected_book_digest: str | None = None,
    payee_id: int | None = None,
    search: str | None = None,
) -> dict:
    """Find payees by name or code. Supply payee_id for contact details and masked tax information. Never submit full tax IDs through chat."""
    return await request(
        "GET",
        "/payee-directory",
        params={k: v for k, v in locals().items() if v is not None},
    )


@mcp.tool(annotations=READ)
async def bank_accounts(
    entity_id: int | None = None,
    after_id: int = 0,
    limit: int = 100,
    expected_book_digest: str | None = None,
    as_of: str | None = None,
) -> dict:
    """Page bank cash, card liabilities and the latest statement IDs by holder through an optional inclusive as_of date. Flag counts use currently open linked observations."""
    return await request(
        "GET",
        "/bank-accounts",
        params={k: v for k, v in locals().items() if v is not None},
    )


@mcp.tool(annotations=READ)
async def payee_summary(
    entity_id: int | None = None,
    account_id: int | None = None,
    start: str | None = None,
    end: str | None = None,
    status: str | None = None,
    offset: int = 0,
    limit: int = 50,
    expected_book_digest: str | None = None,
    period: Period | None = None,
    metric: PayeeMetric | None = None,
    payee_id: int | None = None,
) -> dict:
    """Count and total money to/from each payee by account holder. Unresolved statement labels are leads, never confirmed identities. Filter by payee_id or status. With start and end, request period columns (default metric outgoing_cents, positive magnitudes). Transfers count both legs. Use next_offset and book_digest."""
    return await request(
        "GET",
        "/payee-summary",
        params={k: v for k, v in locals().items() if v is not None},
    )


@mcp.tool(annotations=READ)
async def property_summary(
    start: str,
    end: str,
    basis: Literal["accrual", "modified_cash_bank_posting"] = "accrual",
    entity_id: int | None = None,
    property_id: int | None = None,
    view: Literal["properties", "property_entity"] = "properties",
    unassigned_only: bool = False,
    offset: int = 0,
    limit: int = 50,
    expected_book_digest: str | None = None,
    period: Period | None = None,
    metric: PropertyMetric | None = None,
) -> dict:
    """Group earnings, management allocations, bank ledger changes and deposit and last-month rent liabilities by property or property and entity. Bank ledger changes include internal property reallocations. A null property includes general activity. For calendar columns set period and one metric (default net_income_cents). Read period_values against periods at the report end cutoff. Never sum opening or closing balances. Continue with next_offset and book_digest."""
    return await request(
        "GET",
        "/property-summary",
        params={k: v for k, v in locals().items() if v is not None},
    )


@mcp.tool(annotations=READ)
async def bank_import_audit(
    account_id: int | None = None,
    source_sha256: str | None = None,
    source_sheet: str | None = None,
    unsheeted_only: bool = False,
    expected_movement_digest: str | None = None,
    view: Literal["sources", "rows"] = "sources",
    offset: int = 0,
    limit: int = 50,
    expected_book_digest: str | None = None,
) -> dict:
    """Inventory stored bank/card sources. Pass account_id, source_sha256, exact sheet if present and the complete local preview's movement_digest as expected_movement_digest. For rows with a null sheet use unsheeted_only. Use view=rows to trace differences. Held and duplicate rows count. This does not establish posting or authorize import. Page with next_offset and book_digest."""
    return await request(
        "GET",
        "/bank-import-audit",
        params={k: v for k, v in locals().items() if v is not None},
    )


@mcp.tool(annotations=READ)
async def check_register(
    start: str,
    end: str,
    entity_id: int | None = None,
    account_id: int | None = None,
    check_number: str | None = None,
    missing_reference: bool = False,
    offset: int = 0,
    limit: int = 50,
    expected_book_digest: str | None = None,
) -> dict:
    """Trace bank observations explicitly coded as checks to payees, document links and active statements. Supply the exact reference as text, including leading zeros, or use missing_reference. Links do not prove image contents. Pass the book digest to continue."""
    return await request(
        "GET",
        "/check-register",
        params={k: v for k, v in locals().items() if v is not None},
    )


@mcp.tool(annotations=READ)
async def payee_payment_review(
    year: int,
    entity_id: int | None = None,
    payee_id: int | None = None,
    account_id: int | None = None,
    threshold_cents: int | None = None,
    view: Literal["summary", "transactions"] = "summary",
    bucket: Literal["direct", "card", "transfer", "incoming", "review"] | None = None,
    offset: int = 0,
    limit: int = 50,
    expected_book_digest: str | None = None,
    status: Literal["confirmed", "linked_transfer", "unresolved"] | None = None,
) -> dict:
    """Review a calendar year's payee activity by holder or transaction. Separate direct payments, cards, transfers, incoming and unresolved items. A screening threshold is optional. This does not decide tax treatment."""
    return await request(
        "GET",
        "/payee-payment-review",
        params={k: v for k, v in locals().items() if v is not None},
    )


@mcp.tool(annotations=READ)
async def shortage_register(
    through: str,
    entity_id: int | None = None,
    account_id: int | None = None,
    fund_id: int | None = None,
    scope: Literal["bank", "fund", "unknown"] | None = None,
    view: Literal["groups", "alerts"] = "groups",
    offset: int = 0,
    limit: int = 50,
    expected_book_digest: str | None = None,
) -> dict:
    """Group currently open actual_shortage reviews by bank/fund through a date, or page individual alerts with dated balances. Never sum overlapping shortages. Use shortage_assessment for evidence."""
    return await request(
        "GET",
        "/shortage-register",
        params={k: v for k, v in locals().items() if v is not None},
    )


def _report_params(arguments):
    params = {k: v for k, v in arguments.items() if v is not None}
    if "entity_ids" in params:
        if not params["entity_ids"]:
            raise _InvalidArguments(
                "Select at least one entity or omit the entity filter"
            )
        params["entity_id"] = params.pop("entity_ids")
    return params


@mcp.tool(annotations=READ)
async def statement_pack(
    start: str,
    end: str,
    basis: Literal["accrual", "modified_cash_bank_posting"] = "accrual",
    entity_ids: list[int] | None = None,
    property_id: int | None = None,
    group_id: int | None = None,
    compare_start: str | None = None,
    compare_end: str | None = None,
    section: Literal[
        "summary",
        "balance_sheet",
        "income_statement",
        "noncash",
        "mixed_financing",
        "basis_adjustments",
        "group_adjustments",
        "limitations",
    ] = "summary",
    offset: int = 0,
    limit: int = 50,
    expected_book_digest: str | None = None,
) -> dict:
    """Read compact statements and checks, optionally comparing two inclusive date ranges on one basis. Page a section with next_offset and book_digest. Group scope must be used alone."""
    return await request("GET", "/statement-pack", params=_report_params(locals()))


@mcp.tool(annotations=READ)
async def statement_activity(
    account_id: int,
    start: str,
    end: str,
    basis: Literal["accrual", "modified_cash_bank_posting"] = "accrual",
    entity_ids: list[int] | None = None,
    property_id: int | None = None,
    group_id: int | None = None,
    offset: int = 0,
    limit: int = 50,
    expected_book_digest: str | None = None,
) -> dict:
    """Trace a statement account to posted and virtual lines using the same dates, basis and perimeter. Profit and loss starts at zero. Pass the previous book_digest when paging."""
    return await request("GET", "/statement-activity", params=_report_params(locals()))


@mcp.tool(annotations=EXPORT)
async def export_property_summary(
    start: str,
    end: str,
    period: Period,
    metric: PropertyMetric,
    expected_book_digest: str,
    file_format: Literal["csv", "pdf"],
    basis: Literal["accrual", "modified_cash_bank_posting"] = "accrual",
    entity_id: int | None = None,
    property_id: int | None = None,
    view: Literal["properties", "property_entity"] = "properties",
    unassigned_only: bool = False,
) -> dict:
    """Save all rows of a reviewed property_summary as a private local period PDF in USD or CSV in integer cents. Repeat the dates, filters, measure, basis and book digest. Returns a path and SHA-256. Does not post or save a report run."""
    return await request(
        "POST",
        "/property-summary/export",
        params={k: v for k, v in locals().items() if v is not None},
    )


@mcp.tool(annotations=EXPORT)
async def export_statement_pack(
    start: str,
    end: str,
    file_format: Literal["pdf", "csv"],
    basis: Literal["accrual", "modified_cash_bank_posting"] = "accrual",
    entity_ids: list[int] | None = None,
    property_id: int | None = None,
    group_id: int | None = None,
    compare_start: str | None = None,
    compare_end: str | None = None,
    expected_book_digest: str | None = None,
) -> dict:
    """Create a private local PDF with statement lines or detailed CSV in BBRE Exports. Supply the reviewed statement_pack book_digest. Returns a new file path and SHA-256. No ledger changes."""
    return await request(
        "POST", "/statement-pack/export", params=_report_params(locals())
    )


@mcp.tool(annotations=READ)
async def open_item_register(
    as_of: str,
    start: str | None = None,
    end: str | None = None,
    entity_id: int | None = None,
    property_id: int | None = None,
    item_id: int | None = None,
    kind: (
        Literal[
            "income",
            "expense",
            "asset",
            "party_receivable",
            "party_payable",
            "owner_custody",
        ]
        | None
    ) = None,
    status: Literal["open", "applied", "exception"] | None = None,
    view: Literal["items", "applications"] = "items",
    offset: int = 0,
    limit: int = 50,
    expected_book_digest: str | None = None,
) -> dict:
    """Read native items recognized from start to end and signed applications through as_of. Omit start for earlier items. Open and applied describe application amounts only. Inspect exceptions and source evidence before inferring payment. Continue with book_digest."""
    return await request(
        "GET",
        "/open-item-register",
        params={k: v for k, v in locals().items() if v is not None},
    )


@mcp.tool(annotations=READ)
async def bank_workbook_check(
    account_id: int,
    location_id: int,
    source_sha256: str,
    date_column: str,
    expected_book_digest: str,
    source_sheet: str | None = None,
    description_column: str | None = None,
    reference_column: str | None = None,
    amount_column: str | None = None,
    debit_column: str | None = None,
    credit_column: str | None = None,
    header_row: int = 1,
    view: Literal["exceptions", "all"] = "exceptions",
    offset: int = 0,
    limit: int = 50,
) -> dict:
    """Compare a registered XLSX by physical row or XLS by value counts with bank_import_audit IDs, hash, sheet and digest. Give exact headers for a native date or YYYY-MM-DD string and either signed amount or both debit and credit. Omit sheet only for unsheeted single-sheet XLS. XLS can also compare description and reference, checking other-source overlap with both mapped. Counts cannot prove identity. No import or posting."""
    return await request(
        "GET",
        "/bank-workbook-check",
        params={k: v for k, v in locals().items() if v is not None},
    )


if __name__ == "__main__":
    configuration()
    mcp.run(transport="stdio")
