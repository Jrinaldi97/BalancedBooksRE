"""Exercise both periods and private files in the production portfolio shell."""

from tests.test_theme_contrast import (  # noqa: F401
    browser_fixture,
    portfolio_page_fixture,
)
from tests.test_balancedbooks_portfolio import portfolio as _portfolio, journal, ln
import pytest
from app.portfolio import models as m
from tests.test_portfolio_property_summary import _entries
from tests.test_portfolio_check_register import _check
from tests.test_balancedbooks_portfolio import bank_rows

expect = pytest.importorskip("playwright.sync_api").expect
portfolio = _portfolio


@pytest.mark.parametrize("mode", ["light", "dark"])
def test_compared_screens(portfolio_page, portfolio, monkeypatch, tmp_path, mode):
    db, e, bank, expense, income = portfolio
    journal(db, e, "2026-01-14", [ln(bank, 3094), ln(income, -3094)])
    journal(db, e, "2026-02-16", [ln(bank, 6264), ln(income, -6264)])
    journal(db, e, "2026-02-17", [ln(bank, -1407), ln(expense, 1407)])
    monkeypatch.setenv("SLOWBOOKS_DESKTOP", "1")
    monkeypatch.setenv("SLOWBOOKS_DATA_DIR", str(tmp_path))
    page = portfolio_page
    page.set_default_timeout(6200)
    page.evaluate(
        "(mode)=>{document.documentElement.setAttribute('data-theme',mode);PortfolioPage.state.start='2026-02-01';PortfolioPage.state.end='2026-02-28'}",
        mode,
    )
    page.locator('#sidebar a[data-page="portfolio-reports"]').click()
    expect(page.locator(".re-workspace")).to_contain_text("$48.57")
    page.get_by_role("button", name="Compare periods", exact=True).click()
    dialog = page.get_by_role("dialog")
    dialog.get_by_label("Comparison from").fill("2026-01-01")
    dialog.get_by_label("Comparison through").fill("2026-01-31")
    dialog.get_by_role("button", name="Compare", exact=True).click()
    compare = page.locator(".re-compare")
    expect(compare).to_contain_text("$17.63")
    expect(compare).to_contain_text("$30.94")
    expect(compare).to_contain_text("$48.57")
    compare.get_by_role("button", name="View accounts").first.click()
    expect(dialog).to_contain_text("rent")
    dialog.get_by_role("button", name=f"$30.94 #{income}").click()
    details = page.locator("dialog").last
    expect(details).to_contain_text("2026-01-01 to 2026-01-31")
    expect(details).to_contain_text("Opening $0.00")
    expect(details).to_contain_text("Closing $30.94")
    details.get_by_role("button", name="Close").click()
    dialog.get_by_role("button", name="Close").click()
    for fmt in ("csv", "pdf"):
        page.get_by_role("button", name=f"Save {fmt.upper()}").click()
        expect(page.locator("#re-notice")).to_contain_text("." + fmt)
        (file,) = (tmp_path / "Exports").glob("*." + fmt)
        assert file.stat().st_size > 700
    page.get_by_role("button", name="Single period").click()
    expect(compare).to_have_count(0)
    page.get_by_role("button", name=f"rent #{income}").click()
    expect(dialog).to_contain_text("Closing $62.64")
    dialog.get_by_role("button", name="Close").click()


def _open(page, tab, button):
    page.evaluate(
        """()=>{PortfolioPage.state.start='2026-02-01';PortfolioPage.state.end='2026-02-28'}"""
    )
    page.locator(f'#sidebar a[data-page="portfolio-{tab}"]').click()
    page.get_by_role("button", name=button, exact=True).click()
    return page.get_by_role("dialog")


def test_property_breakdown_on_current_statement(portfolio_page, portfolio):
    _entries(portfolio)
    dialog = _open(portfolio_page, "reports", "By property")
    expect(dialog).to_contain_text("Site")
    expect(dialog).to_contain_text("Unassigned")
    expect(dialog).to_contain_text("$80.45")
    dialog.get_by_label("Figures").select_option("deposit")
    expect(dialog).to_contain_text("Opening")
    expect(dialog).to_contain_text("$12.34")
    expect(dialog).to_contain_text("-$2.34")
    expect(dialog).to_contain_text("$10.00")
    dialog.get_by_label("Group by").select_option("property_entity")
    expect(dialog).to_contain_text("Showing 1–3 of 3")
    dialog.get_by_label("Figures").select_option("last")
    expect(dialog).to_contain_text("$14.00")
    dialog.get_by_label("Unassigned only").check()
    expect(dialog).to_contain_text("Showing 1–1 of 1")
    expect(dialog.locator("tbody")).not_to_contain_text("Site")
    dialog.get_by_label("Figures").select_option("bank")
    expect(dialog).to_contain_text("Net allocation")
    expect(dialog).to_contain_text("Bank ledger change")
    expect(dialog).to_contain_text("internal property transfers")
    expect(dialog).to_contain_text("-$4.26")


def test_bank_check_register_filters_and_continuation(portfolio_page, portfolio):
    db, _, bank, *_ = portfolio
    bank_rows(
        db,
        bank,
        [
            _check("0007"),
            _check("7"),
            _check(""),
            *[_check(str(i), -700 - i) for i in range(20, 60)],
        ],
    )
    dialog = _open(portfolio_page, "activity", "Check register")
    expect(dialog).to_contain_text("Showing 1–40 of 43")
    dialog.get_by_role("button", name="Next", exact=True).click()
    expect(dialog).to_contain_text("Showing 41–43 of 43")
    dialog.get_by_label("Exact check number").fill("0007")
    dialog.get_by_role("button", name="Search checks").click()
    expect(dialog).to_contain_text("Showing 1–1 of 1")
    expect(dialog.locator("tbody")).to_contain_text("0007")
    expect(dialog).not_to_contain_text("Sensitive memo")
    dialog.get_by_label("Missing number only").check()
    expect(dialog.locator("tbody")).to_contain_text("Missing")
    expect(dialog.locator("tbody")).not_to_contain_text("0007")
    dialog.get_by_role("button", name="Clear", exact=True).click()
    expect(dialog).to_contain_text("Showing 1–40 of 43")


def test_open_review_paging_and_shortage_sources(portfolio_page, portfolio):
    db, owner, bank, expense, _ = portfolio
    journal(
        db, owner, "2026-02-01", [ln(bank, -123456), ln(expense, 123456)], observed=True
    )
    db.add_all(
        [
            m.ReviewItem(
                entity_id=owner, code="evidence_gap", detail=f"Evidence record {i}"
            )
            for i in range(101)
        ]
    )
    db.flush()
    page = portfolio_page
    dialog = _open(page, "review", "Shortages by bank and fund")
    expect(dialog).to_contain_text("unresolved shortfall")
    expect(dialog).to_contain_text("-$234.56")
    dialog.get_by_role("button", name="View 1", exact=True).click()
    expect(dialog).to_contain_text("Original close")
    expect(dialog).to_contain_text("2026-02-01")
    dialog.get_by_role("button", name="All groups").click()
    expect(dialog).to_contain_text("Alert dates")
    dialog.get_by_role("button", name="Close", exact=True).click()
    view = page.locator(".re-workspace")
    expect(view).to_contain_text("Showing 1–50 of 102")
    view.get_by_role("button", name="Next", exact=True).first.click()
    expect(view).to_contain_text("Showing 51–100 of 102")
    view.get_by_role("button", name="Next", exact=True).first.click()
    expect(view).to_contain_text("Evidence record 100")
    expect(view).to_contain_text("Showing 101–102 of 102")


def test_native_finder_uses_local_directory_and_keeps_dialog_focus(
    portfolio_page, portfolio
):
    db, _, bank, *_ = portfolio
    pid = _entries(portfolio)
    page = portfolio_page
    page.evaluate(
        """()=>{PortfolioPage.state.start='2026-02-01';PortfolioPage.state.end='2026-02-28'}"""
    )
    page.locator('#sidebar a[data-page="portfolio-setup"]').click()
    expect(page.locator(".re-workspace")).to_contain_text("Site")
    page.keyboard.press("Meta+k")
    dialog = page.get_by_role("dialog")
    query = dialog.get_by_role("searchbox")
    expect(query).to_be_focused()
    query.fill("site property")
    expect(dialog.locator(".re-hits button")).to_have_count(1)
    page.keyboard.press("ArrowDown")
    expect(dialog.locator(".re-hits button")).to_be_focused()
    page.keyboard.press("Enter")
    expect(dialog).to_have_count(0)
    expect(page.locator(".re-workspace")).to_contain_text("Statement checks")
    expect(page.locator(".re-filters").get_by_label("Property")).to_have_value(str(pid))
    page.keyboard.press("Control+k")
    query.fill("bank #" + str(bank))
    page.keyboard.press("Enter")
    expect(page.locator(".re-workspace")).to_contain_text("Imported bank activity")
    expect(page.locator(".re-filters").get_by_label("Bank account")).to_have_value(
        str(bank)
    )
    expect(page.locator(".re-filters").get_by_label("Property")).to_have_value("")
    page.get_by_role("button", name="Check register").click()
    page.keyboard.press("Meta+k")
    expect(dialog).to_have_count(1)
    expect(dialog).to_contain_text("Exact check number")
    page.keyboard.press("Escape")
    expect(dialog).to_have_count(0)


def test_portfolio_keeps_incomplete_or_inverted_dates_out_of_requests(
    portfolio_page, portfolio
):
    page = portfolio_page
    page.evaluate(
        """()=>{PortfolioPage.state.start='2026-02-01';PortfolioPage.state.end='2026-02-28'}"""
    )
    page.locator('#sidebar a[data-page="portfolio-reports"]').click()
    expect(page.locator(".re-workspace")).to_contain_text("Statement checks")
    seen = []
    page.context.on(
        "request",
        lambda r: (
            seen.append(r.url)
            if any(
                route in r.url
                for route in (
                    "/api/portfolio/statement",
                    "/api/portfolio/property-summary",
                )
            )
            else None
        ),
    )
    inputs = page.locator(".re-filters")
    begin = inputs.get_by_label("From")
    begin.fill("")
    expect(page.locator("#re-notice")).to_contain_text("complete dates")
    for day, action in enumerate(
        ("By property", "Compare periods", "Save PDF", "Export report data"), 1
    ):
        begin.fill(f"2026-03-{day:02d}")
        expect(page.locator("#re-notice")).to_contain_text("previous dates")
        page.get_by_role("button", name=action, exact=True).click()
        expect(page.locator("#re-notice")).to_contain_text("Refresh")
        expect(page.locator("dialog")).to_have_count(0)
    assert seen == []
    begin.fill("2026-03-01")
    with page.expect_response("**/api/portfolio/statements?*") as response:
        inputs.get_by_label("Through").fill("2026-03-31")
    dates = response.value.json()
    assert (dates["start"], dates["end"]) == ("2026-03-01", "2026-03-31")
    expect(page.locator("#re-notice")).to_be_empty()
    assert len(seen) == 1


@pytest.mark.parametrize("filter_name", ["entity", "basis"])
def test_immediate_filter_change_keeps_the_new_reporting_period(
    portfolio_page, portfolio, filter_name
):
    db, holder, bank, _, income = portfolio
    journal(db, holder, "2026-03-15", [ln(bank, 4500), ln(income, -4500)])
    journal(db, holder, "2026-05-15", [ln(bank, 7700), ln(income, -7700)])
    page = portfolio_page
    page.evaluate(
        "()=>{PortfolioPage.state.start='2026-01-01';PortfolioPage.state.end='2026-12-31'}"
    )
    page.locator('#sidebar a[data-page="portfolio-reports"]').click()
    expect(page.locator(".re-workspace")).to_contain_text("$122.00")
    # Fire both real DOM events in the same turn, before the date timer.
    with page.expect_response("**/api/portfolio/statements?*") as response:
        page.evaluate(
            """([filter, holder]) => {
            const end = document.querySelector('[data-period=end]');
            end.value = '2026-03-31';
            end.dispatchEvent(new Event('input'));
            end.dispatchEvent(new Event('change'));
            const select = document.querySelector(filter === 'entity'
                ? '.re-filters select' : '.re-report-tools select');
            select.value = filter === 'entity' ? String(holder) : 'modified_cash_bank_posting';
            select.dispatchEvent(new Event('change'));
        }""",
            [filter_name, holder],
        )
    report = response.value.json()
    assert report["end"] == "2026-03-31"
    assert report["basis"] == (
        "accrual" if filter_name == "entity" else "modified_cash_bank_posting"
    )
    assert report["income_statement"]["net_income_cents"] == 4500
    expect(page.locator(".re-workspace")).to_contain_text("$45.00")
    expect(page.get_by_label("Through")).to_have_value("2026-03-31")
    assert page.evaluate("PortfolioPage.pinnedReport().get('end')") == "2026-03-31"


@pytest.mark.parametrize("reject", [False, True])
def test_late_home_page_keeps_the_new_file_picker(portfolio_page, reject):
    """Finish a slow overview only after the import screen is ready."""
    page = portfolio_page
    result = page.evaluate(
        """async reject => {
            const home = App.routes['/'];
            const render = home.render;
            let release, mounted = false;
            const hold = new Promise(resolve => { release = resolve; });
            home.render = async () => {
                const html = await render();
                await hold;
                if (reject) throw new Error('late overview');
                return html;
            };
            home.mount = () => { mounted = true; };
            const first = App.navigate('#/');
            await App.navigate('#/iif');
            const status = document.querySelector('#status-text').textContent;
            release();
            await first;
            return [location.hash, !!document.querySelector('#qbcsv-file-input'),
                    document.querySelector('#status-text').textContent === status, mounted];
        }""",
        reject,
    )
    assert result == ["#/iif", True, True, False]


def test_abandoned_document_cannot_open_over_another_page(portfolio_page):
    result = portfolio_page.evaluate("""async () => {
        let release, opened = false;
        InvoicesPage.render = () => new Promise(resolve => { release = resolve; });
        InvoicesPage.view = () => { opened = true; };
        const first = App.navigate('#/invoices/1');
        await App.navigate('#/iif');
        release('<p>Old invoice list</p>');
        await first;
        // A document route normally opens its dialog on the next task.
        await new Promise(resolve => setTimeout(resolve, 0));
        return [opened, App._dialogUnder, !!document.querySelector('#qbcsv-file-input')];
    }""")
    assert result == [False, None, True]


def test_refresh_cannot_replace_a_new_portfolio_page(portfolio_page):
    result = portfolio_page.evaluate("""async () => {
        let release;
        const render = PortfolioPage.render;
        PortfolioPage.render = () => new Promise(resolve => { release = resolve; });
        const first = PortfolioPage.refresh();
        PortfolioPage.render = render;
        await App.navigate('#/portfolio/activity');
        const page = document.querySelector('#page-content');
        const activity = page.innerHTML;
        release('<p>Old overview</p>');
        await first;
        return [activity.includes('Imported bank activity'), page.innerHTML === activity];
    }""")
    assert result == [True, True]


@pytest.mark.parametrize("target", ["#/", "#/portfolio/setup", "refresh"])
def test_late_context_cannot_replace_newer_portfolio_data(portfolio_page, target):
    result = portfolio_page.evaluate(
        """async target => {
            const request = PortfolioPage.request;
            let release;
            PortfolioPage.request = function (path) {
                // Hold the first context. Later requests use the real book.
                this.request = request;
                return new Promise(resolve => { release = resolve; });
            };
            const first = App.navigate('#/');
            if (target === 'refresh') await PortfolioPage.refresh();
            else await App.navigate(target);
            const page = document.querySelector('#page-content');
            const root = page.firstElementChild;
            const context = PortfolioPage.context;
            release({...context, open_review_count: 999999});
            await first;
            return [PortfolioPage.context === context, root === page.firstElementChild];
        }""",
        target,
    )
    assert result == [True, True]


def test_late_report_cannot_replace_a_new_date_edit(portfolio_page, portfolio):
    page = portfolio_page
    page.evaluate(
        "()=>{PortfolioPage.state.start='2026-01-01';PortfolioPage.state.end='2026-12-31'}"
    )
    page.locator('#sidebar a[data-page="portfolio-reports"]').click()
    expect(page.locator(".re-workspace")).to_contain_text("Statement checks")
    # Hold a real report response until the user has chosen another cutoff.
    page.evaluate("""() => {
        const fetch = window.fetch;
        window.fetch = async (...args) => {
            const result = await fetch(...args);
            if (!String(args[0]).includes('/portfolio/statements?')) return result;
            window.fetch = fetch;
            await new Promise(resolve => {
                window.releaseStatement = resolve;
                document.documentElement.dataset.delayed = 'yes';
            });
            return result;
        };
        window.previousRefresh = PortfolioPage.refresh();
    }""")
    expect(page.locator("html")).to_have_attribute("data-delayed", "yes")
    with page.expect_response("**/api/portfolio/statements?*") as response:
        page.evaluate("""async () => {
            const end = document.querySelector('[data-period=end]');
            end.value = '2026-03-31';
            end.dispatchEvent(new Event('input'));
            end.dispatchEvent(new Event('change'));
            window.releaseStatement();
            await window.previousRefresh;
        }""")
    assert response.value.json()["end"] == "2026-03-31"
    expect(page.get_by_label("Through")).to_have_value("2026-03-31")
    expect(page.locator("#re-notice")).to_be_empty()
    assert page.evaluate("PortfolioPage.pinnedReport().get('end')") == "2026-03-31"


def test_overview_by_bank_shows_allocations_before_and_after_filter(
    portfolio_page, portfolio
):
    db, owner, bank, _, income = portfolio
    journal(
        db,
        owner,
        "2026-02-02",
        [ln(bank, 5700), ln(income, -5700)],
        management=[
            dict(
                entity_id=owner, account_id=income, date="2026-02-02", amount_cents=5700
            )
        ],
    )
    page = portfolio_page
    page.evaluate(
        """()=>{PortfolioPage.state.start='2026-02-01';PortfolioPage.state.end='2026-02-28'}"""
    )
    page.locator('#sidebar a[data-page="portfolio-setup"]').click()
    page.locator(".re-tabs").get_by_role("button", name="Overview").click()
    expect(page.locator(".re-cards")).to_contain_text("$57.00")
    expect(page.locator(".re-cards")).to_contain_text("cards and unlinked entries")
    page.locator(".re-filters").get_by_label("Bank account").select_option(str(bank))
    summary = page.locator("details").filter(
        has_text="Reconcile management allocations"
    )
    summary.locator("summary").click()
    expect(summary).to_contain_text("Single bank")
    expect(summary).to_contain_text("Credit card")
    expect(summary).to_contain_text("No supported link")
    expect(summary).to_contain_text("$57.00 net")


def test_property_views_use_company_terminology(portfolio_page, portfolio):
    _entries(portfolio)
    page = portfolio_page
    page.evaluate("() => Terms.init({company_type:'nonprofit'})")
    dialog = _open(page, "reports", "By property")
    expect(dialog).to_contain_text("Revenue & Support and expenses")
    expect(dialog.locator("thead")).to_contain_text("Change in Net Assets")
    expect(dialog).to_contain_text("$80.45")
    dialog.get_by_label("Figures").select_option("bank")
    expect(dialog.locator("thead")).to_contain_text("Revenue & Support")
    expect(dialog.locator("thead")).to_contain_text("Bank ledger change")
