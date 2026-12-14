"""Codex investigation filters must reach the same REST contract."""

import asyncio
import pytest
from app.portfolio import mcp_server


@pytest.mark.parametrize(
    "tool,args,method,path",
    [
        (
            "submit_operation",
            {"operation": "create_entity", "key": "a?/#", "data": {}},
            "POST",
            "/operations",
        ),
        (
            "transaction_register",
            {"codes": ["suspense"]},
            "GET",
            "/transaction-register",
        ),
        ("transaction_family", {"observation_id": 2}, "GET", "/transaction-family/2"),
        ("export_review_workbook", {"codes": ["suspense"]}, "POST", "/review-workbook"),
        (
            "receipt_candidates",
            {
                "account_id": 2,
                "start": "2026-01-01",
                "end": "2026-02-01",
                "amount_cents": 120,
            },
            "GET",
            "/receipt-candidates",
        ),
        (
            "movement_check",
            {"account_id": 2, "start": "2026-01-01", "end": "2026-02-01"},
            "GET",
            "/movement-check",
        ),
        ("identity_mappings", {"alias": "retired"}, "GET", "/identity-mappings"),
        ("operation_status", {"key": "a?/#"}, "GET", "/operations"),
        ("resume_operation", {"key": "a?/#"}, "POST", "/operations/resume"),
        ("cancel_operation", {"key": "a?/#"}, "POST", "/operations/cancel"),
        ("owner_custody_state", {"item_id": 7}, "GET", "/owner-custody-state/7"),
        ("storage_diagnostics", {}, "GET", "/storage-diagnostics"),
        ("payee_register", {"payee_id": 1}, "GET", "/payee-register"),
        ("payee_summary", {"account_id": 3}, "GET", "/payee-summary"),
        ("payee_directory", {"search": "Tools"}, "GET", "/payee-directory"),
        ("bank_accounts", {"entity_id": 1}, "GET", "/bank-accounts"),
        ("card_state", {"card_id": 9, "as_of": "2026-01-31"}, "GET", "/cards/9/state"),
    ],
)
def test_new_native_tools_reach_intentional_backend_routes(
    monkeypatch, tool, args, method, path
):
    captured = {}

    async def request(method, path, params=None, body=None):
        captured.update(method=method, path=path, params=params, body=body)
        return {"native": True}

    monkeypatch.setattr(mcp_server, "request", request)
    assert asyncio.run(getattr(mcp_server, tool)(**args)) == {"native": True}
    assert (captured["method"], captured["path"]) == (method, path)
    if "key" in args:
        assert (captured["params"] if method == "GET" else captured["body"])[
            "key"
        ] == args["key"]
    if tool == "card_state":
        assert captured["params"] == {"as_of": "2026-01-31"}


def test_records_forwards_investigation_filters(monkeypatch):
    captured = {}

    async def request(method, path, params=None, body=None):
        captured.update(method=method, path=path, params=params)
        return {"total": 0, "rows": []}

    monkeypatch.setattr(mcp_server, "request", request)
    result = asyncio.run(
        mcp_server.records(
            "reviews",
            entity_id=3,
            account_id=5,
            start="2025-01-01",
            end="2025-12-31",
            status="open",
            property_id=7,
            offset=100,
            limit=50,
        )
    )
    assert result == {"total": 0, "rows": []}
    assert captured == {
        "method": "GET",
        "path": "/records/reviews",
        "params": {
            "entity_id": 3,
            "account_id": 5,
            "start": "2025-01-01",
            "end": "2025-12-31",
            "status": "open",
            "property_id": 7,
            "offset": 100,
            "limit": 50,
        },
    }


def test_domain_rejection_is_mcp_tool_error(monkeypatch):
    import http.client
    import pytest
    from mcp.server.fastmcp.exceptions import ToolError

    class Response:
        status = 409

        def read(self):
            return b'{"detail":{"code":"allocation_source_deficit","diagnostics":{"after_cents":-100}}}'

    class Connection:
        def __init__(self, *args, **kwargs):
            pass

        def request(self, *args, **kwargs):
            pass

        def getresponse(self):
            return Response()

        def close(self):
            pass

    monkeypatch.setattr(
        mcp_server, "configuration", lambda: ("http://127.0.0.1:3001", "synthetic")
    )
    monkeypatch.setattr(http.client, "HTTPConnection", Connection)
    with pytest.raises(ToolError, match="allocation_source_deficit"):
        asyncio.run(mcp_server.request("POST", "/commands", body={}))


@pytest.mark.parametrize("scope", [{"entity_ids": []}, {"account_ids": []}])
def test_empty_register_scope_cannot_widen_to_all_books(scope):
    with pytest.raises(ValueError, match="scope IDs"):
        asyncio.run(mcp_server.transaction_register(**scope))
