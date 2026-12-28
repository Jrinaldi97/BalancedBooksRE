"""Every task catalog must resolve to real schemas and read tools."""

import asyncio
from typing import get_args

from app.portfolio import mcp_server, schemas
from app.portfolio.workflows import CATALOGS, Workflow


def test_discovery_group_parity(client):
    reads = {
        t.name
        for t in asyncio.run(mcp_server.mcp.list_tools())
        if t.annotations and t.annotations.readOnlyHint
    }
    all_schemas = client.get("/api/portfolio/commands").json()
    assert set(get_args(Workflow)) == set(CATALOGS)
    response = client.get(
        "/api/portfolio/context", params={"projection": "compact"}
    ).json()
    assert response["agent_contract"]["command_workflows"] == list(CATALOGS)
    seen = set()
    for key, allowed in CATALOGS.items():
        group = client.get(
            "/api/portfolio/commands", params=dict(workflow=key, names_only=True)
        ).json()
        assert (
            group["command_schema_digest"]
            == response["connection"]["command_schema_digest"]
        )
        assert group["operations"] == allowed["operations"]
        assert 0 < len(group["operations"]) <= 20
        assert len(set(group["operations"])) == len(group["operations"])
        assert group["read_tools"] and set(group["read_tools"]) <= reads
        details = client.get(
            "/api/portfolio/commands", params=dict(workflow=key)
        ).json()
        assert details == {op: all_schemas[op] for op in group["operations"]}
        seen.update(group["operations"])
    assert seen == set(schemas.CONTRACTS)
    for invalid in (
        {"workflow": "mistyped"},
        {"workflow": "banking", "operations": "post_bank"},
    ):
        assert client.get("/api/portfolio/commands", params=invalid).status_code == 422


def test_workflow_transport_preserves_legacy_queries(monkeypatch):
    async def request(method, path, params):
        assert (method, path) == ("GET", "/commands")
        return params

    monkeypatch.setattr(mcp_server, "request", request)
    assert asyncio.run(mcp_server.command_schemas()) is None
    assert asyncio.run(mcp_server.command_schemas(["post_bank"], True)) == {
        "operations": "post_bank",
        "names_only": True,
    }
    assert asyncio.run(
        mcp_server.command_schemas(workflow="funding", names_only=True)
    ) == {"workflow": "funding", "names_only": True}
