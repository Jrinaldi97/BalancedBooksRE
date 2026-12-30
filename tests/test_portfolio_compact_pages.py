"""Compact tools retain exact amounts, evidence links and scoped continuations."""

import asyncio
from urllib.parse import parse_qs, urlsplit

import pytest
from sqlalchemy import event

from app.portfolio import mcp_server, models as m
from app.portfolio.service import Problem
from app.portfolio.transaction_register import register_page
from app.portfolio.verification_export import verification_export
from tests.test_portfolio_runtime import synthetic_observations


def _full(client, path, params):
    res = client.get(path, params={**params, "projection": "compact"})
    assert res.status_code == 200
    brief = res.json()
    assert brief["projection"] == "compact"
    url = urlsplit(brief["full_result_ref"])
    assert not url.scheme and not url.netloc and url.path == path
    assert parse_qs(url.query)["expected_book_digest"] == [brief["book_digest"]]
    full = client.get(brief["full_result_ref"])
    assert full.status_code == 200
    return brief, full.json()


def test_compact_register_skips_source_and_round_trips_scopes(db_session, client):
    db = db_session
    owner, bank, ids = synthetic_observations(db, 3)
    code = "follow up & proof / #?"
    db.add_all(
        m.ReviewItem(code=code, entity_id=owner, observation_id=i, detail="test")
        for i in ids
    )
    db.commit()
    path = "/api/portfolio/transaction-register"
    params = dict(
        limit=2,
        status="open",
        entity_ids=[owner],
        account_ids=[bank],
        codes=[code, "unused"],
    )
    observations = []

    def capture(_conn, _cursor, statement, *args):
        # The payee digest still needs the fingerprint and the eligibility
        # check must consult source status. Inspect only the observation
        # payload, never the separate payee joins.
        _, _, tail = statement.partition("FROM re_bank_observations")
        if tail.lstrip().startswith("WHERE re_bank_observations.id IN"):
            observations.append(statement)

    engine = db.get_bind()
    event.listen(engine, "before_cursor_execute", capture)
    try:
        first = client.get(path, params={**params, "projection": "compact"}).json()
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    assert observations and all(
        "re_bank_observations.source" not in stmt
        and "re_bank_observations.fingerprint" not in stmt
        for stmt in observations
    )
    assert first["flags"] == 3 and first["next_after_id"] == ids[1]
    got = []
    for _ in range(2):
        brief, full = _full(client, path, params)
        query = parse_qs(urlsplit(brief["full_result_ref"]).query)
        assert query["codes"] == params["codes"]
        assert query["entity_ids"] == [str(owner)] and query["account_ids"] == [
            str(bank)
        ]
        assert brief["book_digest"] == full["book_digest"]
        assert brief["next_after_id"] == full["next_after_id"]
        assert len(brief["omitted_fields"]) == 3
        for row, original in zip(
            brief["transactions"], full["transactions"], strict=True
        ):
            got.append(row["observation"]["id"])
            assert type(row["observation"]["amount_cents"]) is int
            for field in ("source", "fingerprint", "source_key"):
                del original["observation"][field]
            assert row == original
        params.update(
            after_id=brief["next_after_id"], expected_book_digest=brief["book_digest"]
        )
    assert got == ids
    counts = client.get(
        path, params={"projection": "compact", "counts_only": True}
    ).json()
    assert counts["flags"] >= 3 and "transactions" not in counts
    for key in ("entity_ids", "account_ids", "codes"):
        args = dict(
            db=db,
            codes=None,
            status="open",
            after_id=0,
            limit=2,
            expected=None,
            projection="compact",
        )
        with pytest.raises(Problem, match="nonempty"):
            register_page(**{**args, key: []})


def test_compact_verification_keeps_full_digests_and_receipt_links(db_session, client):
    db = db_session
    _, _, ids = synthetic_observations(db, 3)
    db.commit()
    path = "/api/portfolio/verification-export"
    first, full = _full(client, path, {"limit": 1})
    assert "projection" not in full
    assert first["next_after_id"] == full["next_after_id"] == ids[0]
    assert first["rows"][0]["receipt_references"] and first["rows"][0]["reviews"]
    for review in full["rows"][0]["reviews"]:
        del review["detail"], review["resolution"]
    assert first["rows"] == full["rows"]
    last, _ = _full(
        client,
        path,
        dict(limit=2, after_id=ids[0], expected_book_digest=first["book_digest"]),
    )
    assert last["complete"] and len(last["rows"]) == 2
    assert last["next_after_id"] is None
    assert first["verification_scope"] == full["verification_scope"]
    assert verification_export(db, projection="compact")["rows"][0] == first["rows"][0]


@pytest.mark.parametrize("tool", ["transaction_register", "verification_export"])
def test_page_links_fail_closed_after_book_change(
    db_session, client, tool, monkeypatch
):
    db = db_session
    owner, _, _ = synthetic_observations(db, 1)
    db.commit()
    path = "/api/portfolio/" + tool.replace("_", "-")
    page, _ = _full(client, path, {"limit": 1})
    db.query(m.Entity).filter_by(id=owner).update(
        {m.Entity.revision: m.Entity.revision + 1}
    )
    db.commit()
    assert (
        client.get(page["full_result_ref"]).json()["detail"]["code"] == "stale_export"
    )
    assert client.get(path, params={"projection": "typo"}).status_code == 422

    async def fake(method, endpoint, params):
        assert method == "GET" and "/api/portfolio" + endpoint == path
        return params

    monkeypatch.setattr(mcp_server, "request", fake)
    call = getattr(mcp_server, tool)
    assert asyncio.run(call())["projection"] == "full"
    assert asyncio.run(call(projection="compact"))["projection"] == "compact"
