"""Bank statements must retain exact cents and unique evidence for clearing."""

import json
from decimal import Decimal

import pytest

from app.models.banking import BankTransaction
from app.services import simplefin_service
from app.services.bank_csv_import import import_csv_transactions, parse_csv
from app.services.ofx_import import ConflictingBankIdentity, import_transactions
from app.services.settings_service import get_setting_raw, set_setting
from tests.test_bank_csv_import import (
    CHASE_CHECKING_CSV,
    CHASE_CREDIT_CSV,
    PAYPAL_NEW_CSV,
    PAYPAL_OLD_CSV,
)
from tests.test_bank_feed_review import (
    _bank_line,
    _expense,
    _lines,
    feed as _feed,
    vendor as _vendor,
)
from tests.test_simplefin import ACCESS_URL

feed = _feed
vendor = _vendor


@pytest.mark.parametrize(
    "text",
    [
        "Date,Description,Amount\n09/03/2026,SHOP,-11.255\n",
        'Date,Description,Amount\n09/03/2026,SHOP,"12,34"\n',
        "Date,Description,Amount\n09/03/2026,SHOP,12,34\n",
        "Date,Description,Amount\n09/03/2026,SHOP,1 2\n",
        "Date,Description,Amount\n09/03/2026,SHOP,(-45)\n",
        "Date,Description,Debit,Credit\n09/03/2026,SHOP,12.004,\n",
        "Date,Description,Debit,Credit\n09/03/2026,SHOP,4,7\n",
        'Date,Description,Amount,Running Bal.\n09/03/2026,SHOP,"1.234,56",93\n',
        CHASE_CHECKING_CSV.replace("-4.50", "-4.50000000000000000000000000001", 1),
        CHASE_CHECKING_CSV.replace("-4.50", "-1,234.56", 1),
        CHASE_CREDIT_CSV.replace("-89.99", "NaN"),
        CHASE_CREDIT_CSV.replace("-89.99", "1e999999999"),
        CHASE_CREDIT_CSV.replace("-89.99", "1000000000000.01"),
        PAYPAL_NEW_CSV.replace("-7.55", "-7.555"),
        PAYPAL_OLD_CSV.replace('"100.00"', '"100.001"'),
    ],
)
def test_malformed_or_inexact_amount_stops_the_whole_file(text):
    result = parse_csv(text)
    assert result["transactions"] == []
    assert "row" in result["error"]


def test_preview_and_import_refuse_partial_or_rounded_csv(client, db_session, feed):
    text = (
        "Date,Description,Amount\n09/02/2026,SHOP,12.00\n09/03/2026,PRIVATE,-11.255\n"
    )
    files = {"file": ("upload.csv", text.encode(), "text/csv")}
    preview = client.post("/api/bank-import/preview-csv", files=files)
    confirm = client.post(f"/api/bank-import/import-csv/{feed['id']}", files=files)
    assert preview.status_code == confirm.status_code == 200
    assert preview.json()["count"] == confirm.json()["imported"] == 0
    assert confirm.json()["errors"] == [preview.json()["error"]]
    assert "row 3" in preview.json()["error"]
    assert "PRIVATE" not in preview.text + confirm.text
    assert db_session.query(BankTransaction).count() == 0


def test_strict_amounts_still_accept_bank_currency_notation():
    text = (
        'Date,Description,Amount\n09/02/2026,SHOP,"($1,234.500)"\n'
        '09/03/2026,SHOP,"$1 234.50-"\n09/04/2026,SHOP,$-1234.5\n'
        "09/05/2026,SHOP,-$ 1234.5000\n"
    )
    rows = parse_csv(text)["transactions"]
    assert [r["amount"] for r in rows] == [Decimal("-1234.50")] * 4


def test_named_layout_replay_matches_old_decimal_scales_without_losing_copies(
    db_session, feed
):
    def upload(*lines):
        csv = "Details,Posting Date,Description,Amount,Type,Balance,Check or Slip #\n"
        csv += "".join(
            f"DEBIT,09/03/2026,CHECK,{value},CHECK,50,{number}\n"
            for value, number in lines
        )
        return import_csv_transactions(db_session, feed["id"], csv)

    assert upload(("-45", "405"), ("-45.0", "406"))["imported"] == 2
    originals = db_session.query(BankTransaction).order_by(BankTransaction.id).all()
    # Existing installations include unpadded amounts and a cross-check index.
    for index, (txn, old) in enumerate(zip(originals, ("-45", "-45.0"))):
        base = txn.import_id.rpartition("_")[0].replace("_-45.00_", f"_{old}_")
        txn.import_id = f"{base}_{index}"
    db_session.commit()
    old_ids = [txn.import_id for txn in originals]
    repeated = upload(("-45.0000", "00406"), ("-45.00", "405"), ("-45", "405"))
    assert (repeated["skipped"], repeated["imported"]) == (2, 1)
    assert upload(("-45.0", "405"), ("-45", "406"), ("-45.00", "405"))["skipped"] == 3
    assert [txn.import_id for txn in originals] == old_ids
    assert db_session.query(BankTransaction).count() == 3


@pytest.mark.parametrize(
    "amount", ["NaN", "Infinity", "0", "-0.001", "1e9999999999", "not-a-number"]
)
def test_invalid_posted_amount_is_a_feed_conflict_but_pending_is_ignored(amount):
    movement = {"id": "private", "amount": amount, "posted": 1788408000}
    pending = dict(movement, pending=True)
    assert simplefin_service.to_import_rows({"transactions": [pending]}) == ([], [])
    with pytest.raises(ConflictingBankIdentity, match="exact to cents") as exc:
        simplefin_service.to_import_rows({"transactions": [movement]})
    assert "private" not in str(exc.value)


def test_feed_precision_error_does_not_advance_the_sync_cursor(
    authed_client, db_session, feed, monkeypatch
):
    set_setting(db_session, "simplefin_access_url", ACCESS_URL)
    set_setting(db_session, "simplefin_account_map", json.dumps({"A": feed["id"]}))
    db_session.commit()
    line = {"id": "valid", "amount": "-45.000", "posted": 1788408000}
    invalid = dict(line, id="private", amount="-11.255")
    account = {"id": "A", "transactions": [line, invalid]}
    monkeypatch.setattr(
        simplefin_service, "fetch_accounts", lambda *a, **k: {"accounts": [account]}
    )
    refusal = authed_client.post("/api/simplefin/sync")
    assert refusal.status_code == 409 and "private" not in refusal.text
    assert not get_setting_raw(db_session, "simplefin_last_sync")
    assert db_session.query(BankTransaction).count() == 0


@pytest.mark.parametrize("reverse", [True, False])
def test_exact_check_outranks_a_nearer_weak_line_in_either_file_order(
    client, db_session, seed_accounts, feed, vendor, reverse
):
    expense = _expense(client, seed_accounts, vendor, "45", 3, reference="405")
    lines = _lines((3, "-45", "OTHER MERCHANT"), (5, "-45", "City Water"))
    lines[1]["check_number"] = "00405"
    result = import_transactions(
        db_session, feed["id"], lines[::-1] if reverse else lines
    )
    assert result["matched"] == 1
    matched = db_session.query(BankTransaction).filter_by(match_status="auto").one()
    assert matched.import_id == "F1" and matched.transaction_id == expense["id"]
    assert (
        db_session.query(BankTransaction).filter_by(import_id="F0").one().transaction_id
        is None
    )


@pytest.mark.parametrize("checks", [(None, None), ("405", "00405")])
def test_equal_statement_claims_never_clear_one_ledger_line_by_input_order(
    client, db_session, seed_accounts, feed, vendor, checks
):
    expense = _expense(client, seed_accounts, vendor, "45", 3, reference="405")
    rows = _lines((2, "-45", "First"), (4, "-45", "Second"))
    for row, number in zip(rows, checks):
        row["check_number"] = number
    result = import_transactions(db_session, feed["id"], rows)
    assert result["matched"] == 0
    assert not _bank_line(db_session, expense["id"], seed_accounts["1000"].id).cleared
    assert (
        db_session.query(BankTransaction).filter_by(match_status="unmatched").count()
        == 2
    )


def test_unreferenced_line_cannot_resolve_an_ambiguous_pair_of_exact_checks(
    client, db_session, seed_accounts, feed, vendor
):
    for day in (2, 4):
        _expense(client, seed_accounts, vendor, "45", day, reference="405")
    rows = _lines((2, "-45", "OTHER MERCHANT"), (3, "-45", "City Water"))
    rows[1]["check_number"] = "405"
    assert import_transactions(db_session, feed["id"], rows)["matched"] == 0


def test_blank_reference_cannot_reuse_a_historical_check_id(db_session, feed):
    def upload(*numbers):
        csv = "Date,Description,Amount,Check #\n" + "".join(
            f"09/03/2026,CHECK,-45.00,{number}\n" for number in numbers
        )
        return import_csv_transactions(db_session, feed["id"], csv)

    assert upload("405", "")["imported"] == 2
    originals = db_session.query(BankTransaction).order_by(BankTransaction.id).all()
    for index, txn in enumerate(originals):
        txn.import_id = txn.import_id.rpartition("_")[0] + f"_{index}"
    db_session.commit()
    assert upload("", "", "405")["imported"] == 1
    assert upload("405", "", "")["skipped"] == 3
    assert len({txn.import_id for txn in db_session.query(BankTransaction)}) == 3


def test_distinct_remaining_lines_still_clear_after_reserving_the_check(
    client, db_session, seed_accounts, feed, vendor
):
    checked = _expense(client, seed_accounts, vendor, "45", 3, reference="405")
    other = _expense(client, seed_accounts, vendor, "45", 2)
    rows = _lines((3, "-45", "OTHER MERCHANT"), (4, "-45", "City Water"))
    rows[1]["check_number"] = "00405"
    assert import_transactions(db_session, feed["id"], rows)["matched"] == 2
    assert {
        bt.import_id: bt.transaction_id for bt in db_session.query(BankTransaction)
    } == {
        "F0": other["id"],
        "F1": checked["id"],
    }
