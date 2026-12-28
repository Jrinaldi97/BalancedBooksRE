"""Native bank import in Chromium, using only the disposable authenticated company."""

import hashlib

import pytest

from app.portfolio.models import BankObservation
from tests.test_balancedbooks_portfolio import account, entity, portfolio as _portfolio
from tests.test_portfolio_bank_files import statement
from tests.test_portfolio_legacy_imports import workbook

sync_api = pytest.importorskip("playwright.sync_api")
from tests.test_theme_contrast import (  # noqa: E402,F401
    browser_fixture,
    portfolio_page_fixture,
)

portfolio = _portfolio
expect = sync_api.expect
CSV = b"Date,Description,Amount\n2026-01-02,Monthly fee,-4.50\n"
COMMAND = "**/api/portfolio/commands"


def _open(page, name, data):
    page.set_default_timeout(6000)
    page.get_by_role("button", name="Import bank data").click()
    dialog = page.get_by_role("dialog")
    dialog.get_by_label("Export file").set_input_files(
        {"name": name, "mimeType": "application/octet-stream", "buffer": data}
    )
    return dialog


def _preview(dialog):
    dialog.get_by_role("button", name="Preview", exact=True).click()


def _import(page, dialog):
    with page.expect_response(COMMAND) as result:
        dialog.get_by_role("button", name="Import bank rows").click()
    assert result.value.ok, result.value.text()
    expect(dialog).to_have_count(0)
    return result.value.request.post_data_json, result.value.json()


def test_split_tsv_exposes_all_rows_and_imports_only_into_chosen_holder(
    portfolio, portfolio_page
):
    db, _, _, *_ = portfolio
    second = account(
        db, entity(db, "Second"), "bank", "asset", "bank", coverage_start="2026-01-01"
    )
    page = portfolio_page
    page.reload()
    page.wait_for_selector(".re-workspace")
    page.set_viewport_size({"width": 960, "height": 730})
    raw = (
        "Date\tDescription\tDebit\tCredit\tCheck\tID\tMethod\n"
        + "".join(
            f"2026-01-13\tWater {n}\t1.01\t\t00{n}\titem-{n}\tCheck\n"
            for n in range(1, 26)
        )
        + "2026-01-14\t<em>Rent</em>\t\t80.27\t\titem-26\tACH\n"
    ).encode()
    dialog = _open(page, "ledger.tsv", raw)
    selector = dialog.get_by_label("Bank account")
    expect(selector).to_have_value("")
    selector.select_option(str(second))
    dialog.get_by_label("Amount format").select_option("split")
    expect(dialog.get_by_label("Signed amount column")).to_be_hidden()
    for field, header in (
        ("Reference or check", "Check"),
        ("External ID", "ID"),
        ("Payment Rail", "Method"),
    ):
        dialog.get_by_label(field).fill(header)
    _preview(dialog)
    expect(dialog).to_contain_text("Second")
    expect(dialog).to_contain_text(f"bank (#{second})")
    expect(dialog).to_contain_text("Debits (25) -$25.25")
    expect(dialog).to_contain_text("Credits (1) +$80.27")
    expect(dialog).to_contain_text("Net +$55.02")
    expect(dialog).to_contain_text("Rows 1–25 of 26")
    expect(dialog.get_by_role("columnheader", name="Reference")).to_be_visible()
    expect(dialog.get_by_role("cell", name="001", exact=True)).to_be_visible()
    expect(dialog.get_by_role("button", name="Previous")).to_be_disabled()
    dialog.get_by_role("button", name="Next").click()
    expect(dialog).to_contain_text("Rows 26–26 of 26")
    expect(dialog).to_contain_text("<em>Rent</em>")
    expect(dialog.locator("em")).to_have_count(0)
    expect(dialog).to_contain_text("item-26")
    expect(dialog.get_by_role("button", name="Next")).to_be_disabled()
    dialog.get_by_role("button", name="Previous").click()
    expect(dialog).to_contain_text("Rows 1–25 of 26")
    entered, result = _import(page, dialog)
    assert result["count"] == 26
    assert entered["data"]["source_sha256"] == hashlib.sha256(raw).hexdigest()
    assert entered["data"]["account_id"] == second
    assert db.query(BankObservation).count() == 26
    rows = (
        db.query(BankObservation)
        .filter_by(account_id=second)
        .order_by(BankObservation.id)
        .all()
    )
    assert (rows[0].reference, rows[0].amount_cents, rows[0].payment_rail) == (
        "001",
        -101,
        "Check",
    )
    assert rows[-1].source["provider_transaction_id"] == "item-26"
    assert rows[-1].source["physical_row"] == 27
    assert all(row.event_id is None for row in rows)


@pytest.mark.parametrize("kind", ["xls", "xlsx"])
def test_excel_requires_correct_sheet_and_preserves_physical_rows(
    portfolio, portfolio_page, kind
):
    page = portfolio_page
    dialog = _open(page, "book." + kind, workbook(kind, sheets=("Savings", "Checking")))
    _preview(dialog)
    expect(dialog.get_by_role("alert")).to_contain_text("sheet")
    dialog.get_by_label("Worksheet name").fill("Checking")
    _preview(dialog)
    expect(dialog).to_contain_text("3 bank movements from book." + kind + " · Checking")
    expect(dialog).to_contain_text("Net -$2,423.45")
    command, _ = _import(page, dialog)
    assert [
        (row["source_sheet"], row["physical_row"]) for row in command["data"]["rows"]
    ] == [("Checking", 2), ("Checking", 4), ("Checking", 5)]


@pytest.mark.parametrize("kind", ["ofx", "qbo", "qfx"])
def test_bank_statement_requires_masked_confirmation_and_preserves_fitid(
    portfolio, portfolio_page, kind
):
    db, _, bank, *_ = portfolio
    page = portfolio_page
    raw = (
        statement()
        .replace(b"fixture-1234", b"123456789654")
        .replace(b"Deposit", b"Deposit 123456789654")
    )
    dialog = _open(page, "bank-123456789654." + kind, raw)
    expect(dialog.get_by_label("Date column")).to_be_hidden()
    _preview(dialog)
    expect(dialog).to_contain_text("••••9654")
    expect(dialog).not_to_contain_text("123456789654")
    expect(dialog).to_contain_text("0004")
    expect(dialog).to_contain_text("Net +$488.75")
    send = dialog.get_by_role("button", name="Import bank rows")
    expect(send).to_be_disabled()
    dialog.get_by_role("checkbox", name="I verified").check()
    expect(send).to_be_enabled()
    command, result = _import(page, dialog)
    assert result["count"] == 2
    assert set(command["data"]) == {
        "account_id",
        "rows",
        "source_sha256",
        "source_name",
    }
    assert command["data"]["account_id"] == bank
    assert command["data"]["source_sha256"] == hashlib.sha256(raw).hexdigest()
    assert command["data"]["rows"][0]["external_id_kind"] == "ofx_fitid"
    assert (
        db.get(BankObservation, result["observation_ids"][1]).description
        == "Deposit 123456789654"
    )


def test_short_bank_identifier_does_not_corrupt_dates_or_references(
    portfolio, portfolio_page
):
    raw = statement().replace(b"fixture-1234", b"1").replace(b"0004", b"0014")
    dialog = _open(portfolio_page, "short.qbo", raw)
    _preview(dialog)
    expect(dialog).to_contain_text("USD bank account •••• belongs")
    expect(dialog).to_contain_text("2026-01-31")
    expect(dialog).to_contain_text("0014")


def test_credit_card_statement_never_reaches_a_bank_command(portfolio, portfolio_page):
    raw = (
        statement()
        .replace(b"BANKMSGSRSV1", b"CREDITCARDMSGSRSV1")
        .replace(b"STMTTRNRS", b"CCSTMTTRNRS")
        .replace(b"STMTRS", b"CCSTMTRS")
        .replace(b"BANKACCTFROM", b"CCACCTFROM")
    )
    dialog = _open(portfolio_page, "card.qfx", raw)
    _preview(dialog)
    expect(dialog.get_by_role("alert")).to_contain_text("credit card statement")
    expect(dialog.get_by_role("button", name="Import bank rows")).to_have_count(0)
    assert portfolio[0].query(BankObservation).count() == 0


def test_full_totals_do_not_lose_cents_above_safe_integer_range(
    portfolio, portfolio_page
):
    raw = b"Date,Description,Amount\n" + b"2026-01-13,Deposit,999999999999.99\n" * 101
    dialog = _open(portfolio_page, "large.csv", raw)
    _preview(dialog)
    expect(dialog).to_contain_text("Net +$100,999,999,999,998.99")
    dialog.get_by_role("button", name="Close").click()
    assert portfolio[0].query(BankObservation).count() == 0


def _hold_first_response(page, suffix):
    """Delay delivery of one real server response to simulate a slow connection."""
    page.evaluate(
        """suffix => {
        const fetch = window.fetch;
        window.fetch = async (...args) => {
            const result = await fetch(...args);
            if (!String(args[0]).endsWith(suffix)) return result;
            window.fetch = fetch;
            const lost = await new Promise(resolve => {
                window.finishResponse = resolve;
                document.documentElement.dataset.delayed = 'yes';
            });
            if (lost) throw new TypeError('The response was interrupted');
            return result;
        };
    }""",
        suffix,
    )


def test_cancelled_preview_cannot_replace_a_new_upload(portfolio, portfolio_page):
    page = portfolio_page
    _hold_first_response(page, "/imports/preview")
    dialog = _open(page, "old.csv", CSV)
    _preview(dialog)
    expect(page.locator("html")).to_have_attribute("data-delayed", "yes")
    dialog.get_by_role("button", name="Close").click()
    expect(dialog).to_have_count(0)
    dialog = _open(page, "new.csv", CSV.replace(b"Monthly fee", b"Repair"))
    _preview(dialog)
    expect(dialog).to_contain_text("Repair")
    page.evaluate("window.finishResponse(false)")
    expect(dialog).to_have_count(1)
    command, result = _import(page, dialog)
    assert command["data"]["source_name"] == "new.csv"
    assert (
        portfolio[0].get(BankObservation, result["observation_ids"][0]).description
        == "Repair"
    )


def test_interrupted_commit_reuses_the_bound_request_without_duplicate_posting(
    portfolio, portfolio_page
):
    page = portfolio_page
    connection = page.evaluate("PortfolioPage.context.connection")
    dialog = _open(page, "one.csv", CSV)
    _preview(dialog)
    _hold_first_response(page, "/portfolio/commands")
    with page.expect_response(COMMAND) as first:
        dialog.get_by_role("button", name="Import bank rows").click()
    expect(page.locator("html")).to_have_attribute("data-delayed", "yes")
    expect(dialog.get_by_role("button", name="Close")).to_be_disabled()
    page.keyboard.press("Escape")
    expect(dialog).to_be_visible()
    page.evaluate("window.finishResponse(true)")
    expect(dialog.get_by_role("alert")).to_contain_text("Retry here")
    retry, recovered = _import(page, dialog)
    assert retry == first.value.request.post_data_json
    assert retry["expected_connection"] == {
        k: connection[k] for k in ("company_session_id", "command_schema_digest")
    }
    assert recovered["replayed"] and recovered["count"] == 1
    assert portfolio[0].query(BankObservation).count() == 1


def test_changed_company_blocks_the_reviewed_import(portfolio, portfolio_page):
    from app.services.settings_service import set_setting

    db = portfolio[0]
    page = portfolio_page
    dialog = _open(page, "one.csv", CSV)
    _preview(dialog)
    expect(dialog).to_contain_text("Monthly fee")
    set_setting(db, "company_session_id", "synthetic-replacement-book")
    db.commit()
    with page.expect_response(COMMAND) as response:
        dialog.get_by_role("button", name="Import bank rows").click()
    assert response.value.status == 409
    assert response.value.json()["detail"]["code"] == "connection_precondition_failed"
    expect(dialog.get_by_role("alert")).to_contain_text("Company")
    assert db.query(BankObservation).count() == 0
