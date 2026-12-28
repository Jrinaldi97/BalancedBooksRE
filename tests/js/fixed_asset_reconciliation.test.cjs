const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { test } = require('node:test');
const vm = require('node:vm');

async function render(issues) {
    let dialog;
    const summary = {
        types: [], total_cost: 800, total_accumulated: 50, total_book_value: 750,
        gl_reconciliation: {
            accounts: [{ kind: 'Cost', account_label: '1500 <Equipment>', register_amount: 800,
                gl_balance: 775, variance: -25 }],
            mapping_issues: issues,
            gl_total_book_value: issues.length ? null : 725,
            nbv_variance: issues.length ? null : -25,
            register_last_depreciation_date: '2026-02-01',
        },
    };
    const context = vm.createContext({
        API: { get: async url => {
            assert.equal(url, '/fixed-assets/reports/reconciliation');
            return summary;
        }},
        formatCurrency: value => { assert.equal(typeof value, 'number'); return value.toFixed(2); },
        escapeHtml: value => String(value).replace(/</g, '&lt;').replace(/>/g, '&gt;'),
        openModal: (title, html) => { dialog = html; },
    });
    const source = fs.readFileSync(path.join(__dirname, '../../app/static/js/reports.js'), 'utf8');
    vm.runInContext(source + '\nReportsPage.setAddress = () => {};', context);
    await vm.runInContext('ReportsPage.fixedAssetReconciliation()', context);
    return dialog;
}

test('asset report shows signed variances and the through date', async () => {
    const html = await render([]);
    assert.match(html, /1500 &lt;Equipment&gt;/);
    assert.match(html, /-25\.00/);
    assert.match(html, /Net book value/);
    assert.match(html, /2026-02-01/);
});

test('an incomplete asset mapping names the issue and withholds the total', async () => {
    const html = await render(['Missing <account>']);
    assert.match(html, /Missing &lt;account&gt;/);
    assert.doesNotMatch(html, /Net book value/);
});
