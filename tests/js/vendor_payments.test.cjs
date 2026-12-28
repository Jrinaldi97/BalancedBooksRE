const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { test } = require('node:test');
const vm = require('node:vm');

async function render(currency, threshold) {
    const vendor = {
        vendor_id: 7, name: '<Contractor>', total_paid: 1200,
        reportable: threshold ? true : null, combined_paid: 2100,
        threshold_records: 2, vendor_1099_type: 'NEC',
    };
    const content = { getAttribute: () => null };
    const context = vm.createContext({
        $: selector => selector === '#report-1099-year' ? { value: '2027' } : content,
        escapeHtml: value => String(value ?? '').replace(/</g, '&lt;').replace(/>/g, '&gt;'),
        formatCurrency: value => '$' + Number(value).toFixed(2),
        API: { get: async url => {
            const common = { threshold, currency };
            if (url === '/tax-forms/1099?year=2027') return { ...common, vendors: [vendor] };
            assert.equal(url, '/reports/1099-summary?year=2027');
            return {
                ...common, total: 2100, vendors_above_threshold: 2, scope: 'Review <only>',
                items: [{ ...vendor, vendor_name: vendor.name, above_threshold: vendor.reportable }],
            };
        }},
    });
    for (const file of ['reports.js', 'tax_forms.js']) {
        vm.runInContext(fs.readFileSync(path.join(__dirname, '../../app/static/js', file), 'utf8'), context);
    }
    vm.runInContext('ReportsPage.setAddress = ReportsPage._refocusRow = ReportsPage._spotlight = () => {};', context);
    await vm.runInContext('ReportsPage.load1099()', context);
    const options = await vm.runInContext('TaxFormsPage._vendorOptions(2027)', context);
    return [content.innerHTML, options];
}

test('report and vendor picker distinguish record amount from combined NEC screen', async () => {
    const [summary, picker] = await render('USD', 2100);
    for (const html of [summary, picker]) {
        assert.match(html, /&lt;Contractor&gt;/);
        assert.match(html, /\$1200\.00/);
        assert.match(html, /\$2100\.00/);
        assert.doesNotMatch(html, /<Contractor>|\$600\.00/);
    }
    assert.match(summary, /Review &lt;only&gt;/);
    assert.match(summary, /2 records total/);
    assert.match(picker, /meets \$2100\.00, combined \$2100\.00/);
});

test('foreign books show home currency without a USD threshold or automatic result', async () => {
    for (const html of await render('CAD', null)) {
        assert.match(html, /CAD 1200\.00/);
        assert.match(html, /verify threshold/i);
        assert.doesNotMatch(html, /\$|below|meets|NaN/i);
    }
});
