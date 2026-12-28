"""Synthetic regressions for private feed state, request diagnostics and audit reads."""

import json
import logging
import secrets

import pytest
from sqlalchemy.exc import DataError

from app.models.audit import AuditLog
from app.models.settings import Settings
from app.services import access_log, simplefin_service
from app.services.audit import log_event
from app.services.audit_redaction import redact_values
from app.services.feed_names import last_four_only
from app.services.settings_service import (
    FEED_STATE_KEYS,
    SECRET_PLACEHOLDER,
    get_all_settings,
    get_setting_raw,
    redact_secrets,
    set_setting,
)


def test_private_state_stays_with_the_authenticated_feed(client, db_session):
    name = "Synthetic private account"
    api_key = secrets.token_urlsafe(24)
    account = {"id": name, "name": name, "balance": "112.35"}
    state = {
        "simplefin_accounts_cache": json.dumps([account]),
        "simplefin_account_map": json.dumps({name: 7}),
        "simplefin_last_sync": "2026-12-19",
        "simplefin_access_url": "https://example.invalid/" + name,
        "qbo_oauth_state": name,
        "ai_api_key": api_key,
    }
    for k, value in state.items():
        set_setting(db_session, k, value)
    db_session.commit()
    assert not FEED_STATE_KEYS.intersection(get_all_settings(db_session))
    assert not FEED_STATE_KEYS.intersection(redact_secrets(state))
    assert name not in json.dumps(redact_secrets(state))
    for result in (
        client.get("/api/settings"),
        client.put(
            "/api/settings",
            json={"invoice_prefix": "NEW", **{k: "overwrite" for k in FEED_STATE_KEYS}},
        ),
    ):
        assert result.status_code == 200
        assert name not in result.text and api_key not in result.text
        assert not FEED_STATE_KEYS.intersection(result.json())
        assert result.json()["simplefin_access_url"] == SECRET_PLACEHOLDER
    db_session.expire_all()
    for k, value in state.items():
        assert get_setting_raw(db_session, k) == value
    assert get_setting_raw(db_session, "invoice_prefix") == "NEW"
    status = client.get("/api/simplefin/status")
    assert status.status_code == 200
    assert status.json() == {
        "connected": True,
        "accounts": [account],
        "account_map": {name: 7},
        "last_sync": state["simplefin_last_sync"],
    }
    assert "example.invalid" not in status.text
    assert client.post("/api/simplefin/disconnect").status_code == 200
    assert client.get("/api/simplefin/status").json()["accounts"] == []
    assert name not in client.get("/api/audit?table_name=settings").text
    snapshots = db_session.query(AuditLog).filter_by(table_name="settings").all()
    assert snapshots and name not in str(
        [(r.old_values, r.new_values) for r in snapshots]
    )
    client.cookies.clear()
    assert client.get("/api/simplefin/status").status_code == 401


def test_audit_masks_old_and_new_values_preserves_provenance(client, db_session):
    secret = secrets.token_urlsafe(24)
    source = {"source_hash": "a" * 64, "content_hash": "b" * 64, "digest": "c" * 64}
    fields = {
        key: secret
        for key in (
            "portal_token_hash",
            "hosted_url",
            "send_key",
            "token",
            "payment_token",
            "stripe_secret_key",
            "tax_id",
            "simplefin_access_url",
            "ssn",
            "api_key",
        )
    }
    row = {
        **fields,
        **source,
        "must_change_password": True,
        "nested": [{"smtp_password": secret, "doc_key": "document-1"}],
    }
    log_event(db_session, "invoices", 975, "UPDATE", old_values=row, new_values=row)
    legacy = AuditLog(
        table_name="settings",
        action="UPDATE",
        record_id=975,
        old_values={"key": "simplefin_accounts_cache", "value": json.dumps([secret])},
        new_values={"value": [secret]},
        source="api",
    )
    db_session.add(legacy)
    db_session.commit()
    response = client.get("/api/audit?record_id=975")
    assert response.status_code == 200 and secret not in response.text
    assert len(response.json()) == 2
    stored = (
        db_session.query(AuditLog).filter_by(table_name="invoices", record_id=975).one()
    )
    for snapshot in (stored.old_values, stored.new_values):
        assert secret not in str(snapshot)
        assert all(snapshot[k] == "***" for k in fields)
        assert all(snapshot[k] == value for k, value in source.items())
        assert snapshot["must_change_password"] is True
        assert snapshot["nested"][0]["doc_key"] == "document-1"
    assert secret in legacy.old_values["value"] and row["token"] == secret
    assert (
        redact_values("settings", {"key": "invoice_prefix", "value": "INV"})["value"]
        == "INV"
    )


@pytest.mark.parametrize("kind", ["sk", "rk", "whsec"])
def test_private_stripe_keys_never_go_in_public_settings(client, db_session, kind):
    wrong = kind + "_" + secrets.token_urlsafe(24)
    # Even old unvalidated books must omit a misplaced secret.
    db_session.add(Settings(key="stripe_publishable_key", value=wrong))
    db_session.commit()
    assert wrong not in client.get("/api/settings").text
    assert wrong not in client.get("/api/audit?table_name=settings").text
    for value in (wrong, " " + wrong, [wrong], {"key": wrong}):
        result = client.put("/api/settings", json={"stripe_publishable_key": value})
        assert result.status_code == 422
        assert wrong not in result.text and wrong[-6:] not in result.text
    key = "pk_" + secrets.token_urlsafe(22)
    result = client.put("/api/settings", json={"stripe_publishable_key": key})
    assert result.status_code == 200 and result.json()["stripe_publishable_key"] == key


def test_bad_payloads_explain_the_field_and_never_attach_inputs(client):
    secret = secrets.token_urlsafe(24)
    for method, path, payload in [
        ("POST", "/api/simplefin/claim", {"setup_tokn": secret}),
        ("POST", "/api/simplefin/claim", {"setup_token": [secret]}),
        ("POST", "/api/simplefin/claim", {"setup_token": secret, "note": secret}),
        ("POST", "/api/auth/login", {"password": [secret]}),
        ("PUT", "/api/settings", [{"unknown": secret}]),
        ("POST", "/api/customers", {"api_key": secret, "ssn": secret}),
        ("POST", "/api/customers", {"name": {"nested": [secret]}}),
    ]:
        r = client.request(method, path, json=payload)
        assert r.status_code == 422 and secret not in r.text
        assert all(
            e["loc"] and e["msg"] and e["message"] and e["type"] and "input" not in e
            for e in r.json()["detail"]
        )
    oversized = client.post("/api/auth/login", json={"password": secret * 30})
    assert oversized.status_code == 422 and secret not in oversized.text
    assert oversized.json()["detail"][0]["ctx"]["max_length"] == 512
    # Drop a non-JSON byte body before encoding diagnostic fields.
    response = client.post(
        "/api/simplefin/claim",
        content=b"\xff" + secret.encode(),
        headers={"content-type": "application/octet-stream"},
    )
    assert response.status_code == 422 and secret not in response.text


def test_access_record_obscures_only_token_pages_and_private_queries():
    token = secrets.token_urlsafe(24)
    logger = logging.getLogger("uvicorn.access")
    assert access_log.mask_token_addresses in logger.filters
    for path, expected in [
        (f"/pay/{token}", "/pay/[link]"),
        (
            f"/pay/{token}?status=success&provider=stripe",
            "/pay/[link]?status=success&provider=stripe",
        ),
        (f"/print/{token}/page", "/print/[link]/page"),
        (f"/portal/{token}/profile", "/portal/[link]/profile"),
        (f"/api/ocr/intake/{token}/image", "/api/ocr/intake/[link]/image"),
        (f"/api/portfolio/requests/key/{token}", "/api/portfolio/requests/[key]"),
        (f"/%70ay%2F{token}", "/pay/[link]"),
        (f"https://example.invalid/pay/{token}", "[redacted]"),
        (
            f"/api/qbo/callback?code={token}&state={token}",
            "/api/qbo/callback?[redacted]",
        ),
        (f"/api/search?q={token}", "/api/search?[redacted]"),
        (f"/pay/{token}?status=success&code={token}", "/pay/[link]?[redacted]"),
        ("/api/checks/print/15", "/api/checks/print/15"),
        ("/static/portal/style.css", "/static/portal/style.css"),
    ]:
        record = logging.LogRecord(
            "uvicorn.access",
            logging.INFO,
            __file__,
            1,
            '%s - "%s %s HTTP/%s" %d',
            ("127.0.0.1:5", "GET", path, "1.1", 200),
            None,
        )
        assert logger.filter(record)
        assert record.args[2] == expected
        assert (
            token not in record.getMessage() and 'HTTP/1.1" 200' in record.getMessage()
        )


def test_data_error_keeps_diagnostic_without_parameters(client, monkeypatch, caplog):
    secret = secrets.token_urlsafe(24)

    def refused(*args, **kwargs):
        raise DataError("SQL", {"key": secret}, Exception(secret))

    monkeypatch.setattr("app.routes.settings.get_all_settings", refused)
    r = client.get("/api/settings")
    assert r.status_code == 422
    assert "GET /api/settings (DataError)" in caplog.text
    assert secret not in caplog.text and secret not in r.text


def test_token_page_referrer_policy_on_bad_link(client):
    response = client.get("/pay/" + secrets.token_urlsafe(24))
    assert response.status_code == 404
    assert response.headers["referrer-policy"] == "no-referrer"


def test_display_labels_keep_dates_branches_and_distinguishing_digits():
    for label in (
        "Payroll 2026",
        "Tax 2025-2026",
        "Savings 2026-01-15",
        "Q4 2026 2027",
        "2024 2025 2026 plan",
        "Branch 0042",
        "Reserve 123456",
        "Operating …0123",
    ):
        assert last_four_only(label) == label
    digits = "90" * 5 + "0123"
    for number in (digits, " ".join(["9090", "9090", "0123"]), "9090-9090 0123"):
        assert last_four_only("Checking " + number) == "Checking …0123"
    txn = dict(
        id="bank-" + digits, payee="Label " + digits, posted=1785542400, amount="-1.01"
    )
    rows, errors = simplefin_service.to_import_rows(
        {"name": "Operating " + digits, "transactions": [txn, {}]}
    )
    assert "Operating …0123" in errors[0] and digits not in errors[0]
    assert rows[0]["fitid"] == txn["id"] and rows[0]["payee"] == txn["payee"]


def test_old_cache_only_masks_labels_on_read(client, db_session):
    digits = "87" * 6
    label = "Operating " + digits
    key = "opaque-" + "63" * 8
    raw = json.dumps([{"id": key, "name": label, "org": "Bank " + digits}])
    set_setting(db_session, "simplefin_accounts_cache", raw)
    set_setting(db_session, "simplefin_account_map", json.dumps({key: 14}))
    db_session.commit()
    response = client.get("/api/simplefin/status")
    assert response.status_code == 200 and digits not in response.text
    assert response.json()["accounts"] == [
        {"id": key, "name": "Operating …8787", "org": "Bank …8787"}
    ]
    assert response.json()["account_map"] == {key: 14}
    db_session.expire_all()
    assert get_setting_raw(db_session, "simplefin_accounts_cache") == raw


def test_reconnect_selects_by_exact_id_even_when_masked_labels_match(
    client, db_session, monkeypatch
):
    from tests.test_simplefin import _mk_bank_account

    bank = _mk_bank_account(db_session).id
    numbers = ["01" * 4 + "1234", "87" * 4 + "1234"]
    feed = {
        "accounts": [
            dict(
                id=f"bridge-{index}",
                name="Reserve " + number,
                org={"name": "Example"},
                balance="10.00",
                currency="USD",
            )
            for index, number in enumerate(numbers)
        ]
    }
    monkeypatch.setattr(
        simplefin_service,
        "claim_access_url",
        lambda token: "https://example.invalid/feed",
    )
    monkeypatch.setattr(
        simplefin_service, "fetch_accounts", lambda *args, **kwargs: feed
    )
    for index in (0, 1):
        response = client.post(
            "/api/simplefin/claim", json={"setup_token": secrets.token_urlsafe(20)}
        )
        assert response.status_code == 200
        rows = response.json()["accounts"]
        assert [r["name"] for r in rows] == ["Reserve …1234", "Reserve …1234"]
        assert [r["id"] for r in rows] == ["bridge-0", "bridge-1"]
        mapping = {rows[index]["id"]: bank}
        mapped = client.post("/api/simplefin/map", json={"mapping": mapping})
        assert mapped.status_code == 200 and mapped.json()["account_map"] == mapping
        assert client.post("/api/simplefin/sync").status_code == 200
        status = client.get("/api/simplefin/status").json()
        assert status["accounts"] == rows and status["account_map"] == mapping
        db_session.expire_all()
        cached = get_setting_raw(db_session, "simplefin_accounts_cache")
        assert json.loads(cached) == rows
        assert all(n not in cached and n not in response.text for n in numbers)
        assert client.post("/api/simplefin/disconnect").status_code == 200
    assert [a["name"] for a in feed["accounts"]] == ["Reserve " + n for n in numbers]
