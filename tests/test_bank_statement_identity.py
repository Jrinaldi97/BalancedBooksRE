"""Legacy feed matching must preserve distinct bank evidence."""

from datetime import date
from decimal import Decimal

import pytest

from app.models.bank_rules import BankRule
from app.models.banking import BankAccount, BankTransaction
from app.models.transactions import Transaction
from app.services.bank_csv_import import import_csv_transactions
from app.services.ofx_import import (
    ConflictingBankIdentity,
    UnreadableStatement,
    _parse_ofx_fallback,
    import_transactions,
    parse_ofx,
)
from tests.test_bank_feed_review import (
    _bank_line,
    _expense,
    feed as _feed,
    vendor as _vendor,
)
from tests.test_portfolio_bank_files import statement

feed = _feed
vendor = _vendor


def _statement(number, fitid="F1", amount="-45.00"):
    return dict(
        fitid=fitid,
        date=date(2026, 9, 3),
        amount=Decimal(amount),
        payee="CHECK",
        check_number=number,
    )


def test_another_check_number_cannot_clear_the_only_nearby_check(
    client, db_session, seed_accounts, feed, vendor
):
    expense = _expense(client, seed_accounts, vendor, "45", 3, reference="405")
    result = import_transactions(db_session, feed["id"], [_statement("00406")])
    assert result["matched"] == 0
    assert not _bank_line(db_session, expense["id"], seed_accounts["1000"].id).cleared
    line = db_session.query(BankTransaction).one()
    assert line.match_status == "unmatched" and line.transaction_line_id is None
    # Contradictory numbers are excluded only from automatic matching.
    manual = client.get(f"/api/banking/transactions/{line.id}/candidates").json()
    assert [item["reference"] for item in manual] == ["405"]


@pytest.mark.parametrize("reference", ["406", "ACH-ABC", ""])
def test_prefer_same_check_ignoring_zeros_and_allow_uncontradicted_reference(
    client, db_session, seed_accounts, feed, vendor, reference
):
    _expense(client, seed_accounts, vendor, "45", 3, reference="405")
    actual = _expense(client, seed_accounts, vendor, "45", 4, reference=reference)
    result = import_transactions(db_session, feed["id"], [_statement("00406")])
    assert result["matched"] == 1
    line = db_session.query(BankTransaction).one()
    assert line.transaction_id == actual["id"] and line.check_number == "00406"


def test_a_second_id_stays_in_review_after_the_first_one_clears(
    client, db_session, seed_accounts, feed, vendor
):
    _expense(client, seed_accounts, vendor, "45", 3, reference="405")
    one = import_transactions(db_session, feed["id"], [_statement("405")])
    two = import_transactions(db_session, feed["id"], [_statement("406", "F2")])
    assert (one["matched"], two["imported"], two["matched"]) == (1, 1, 0)
    assert (
        db_session.query(BankTransaction).filter_by(import_id="F2").one().match_status
        == "unmatched"
    )
    assert (
        import_transactions(db_session, feed["id"], [_statement("406", "F2")])[
            "skipped"
        ]
        == 1
    )


def test_stale_manual_match_cannot_link_a_voided_posting_or_its_reversal(
    client, db_session, seed_accounts, feed, vendor
):
    expense = _expense(client, seed_accounts, vendor, "45", 3, reference="405")
    assert client.post(f"/api/expenses/{expense['id']}/void").status_code == 200
    reversal = (
        db_session.query(Transaction)
        .filter_by(source_type="expense_void", source_id=expense["id"])
        .one()
    )
    transactions = [_statement("405"), _statement("405", "F2", "45")]
    assert import_transactions(db_session, feed["id"], transactions)["matched"] == 0
    for fitid, txn in [("F1", expense["id"]), ("F2", reversal.id)]:
        row = db_session.query(BankTransaction).filter_by(import_id=fitid).one()
        bank_line = _bank_line(db_session, txn, seed_accounts["1000"].id)
        refusal = client.post(
            f"/api/banking/transactions/{row.id}/match", json={"line_id": bank_line.id}
        )
        assert refusal.status_code == 400 and "voided" in refusal.json()["detail"]
        assert not bank_line.cleared


def test_csv_multiplicity_and_pre_upgrade_ids_survive_reordered_overlaps(
    db_session, feed
):
    def upload(*numbers):
        csv = "Date,Description,Amount,Check #\n" + "".join(
            f"09/03/2026,CHECK,-45.00,{number}\n" for number in numbers
        )
        return import_csv_transactions(db_session, feed["id"], csv)

    assert upload("405", "406")["imported"] == 2
    originals = db_session.query(BankTransaction).order_by(BankTransaction.id).all()
    assert len({txn.import_id for txn in originals}) == 2
    # Historic keys ended with the occurrence across *all* check numbers.
    for index, row in enumerate(originals):
        row.import_id = row.import_id.rpartition("_")[0] + f"_{index}"
    db_session.commit()
    assert upload("00406")["skipped"] == 1
    more = upload("407", "406", "405", "00405")
    assert (more["skipped"], more["imported"]) == (2, 2)
    assert upload("405", "405", "00406", "407")["skipped"] == 4
    rows = db_session.query(BankTransaction).order_by(BankTransaction.id).all()
    assert [t.check_number for t in rows] == ["405", "406", "407", "00405"]
    assert len({t.import_id for t in rows}) == 4


def test_fallback_reader_keeps_a_lowercase_check_tag():
    rows = _parse_ofx_fallback(statement().decode("cp1252"))
    assert [row["check_number"] for row in rows] == ["0004", None]


def test_exact_repeat_inside_one_upload_is_consumed_once(db_session, feed):
    result = import_transactions(
        db_session, feed["id"], [_statement("405"), _statement("00405")]
    )
    assert (result["imported"], result["skipped"]) == (1, 1)
    assert db_session.query(BankTransaction).one().check_number == "405"


@pytest.mark.parametrize("value", [b"-11.255", b"-0.001", b"0"])
def test_ofx_and_fallback_reject_subcent_or_empty_movements(db_session, feed, value):
    raw = statement().replace(b"-11.25", value)
    with pytest.raises(UnreadableStatement):
        parse_ofx(raw)
    with pytest.raises(UnreadableStatement):
        _parse_ofx_fallback(raw.decode("cp1252"))
    with pytest.raises(ConflictingBankIdentity):
        import_transactions(
            db_session, feed["id"], [_statement("405", amount=value.decode())]
        )
    assert db_session.query(BankTransaction).count() == 0


@pytest.mark.parametrize(
    "change", [dict(payee="Another vendor"), dict(memo="Other invoice")]
)
def test_same_fitid_cannot_hide_changed_recipients_or_memos(db_session, feed, change):
    row = dict(_statement("405"), memo="Original invoice")
    with pytest.raises(ConflictingBankIdentity):
        import_transactions(db_session, feed["id"], [row, dict(row, **change)])
    assert db_session.query(BankTransaction).count() == 0
    assert import_transactions(db_session, feed["id"], [row])["imported"] == 1
    with pytest.raises(ConflictingBankIdentity):
        import_transactions(db_session, feed["id"], [dict(row, **change)])
    assert db_session.query(BankTransaction).one().description == "Original invoice"


@pytest.mark.parametrize("fitid", [None, "", "  ", "F1 "])
def test_legacy_requires_an_unambiguous_posted_id(db_session, feed, fitid):
    with pytest.raises(ConflictingBankIdentity):
        import_transactions(db_session, feed["id"], [_statement("405", fitid=fitid)])
    assert db_session.query(BankTransaction).count() == 0


def test_ambiguous_historical_fitid_never_selects_one_arbitrary_row(db_session, feed):
    row = _statement("405")
    assert import_transactions(db_session, feed["id"], [row])["imported"] == 1
    db_session.add(
        BankTransaction(
            bank_account_id=feed["id"],
            date=row["date"],
            amount=Decimal("-50.00"),
            payee="CHECK",
            check_number="405",
            import_id="F1",
            import_source="ofx",
            match_status="unmatched",
        )
    )
    db_session.flush()
    for amount in ("-45.00", "-50.00"):
        with pytest.raises(ConflictingBankIdentity):
            import_transactions(
                db_session, feed["id"], [dict(row, amount=Decimal(amount))]
            )
    assert db_session.query(BankTransaction).count() == 2


@pytest.mark.parametrize(
    "old,new", [(b"-11.25", b"-11.26"), (b"0004", b"0005"), (b"20260131", b"20260130")]
)
def test_conflicting_bank_id_blocks_the_upload_without_revealing_it(
    client, db_session, feed, old, new
):
    def upload(content):
        return client.post(
            f"/api/bank-import/import/{feed['id']}",
            files={"file": ("checking.qbo", content, "application/x-ofx")},
        )

    assert upload(statement()).json()["imported"] == 2
    refusal = upload(statement().replace(old, new).replace(b"bank-b", b"bank-c"))
    assert refusal.status_code == 409
    assert "bank-a" not in refusal.text
    assert db_session.query(BankTransaction).count() == 2


def _rule(db_session, seed_accounts):
    db_session.add(
        BankRule(
            name="Review checks", pattern="CHECK", account_id=seed_accounts["6900"].id
        )
    )
    db_session.commit()


def test_rule_runs_and_later_imports_preserve_saved_categories(
    client, db_session, seed_accounts, feed
):
    _rule(db_session, seed_accounts)
    import_transactions(db_session, feed["id"], [_statement("405")])
    row = db_session.query(BankTransaction).one()
    assert row.category_account_id == seed_accounts["6900"].id
    response = client.patch(
        f"/api/banking/transactions/{row.id}",
        json={"category_account_id": seed_accounts["6000"].id},
    )
    assert response.status_code == 200
    assert client.post("/api/bank-rules/apply").json()["matched"] == 0
    import_transactions(db_session, feed["id"], [_statement("406", "F2")])
    db_session.expire_all()
    categories = {
        t.import_id: t.category_account_id for t in db_session.query(BankTransaction)
    }
    assert categories == {
        "F1": seed_accounts["6000"].id,
        "F2": seed_accounts["6900"].id,
    }


@pytest.mark.parametrize("source", ["csv", "ofx"])
def test_late_import_failure_rolls_back_rows_categories_and_bank_clearing(
    client, db_session, seed_accounts, feed, vendor, monkeypatch, source
):
    from app.services import bank_matching

    _rule(db_session, seed_accounts)
    expense = _expense(client, seed_accounts, vendor, "45", 3, reference="405")
    # The client uses a nested savepoint inside this fixture's session.
    # Commit the prior expense before the separate bank import starts.
    db_session.commit()
    original = bank_matching.auto_match

    def fail_after_matching(db, bank, rows):
        assert original(db, bank, rows) == 1
        db.flush()
        assert rows[0].category_account_id == seed_accounts["6900"].id
        raise RuntimeError("simulated final-stage failure")

    def upload():
        if source == "csv":
            csv = "Date,Description,Amount,Check #\n09/03/2026,CHECK,-45.00,405\n"
            return import_csv_transactions(db_session, feed["id"], csv)
        return import_transactions(db_session, feed["id"], [_statement("405")])

    with monkeypatch.context() as patch:
        patch.setattr(bank_matching, "auto_match", fail_after_matching)
        with pytest.raises(RuntimeError, match="final-stage"):
            upload()
    assert db_session.query(BankTransaction).count() == 0
    assert not _bank_line(db_session, expense["id"], seed_accounts["1000"].id).cleared
    assert upload()["matched"] == 1
    assert upload()["skipped"] == 1


def test_feed_does_not_commit_earlier_accounts_when_a_later_one_fails(
    db_session, monkeypatch
):
    from app.services import bank_matching, simplefin_service

    accounts = [BankAccount(name=name) for name in ("Checking", "Savings")]
    db_session.add_all(accounts)
    db_session.commit()
    mapping = {a.name: a.id for a in accounts}
    data = {
        "accounts": [
            {
                "id": name,
                "transactions": [{"id": "one", "amount": "-45", "posted": 1788408000}],
            }
            for name in mapping
        ]
    }

    def fail_second(db, bank, rows):
        if bank.name == "Savings":
            assert db.query(BankTransaction).count() == 2
            raise RuntimeError("second account failed")
        return 0

    monkeypatch.setattr(bank_matching, "auto_match", fail_second)
    with pytest.raises(RuntimeError, match="second account"):
        simplefin_service.sync_accounts(db_session, data, mapping)
    assert db_session.query(BankTransaction).count() == 0


def test_feed_conflict_does_not_advance_sync_or_keep_earlier_account_rows(
    authed_client, db_session, monkeypatch
):
    import json

    from app.services import simplefin_service
    from app.services.settings_service import get_setting_raw, set_setting
    from tests.test_simplefin import ACCESS_URL

    accounts = [BankAccount(name=name) for name in ("First", "Next")]
    db_session.add_all(accounts)
    db_session.flush()
    set_setting(db_session, "simplefin_access_url", ACCESS_URL)
    set_setting(
        db_session,
        "simplefin_account_map",
        json.dumps({a.name: a.id for a in accounts}),
    )
    db_session.commit()
    line = {"id": "private-reference", "amount": "-45", "posted": 1788408000}
    data = {
        "accounts": [
            {"id": "First", "transactions": [line]},
            {"id": "Next", "transactions": [line, dict(line, amount="-46")]},
        ]
    }
    monkeypatch.setattr(
        simplefin_service, "fetch_accounts", lambda *args, **kwargs: data
    )
    refusal = authed_client.post("/api/simplefin/sync")
    assert refusal.status_code == 409 and "private-reference" not in refusal.text
    assert not get_setting_raw(db_session, "simplefin_last_sync")
    assert db_session.query(BankTransaction).count() == 0


def test_feed_window_overlap_keeps_postings_and_conflicting_facts(monkeypatch):
    from app.services import simplefin_service

    payment = {"id": "paid", "amount": "-45", "posted": 1788408000}
    posted = [payment, dict(payment, amount="-46"), dict(payment, payee="Other vendor")]
    batches = iter([[dict(payment, pending=True)], [payment, *posted]])
    monkeypatch.setattr(
        simplefin_service,
        "fetch_accounts",
        lambda *args, **kwargs: {
            "accounts": [{"id": "account", "transactions": next(batches)}]
        },
    )
    data = simplefin_service.fetch_history("", date(2026, 1, 1), date(2026, 5, 1))
    assert data["accounts"][0]["transactions"] == posted


def test_feed_zero_id_is_stable_but_missing_ids_are_never_invented(monkeypatch):
    from app.services import simplefin_service as feed_service

    payment = {"id": 0, "amount": "-45", "posted": 1788408000}
    batches = iter([[payment], [dict(payment, id="0"), dict(payment, id=None)]])
    monkeypatch.setattr(
        feed_service,
        "fetch_accounts",
        lambda *args, **kwargs: {
            "accounts": [{"id": "account", "transactions": next(batches)}]
        },
    )
    data = feed_service.fetch_history("", date(2026, 1, 1), date(2026, 5, 1))
    rows, errors = feed_service.to_import_rows(data["accounts"][0])
    assert [row["fitid"] for row in rows] == ["0"]
    assert len(errors) == 1 and "without a stable id" in errors[0]
