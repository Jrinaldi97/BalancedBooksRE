/* BalancedBooksRE: review screens over the same authenticated accounting API. */
const PortfolioPage = {
    state: {tab:'overview',entity_id:'',property_id:'',bank_id:'',start:`${new Date().getFullYear()}-01-01`,end:new Date().toLocaleDateString('en-CA')},
    context:null,
    money(n) { return new Intl.NumberFormat('en-US',{style:'currency',currency:'USD'}).format((n||0)/100); },
    esc(v) { return escapeHtml(String(v ?? '')); },
    async request(path,options={}) {
        const body=options.body instanceof FormData?options.body:options.body?JSON.parse(options.body):null;
        return API.request(options.method||'GET',path,body);
    },
    command(operation,data,key=crypto.randomUUID()) { return this.request('/portfolio/commands',{method:'POST',body:JSON.stringify({operation,data,key})}); },
    params() {return new URLSearchParams(Object.entries(this.state).filter(([k,v])=>k!=='tab'&&v)).toString();},
    options(rows,value='id',label='name',selected='') {return rows.map(r=>`<option value="${this.esc(r[value])}" ${String(r[value])===String(selected)?'selected':''}>${this.esc(r[label])}</option>`).join('');},
    table(headers,rows,empty='No records in this view.') {
        return `<div class="re-table-wrap"><table class="re-table"><thead><tr>${headers.map(h=>`<th scope="col">${this.esc(h)}</th>`).join('')}</tr></thead><tbody>${rows.length?rows.map(r=>`<tr>${r.map(c=>`<td>${c}</td>`).join('')}</tr>`).join(''):`<tr><td colspan="${headers.length}" class="re-empty">${this.esc(empty)}</td></tr>`}</tbody></table></div>`;
    },
    renderGuard() {
        // Both the sidebar and the filters can replace a pending page.
        const navigation = App._navigationId, epoch = this.refreshEpoch;
        return () => navigation === App._navigationId && epoch === this.refreshEpoch;
    },
    async render(current = this.renderGuard()) {
        // A filter or sidebar navigation already requests the selected dates.
        clearTimeout(this.dateTimer);
        const s = this.state;
        let c, body = '';
        try {
            c = await this.request('/portfolio/context');
            if (!current()) return App._stalePage;
            this.context = c;
            if (s.tab === 'overview') body = await this.overview();
            else if (s.tab === 'activity') body = await this.activity();
            else if (s.tab === 'review') body = await this.reviews(current);
            else if (s.tab === 'reports') body = await this.reports(current);
            else if (s.tab === 'setup') body = this.setup();
        } catch (error) {
            if (current()) throw error;
            return App._stalePage;
        }
        if (!current()) return App._stalePage;
        return `<section class="re-workspace"><div class="re-heading"><div><p class="re-eyebrow">BALANCEDBOOKSRE · YOUR PORTFOLIO</p><h2>All your books. One clear view.</h2><p>Bank-based accounting, with every entity kept distinct.</p></div>
            <div class="re-report-tools"><button class="btn" type="button" onclick="PortfolioRegisters.find()" aria-keyshortcuts="Meta+K Control+K">Find <span aria-hidden="true">${App.isMac()?'⌘K':'Ctrl+K'}</span></button>
            <button class="btn btn-primary" onclick="PortfolioPage.importForm()">Import bank data</button></div></div>
        <div class="re-filters"><label>Entity<select onchange="PortfolioPage.change('entity_id',this.value)"><option value="">All entities</option>${this.options(c.entities,'id','name',s.entity_id)}</select></label><label>Property<select ${s.tab==='review'?'disabled':''} onchange="PortfolioPage.change('property_id',this.value)"><option value="">All properties</option>${this.options(c.properties,'id','name',s.property_id)}</select></label><label>Bank account<select ${['reports','review'].includes(s.tab)?'disabled':''} onchange="PortfolioPage.change('bank_id',this.value)"><option value="">All bank accounts</option>${this.options(c.banks.filter(b=>!s.entity_id||String(b.entity_id)===s.entity_id),'account_id','name',s.bank_id)}</select></label><label>From<input type="date" ${s.tab==='review'?'disabled':''} value="${s.start}" data-period="start" oninput="PortfolioPage.editDates(this)" onchange="PortfolioPage.editDates(this)"></label><label>Through<input type="date" value="${s.tab==='review' ? this.reviewThrough||s.end : s.end}" data-period="end" oninput="PortfolioPage.editDates(this)" onchange="PortfolioPage.editDates(this)"></label></div>
        <nav class="re-tabs" aria-label="Portfolio views">${[['overview','Overview'],['activity','Bank activity'],['review',`Review (${c.open_review_count})`],['reports','Financial statements'],['setup','Entities & properties']].map(([id,label])=>`<button class="${s.tab===id?'active':''}" onclick="PortfolioPage.change('tab','${id}')">${this.esc(label)}</button>`).join('')}</nav><div id="re-notice" role="status"></div>${body}<footer class="re-attribution">SlowBooks Pro 2026 — originally created by Trent Von Holten. BalancedBooksRE is an independently modified fork.</footer></section>`;
    },
    editDates(field) {
        // Native date inputs announce intermediate years while typing.
        // Preserve both fields until a complete, ordered pair is available.
        const panel = field.closest('.re-filters');
        const start = panel.querySelector('[data-period=start]').value;
        const end = panel.querySelector('[data-period=end]').value;
        const complete = day=>/^[1-9]\d{3}-\d{2}-\d{2}$/.test(day);
        if (this.state.tab==='review') {
            this.reviewThrough=complete(end) ? end : null;
            panel.querySelector('[data-period=end]').setCustomValidity(this.reviewThrough ? '' : 'Enter a complete cutoff date.');
            return;
        }
        const valid = complete(start) && complete(end) && start<=end;
        const same = start===this.state.start && end===this.state.end;
        const node = document.querySelector('#re-notice');
        // A date picker may emit input and change for the same selection.
        // Keep the first timer and its warning until the new figures arrive.
        if (same && node?.dataset.dateNotice !== 'invalid') return;
        clearTimeout(this.dateTimer);
        this.refreshEpoch = (this.refreshEpoch||0)+1;
        if (node) node.dataset.dateNotice = valid ? 'pending' : 'invalid';
        this.notice(!valid ? 'Enter complete dates in order. The figures below still use the previous dates.' :
            'Updating dates. Wait for the new figures before using the report.');
        if (!valid) return;
        // Publish the complete pair together. Only the request is delayed.
        // Otherwise an immediate change of entity, basis or tab would render
        // the old dates and disconnect the field before its timer fires.
        Object.assign(this.state, {start,end});
        this.offset = this.reviewOffset = 0;
        this.reviewThrough = null;
        this.dateTimer=setTimeout(()=>{
            if (field.isConnected) this.refresh();
        },400);
    },
    async change(key,value) {this.offset=0;this.reviewOffset=0;if(key==='entity_id')this.state.bank_id='';this.state[key]=value;await this.refresh();},
    async refresh() {
        this.refreshEpoch = (this.refreshEpoch||0)+1;
        const current = this.renderGuard();
        const page = document.querySelector('#page-content');
        try {
            const html=await this.render(current);
            if (current() && page.querySelector('.re-workspace')) page.innerHTML=html;
        } catch(e) { if (current()) this.notice(e.message); }
    },
    notice(message) {const node=document.querySelector('#re-notice');if(node){node.textContent=message;node.className='re-notice';}},
    async overview() {
        const d=await this.request('/portfolio/overview?'+this.params());
        const breakdown = d.bank_scope?.before_bank_filter;
        const sources = breakdown ? `<details class="re-note"><summary>Reconcile management allocations by source</summary>
            <p>${this.esc(breakdown.scope)}</p>
            ${this.table(['Source','Allocations','Net amount'],[
                ...Object.entries(breakdown.by_source).map(([key,v])=>[
                    this.esc(({bank:'Single bank',credit_card:'Credit card',cash_equivalent:'Cash equivalent',ambiguous:'Multiple accounts',unlinked:'No supported link'})[key]||key),
                    v.allocation_count,this.money(v.net_cents)]),
                ['Total before bank filter',breakdown.allocation_count,this.money(breakdown.net_cents)],
            ])}
            <p>Selected bank · ${d.bank_scope.selected_allocation_count} allocations · ${this.money(d.bank_scope.selected_net_cents)} net</p>
            </details>` : '';
        const unassigned = d.bank_scope?.before_bank_filter?.by_source?.unlinked?.allocation_count || 0;
        const ambiguous = d.bank_scope?.ambiguous_allocation_count || 0;
        const caution = unassigned || ambiguous ? `<div class="re-notice">${this.esc(d.note)}</div>` : '';
        const scope = d.bank_scope ? 'Allocations unique to the selected bank' : 'Recorded allocations across all sources, including cards and unlinked entries';
        const metrics = [
            ['Bank cash',d.bank_cash_cents,'Bank ledger balances, counted once'],
            [Terms.text('Management income'),d.income_cents,scope],
            ['Management expenses',d.expense_cents,'Includes cost of sales. Excludes principal and asset transfers.'],
            ['Net management result',d.income_cents-d.expense_cents,'For the selected reporting period'],
        ];
        return `${caution}<div class="re-cards">${metrics.map(([label,amount,note])=>`<article><p>${this.esc(label)}</p><strong>${this.money(amount)}</strong><small>${this.esc(note)}</small></article>`).join('')}</div>
        ${!this.context.entities.length?'<div class="re-welcome"><h3>Start with your entities and bank accounts</h3><p>Your books are empty. Add an entity, then its bank accounts and supported opening balances. Import bank exports when you are ready.</p><button class="btn btn-primary" onclick="PortfolioPage.change(\'tab\',\'setup\')">Set up your portfolio</button></div>':''}
        ${sources}<h3>Bank accounts</h3>${this.table(['Account','Entity','Book balance'],d.banks.map(b=>[this.esc(b.name),this.esc(this.context.entities.find(e=>e.id===b.entity_id)?.name||b.entity_id),this.money(b.balance_cents)]))}
        <div class="re-columns"><section><h3>Funds held</h3>${this.table(['Fund','Restriction','Held'],d.funds.map(f=>[this.esc(f.code),this.esc(f.restriction),this.money(f.held_cents)]))}</section><section><h3>Amounts between entities</h3>${this.table(['Entity / counterparty','Item','Balance'],d.intercompany.map(r=>[`${r.entity_id} / ${r.counterparty_id}`,this.esc(r.item),`${r.role==='due_from'?'Due from':'Due to'} ${this.money(r.balance_cents)}`]))}</section></div>${caution ? '' : '<p class="re-note">'+this.esc(d.note)+'</p>'}`;
    },
    async activity() {
        const p=new URLSearchParams({limit:'100',offset:String(this.offset||0),start:this.state.start,end:this.state.end});if(this.state.property_id)p.set('property_id',this.state.property_id);if(this.state.bank_id)p.set('account_id',this.state.bank_id);if(this.state.entity_id)p.set('entity_id',this.state.entity_id);
        const d=await this.request('/portfolio/records/observations?'+p);
        return `<div class="re-section-head"><h3>Imported bank activity</h3><button class="btn" onclick="PortfolioRegisters.checks()">Check register</button></div><p>Showing ${d.rows.length?d.offset+1:0}–${d.offset+d.rows.length} of ${d.total} records. Overlapping exports remain flagged until their identity is resolved.</p><button class="btn" ${!d.offset?'disabled':''} onclick="PortfolioPage.offset=Math.max(0,PortfolioPage.offset-100);PortfolioPage.refresh()">Previous</button> <button class="btn" ${d.offset+d.rows.length>=d.total?'disabled':''} onclick="PortfolioPage.offset=(PortfolioPage.offset||0)+100;PortfolioPage.refresh()">Next</button>${this.table(['Date','Description','Amount','Payment Rail','Status','Details'],d.rows.map(r=>[this.esc(r.date),this.esc(r.description),this.money(r.amount_cents),this.context.banks.some(b=>b.account_id===r.account_id)?`<button class="btn btn-sm" onclick="PortfolioPage.paymentRail(${r.id})">${this.esc(r.payment_rail)}</button>`:'',this.esc(r.status.replaceAll('_',' ')),r.event_id?`<button class="btn btn-sm" onclick="PortfolioPage.event(${r.event_id})">View entry</button>`:`<button class="btn btn-sm" onclick="PortfolioPage.classify(${r.id},${r.account_id})">Classify</button>`]))}`;
    },
    reviewPage(offset) {
        this.reviewOffset=offset;
        this.refresh();
    },
    async reviews(current = this.renderGuard()) {
        const limit=50;
        const p=new URLSearchParams({limit,status:'open',offset:this.reviewOffset||0});
        if (this.state.entity_id) p.set('entity_id',this.state.entity_id);
        let d=await this.request('/portfolio/records/reviews?'+p);
        if (!current()) return '';
        // Resolving the last item on a page may leave that page empty.
        if (d.offset && !d.rows.length) {
            this.reviewOffset=0;
            p.set('offset',0);
            d=await this.request('/portfolio/records/reviews?'+p);
        }
        const next=d.offset+limit<d.total ? d.offset+limit : null;
        const actions=r=>r.code==='suspense' && r.status==='open'
            ? `<button class="btn btn-sm" onclick="PortfolioPage.resolve(${r.id},${r.entity_id})">Resolve</button>`
            : r.event_id ? `<button class="btn btn-sm" onclick="PortfolioPage.event(${r.event_id})">View entry</button>` : '';
        return `<div class="re-section-head"><h3>Items needing clarification</h3>
            <button class="btn" onclick="PortfolioRegisters.shortages()">Shortages by bank and fund</button></div>
            <p>Showing ${d.rows.length ? d.offset+1 : 0}–${d.offset+d.rows.length} of ${d.total} open reviews in the selected entities.</p>
            <p class="re-note">Includes every date, bank and property, including items without a linked bank movement. The shortage report uses the Through date.</p>
            ${this.pager(d.offset,next,'reviewPage',limit)}
            ${this.table(['Review','Entity','Item','Reason','Action'],d.rows.map(r=>[
                '#'+r.id, this.esc(this.context.entities.find(e=>e.id===r.entity_id)?.name || r.entity_id || 'Unassigned'),
                this.esc(r.code.replaceAll('_',' ')),this.esc(r.detail),actions(r)]))}
            ${this.pager(d.offset,next,'reviewPage',limit)}`;
    },
    reportParams() {
        const {start, end, entity_id, property_id} = this.state;
        const p = new URLSearchParams({start, end, basis:this.basis || 'accrual'});
        if (entity_id) p.set('entity_id', entity_id);
        if (property_id) p.set('property_id', property_id);
        if (this.comparison) {
            p.set('compare_start', this.comparison.start);
            p.set('compare_end', this.comparison.end);
        }
        return p;
    },
    comparePeriods() {
        try { this.pinnedReport(); } catch(e) { this.notice(e.message); return; }
        const lastYear = date => {
            const [year,month,day] = date.split('-').map(Number);
            const capped = Math.min(day, new Date(year - 1, month, 0).getDate());
            return [year - 1, String(month).padStart(2,'0'), String(capped).padStart(2,'0')].join('-');
        };
        const {start,end} = this.state;
        this.modal('Compare periods',
            `<p>Current period · ${this.esc(start)} to ${this.esc(end)}</p>` +
            this.field('compare_start','Comparison from','date',this.comparison?.start || lastYear(start)) +
            this.field('compare_end','Comparison through','date',this.comparison?.end || lastYear(end)) +
            '<p>Both periods use the selected entities, property and statement basis.</p>',
            async form => {
                const start = form.get('compare_start'), end = form.get('compare_end');
                if (start > end) throw new Error('Comparison end precedes start.');
                this.comparison = {start, end};
            }, 'Compare');
    },
    reportTools(report, compare) {
        const native = this.context.connection.local_statement_files;
        const old = compare ? `<button class="btn" onclick="PortfolioPage.comparison=null;PortfolioPage.refresh()">Single period</button>` : '';
        const save = native ? `<button class="btn" onclick="PortfolioPage.savePack('pdf',this)">Save PDF</button>
            <button class="btn" onclick="PortfolioPage.savePack('csv',this)">Save CSV</button>`
            : (!compare ? '<button class="btn" onclick="PortfolioPage.exportPdf()">Save PDF</button>' : '');
        return `<div class="re-report-tools"><label>Statement basis<select onchange="PortfolioPage.basis=this.value;PortfolioPage.refresh()">
              <option value="accrual" ${report.basis==='accrual'?'selected':''}>Accrual</option>
              <option value="modified_cash_bank_posting" ${report.basis!=='accrual'?'selected':''}>Modified cash — bank posting</option>
            </select></label>
            <button class="btn btn-primary" onclick="PortfolioPage.comparePeriods()">${compare ? 'Change comparison' : 'Compare periods'}</button>
            <button class="btn" onclick="PortfolioRegisters.properties()">By property</button>
            ${old}${save}<button class="btn" onclick="PortfolioPage.exportReport()">${compare ? 'Export summary data' : 'Export report data'}</button>
            </div><p>${this.esc(report.scope_label)} · ${this.esc(report.basis_label)}</p>
            <p class="re-note">Financial statements use all accounts in scope. The bank account filter applies to Overview and Bank activity.</p>`;
    },
    async reports(current = this.renderGuard()) {
        const params = this.reportParams(), compare = Boolean(this.comparison);
        const report = await this.request((compare ? '/portfolio/statement-pack?' : '/portfolio/statements?') + params);
        if (!current() || this.state.tab !== 'reports' || String(params) !== String(this.reportParams())) return '';
        this.lastReport = report;
        this.reportQuery = params;
        const tools = this.reportTools(report,compare);
        if (compare) return tools + this.compareTables(report);
        const d = report;
        const show = (name,entries) => `<section><h3>${name}</h3>${this.table(['Description','Amount'],
              entries.map(([label,amount,id])=>[id ? this.accountButton(id,label) : this.esc(label),this.money(amount)]))}</section>`;
        const account = line => [line.name,line.amount_cents,line.account_id];
        const label = key => Terms.text(key.replaceAll('_cents','').replaceAll('_',' '));
        const warnings = d.limitations.map(x => `<li>${this.esc(x)}</li>`).join('');
        return tools + `<details class="re-notice"><summary>Provisional report · ${d.limitations.length} review notes</summary><ul>${warnings}</ul></details>
        <div class="re-columns">
          ${show(Terms.text('Income statement'),[...d.income_statement.lines.map(account),[Terms.text('Net income'),d.income_statement.net_income_cents]])}
          ${show(Terms.text('Balance sheet'),[...d.balance_sheet.lines.map(account),[Terms.text('Accumulated income'),d.balance_sheet.accumulated_income_cents],['Total assets',d.balance_sheet.assets_cents],['Total liabilities',d.balance_sheet.liabilities_cents],[Terms.text('Total equity'),d.balance_sheet.equity_cents]])}
          ${show(Terms.text('Changes in equity'),Object.entries(d.changes_in_equity).map(([k,v])=>[label(k),v]))}
          ${show('Cash flows',[['Beginning cash',d.cash_flows.beginning_cents],...Object.entries(d.cash_flows.sections_cents).map(([k,v])=>[label(k),v]),['Ending cash',d.cash_flows.ending_cents]])}
        </div>
        <h3>Statement checks</h3>${this.table(['Check','Difference'],Object.entries(d.checks).map(([k,v])=>[this.esc(label(k)),this.money(v)]))}
        <p>${d.cash_flows.noncash_events.length} noncash asset or debt events · ${d.cash_flows.mixed_financing_events.length} mixed financing candidates</p>
        <details ontoggle="if(this.open) PortfolioPage.sources(0)"><summary>Source entries (${d.source_event_ids.length})</summary><div id="re-sources"></div></details>`;
    },
    sources(offset) {
        const ids = this.lastReport.source_event_ids;
        const box = document.getElementById('re-sources');
        if (!box || !ids) return;
        const page = ids.slice(offset,offset + 60);
        const more = offset + 60 < ids.length ? offset + 60 : null;
        box.innerHTML = this.pager(offset,more,'sources',60) +
            (page.map(id => `<button class="btn btn-sm" onclick="PortfolioPage.event(${Number(id)})">Entry ${Number(id)}</button>`).join(' ') || 'No entries in scope.');
    },
    compareTables(d) {
        const titles = {income_statement:Terms.text('Income statement'), balance_sheet:Terms.text('Balance sheet'), changes_in_equity:Terms.text('Changes in equity'),
                        cash_flows:'Cash flows',basis_reconciliation:'Reporting bases',checks:'Statement checks'};
        const dates = part => `${this.esc(part.start)} to ${this.esc(part.end)}`;
        const current = d.current, prior = d.comparison;
        const notes = (label,part) => `<h4>${label}</h4><ul>${part.limitations.map(t=>`<li>${this.esc(t)}</li>`).join('')}</ul>`;
        const detail = (section, label) => `<button class="btn btn-sm" onclick="PortfolioPage.reportSection('${section}')">${label}</button>`;
        return `<div class="re-compare">
            <div class="re-periods"><span>Current <strong>${dates(current)}</strong></span><span>Comparison <strong>${dates(prior)}</strong></span></div>
            <p>Change equals current less comparison. Balance sheets use the closing dates.</p>
            <details class="re-notice"><summary>Provisional report · ${current.limitation_count} current and ${prior.limitation_count} comparison notes</summary>
                ${notes('Current',current)}${notes('Comparison',prior)}${detail('limitations','View all notes')}</details>
            ${Object.entries(titles).map(([key,title])=>{
                const rows = Object.entries(current.totals[key]).map(([field,amount])=>{
                    const text = field.replace(/_cents$/,'').replaceAll('_',' ');
                    return [this.esc(Terms.text(text[0].toUpperCase()+text.slice(1))), this.money(amount), this.money(prior.totals[key][field]),this.money(d.changes[key][field])];
                });
                const inspect = ['balance_sheet','income_statement'].includes(key) ? detail(key,'View accounts') : '';
                return `<section><div class="re-section-head"><h3>${title}</h3>${inspect}</div>
                    ${this.table(['USD','Current','Comparison','Change'],rows)}</section>`;
            }).join('')}
            <h3>Supporting detail</h3><div class="re-report-tools">
            ${detail('noncash','Noncash events')}${detail('mixed_financing','Mixed financing candidates')}${detail('basis_adjustments','Basis adjustments')}</div>
            <p class="re-note">These screens show linked entries. Review financing terms and evidence before allocating noncash amounts.</p></div>`;
    },
    accountButton(id,name,prior=false) {
        return `<button class="re-account-link" type="button" onclick="PortfolioPage.statementActivity(${Number(id)},${prior})">${this.esc(name)} <small>#${Number(id)}</small></button>`;
    },
    pinnedReport() {
        if (document.querySelector('#re-notice[data-date-notice]') ||
            !this.lastReport?.book_digest || String(this.reportQuery)!==String(this.reportParams())) {
            throw new Error('The period or scope changed. Refresh the statements before continuing.');
        }
        const p = new URLSearchParams(this.reportQuery);
        p.set('expected_book_digest',this.lastReport.book_digest);
        return p;
    },
    pager(offset,next,method,limit=40) {
        const button = (page,name)=>`<button class="btn btn-sm" type="button" onclick="PortfolioPage.${method}(${page})">${name}</button>`;
        return `<div class="re-report-tools">${offset ? button(Math.max(0,offset-limit),'Previous') : ''}${next!==null ? button(next,'Next') : ''}</div>`;
    },
    reportSection(section) {
        const title = section.replaceAll('_',' ');
        this.viewSection = section;
        this.sectionDialog = this.modal(title[0].toUpperCase()+title.slice(1),'<div class="re-detail" aria-live="polite"></div>');
        this.sectionDialog.classList.add('re-wide');
        return this.sectionPage(0);
    },
    async sectionPage(offset) {
        const dialog=this.sectionDialog, box=dialog.querySelector('.re-detail');
        box.textContent='Reading statement detail…';
        try {
            const p=this.pinnedReport();
            p.set('section',this.viewSection);
            p.set('offset',offset);
            p.set('limit',40);
            const d = await this.request('/portfolio/statement-pack?'+p);
            let headers, rows;
            if (['income_statement','balance_sheet'].includes(d.section)) {
                headers=['Account','Entity','Current','Comparison','Change'];
                rows=d.rows.map(r=>[this.esc(r.name),this.esc(r.entity_id),this.accountButton(r.account_id,this.money(r.current_cents)),
                    this.accountButton(r.account_id,this.money(r.comparison_cents),true),this.money(r.change_cents)]);
            } else if (d.section==='limitations') {
                headers=['Period','Review note'];
                rows=d.rows.map(r=>[this.esc(r.period),this.esc(r.text)]);
            } else {
                const event=r=>r.event_id ? `<button type="button" class="btn btn-sm" onclick="PortfolioPage.event(${Number(r.event_id)})">Entry ${Number(r.event_id)}</button>` : 'Group adjustment';
                if (d.section==='basis_adjustments') {
                    headers=['Period','Source','Reason',Terms.text('Net income change')];
                    rows=d.rows.map(r=>[this.esc(r.period),event(r),this.esc(r.reason)+(r.reason_truncated?'…':''),this.money(r.net_income_difference_cents)]);
                } else {
                    headers=['Period','Date','Source','Account','Debit','Credit'];
                    rows=d.rows.map(r=>[this.esc(r.period),this.esc(r.date),event(r),this.esc(r.name),this.money(r.debit_cents),this.money(r.credit_cents)]);
                }
            }
            box.innerHTML=`<p>${d.row_count} lines · ${this.esc(d.basis_label)}</p>`+this.table(headers,rows)+this.pager(offset,d.next_offset,'sectionPage');
            dialog.scrollTop=0;
        } catch(e) { box.textContent=e.message; }
    },
    statementActivity(account,prior) {
        this.lineSelection = {account,prior};
        this.lineDialog = this.modal('Account activity','<div class="re-detail" aria-live="polite"></div>');
        this.lineDialog.classList.add('re-wide');
        return this.linePage(0);
    },
    async linePage(offset) {
        const {account,prior}=this.lineSelection;
        const dialog=this.lineDialog, box=dialog.querySelector('.re-detail');
        box.textContent='Reading account activity…';
        try {
            const p=this.pinnedReport();
            if (prior) {
                p.set('start',p.get('compare_start'));
                p.set('end',p.get('compare_end'));
            }
            p.delete('compare_start');
            p.delete('compare_end');
            p.set('account_id',account);
            p.set('offset',offset);
            p.set('limit',40);
            const d = await this.request('/portfolio/statement-activity?'+p);
            const rows = d.rows.map(r=>[this.esc(r.date),r.event_id ?
                `<button type="button" class="btn btn-sm" onclick="PortfolioPage.event(${Number(r.event_id)})">Entry ${Number(r.event_id)}</button>` :
                'Group adjustment', this.esc(r.origin.replaceAll('_',' ')), this.money(r.debit_cents), this.money(r.credit_cents),this.money(r.running_balance_cents)]);
            box.innerHTML=`<h3>${this.esc(d.name)} · #${d.account_id}</h3><p>${this.esc(d.start)} to ${this.esc(d.end)} · ${d.row_count} lines</p>
                <p>Opening ${this.money(d.opening_cents)} · Change ${this.money(d.period_change_cents)} · Closing ${this.money(d.ending_cents)}</p>
                ${this.table(['Date','Source','Type','Debit','Credit','Balance'],rows)}${this.pager(offset,d.next_offset,'linePage')}`;
            dialog.scrollTop=0;
        } catch(e) { box.textContent=e.message; }
    },
    async savePack(format,button) {
        button.disabled=true;
        try {
            const p = this.pinnedReport();
            p.set('file_format',format);
            const result=await this.request('/portfolio/statement-pack/export?'+p,{method:'POST'});
            this.notice('Saved '+result.path);
        } catch (e) { this.notice(e.message); }
        finally { button.disabled=false; }
    },
    exportPdf() {
        try { this.pinnedReport(); } catch(e) { this.notice(e.message); return; }
        window.open('/api/portfolio/statements.pdf?'+this.reportParams(),'_blank');
    },
    exportReport() {
        try { this.pinnedReport(); } catch(e) { this.notice(e.message); return; }
        const blob=new Blob([JSON.stringify(this.lastReport,null,2)],{type:'application/json'});const a=document.createElement('a');a.href=URL.createObjectURL(blob);a.download='BalancedBooksRE-statements.json';a.click();setTimeout(()=>URL.revokeObjectURL(a.href),1000);},
    setup() {return `<div class="re-report-tools"><button class="btn btn-primary" onclick="PortfolioPage.newEntity()">Add entity</button><button class="btn" onclick="PortfolioPage.newProperty()">Add property</button><button class="btn" onclick="PortfolioPage.newBank()">Add bank account</button></div><h3>Entities</h3>${this.table(['Code','Name','Closed through'],this.context.entities.map(e=>[this.esc(e.code),this.esc(e.name),this.esc(e.closed_through||'Open')]))}<h3>Properties</h3>${this.table(['Code','Name','Address'],this.context.properties.map(p=>[this.esc(p.code),this.esc(p.name),this.esc(p.address)]))}<p class="re-note">AI can set up ownership, funds, opening entries and supported accounting schedules through the same validated interface used by these screens.</p>`;},
    modal(title,body,onSubmit,button='Save') {
        const dialog=document.createElement('dialog');dialog.className='re-dialog';dialog.innerHTML=`<form><h2>${this.esc(title)}</h2>${body}<p role="alert" class="re-error"></p><div class="re-dialog-actions"><button type="button" class="btn" data-cancel>Close</button>${onSubmit?`<button type="submit" class="btn btn-primary">${this.esc(button)}</button>`:''}</div></form>`;
        dialog.querySelectorAll("select").forEach(select=>select.setAttribute("data-no-search",""));
        document.body.append(dialog);dialog.querySelector('[data-cancel]').onclick=()=>dialog.close();dialog.addEventListener('close',()=>dialog.remove());
        dialog.querySelector('form').onsubmit=async e=>{e.preventDefault();if(!onSubmit)return;const submit=dialog.querySelector('[type=submit]');if(submit)submit.disabled=true;try{await onSubmit(new FormData(e.target),dialog);dialog.close();await this.refresh();}catch(err){dialog.querySelector('.re-error').textContent=err.message;if(submit)submit.disabled=false;}};dialog.showModal();return dialog;
    },
    field(name,label,type='text',value='') {return `<label>${label}<input name="${name}" type="${type}" value="${this.esc(value)}" required></label>`;},
    newEntity() {this.modal('Add an entity',this.field('name','Entity name')+this.field('code','Short code'),async f=>this.command('create_entity',{name:f.get('name'),code:f.get('code')}));},
    newProperty() {this.modal('Add a property',this.field('name','Property name')+this.field('code','Short code')+this.field('address','Address'),async f=>this.command('create_property',Object.fromEntries(f)));},
    newBank() {this.modal('Add a bank account',`<label>Owning entity<select name="entity_id" required>${this.options(this.context.entities)}</select></label>`+this.field('name','Bank account name')+this.field('code','Short code')+this.field('coverage_start','Earliest supported date','date')+`<label><input name="pooled" type="checkbox"> Holds pooled funds</label><p>Opening balances are recorded separately from account setup.</p>`,async f=>this.command('create_account',{entity_id:Number(f.get('entity_id')),name:f.get('name'),code:f.get('code'),coverage_start:f.get('coverage_start'),pooled:f.has('pooled'),account_type:'asset',role:'bank'}));},
    async event(id) {try{const d=await this.request(`/portfolio/events/${id}`);this.modal(d.event.description,`<p>${this.esc(d.event.date)} · ${this.esc(d.event.code)}</p><p>${this.esc(d.event.rationale)}</p>${this.table(['Entity','Account','Debit','Credit'],d.lines.map(l=>[l.entity_id,this.esc(l.account_name),this.money(l.debit_cents),this.money(l.credit_cents)]))}<h3>Supporting documents</h3>${d.documents.map(x=>`<p>${this.esc(x.document.title)} · ${this.esc(x.page||'')}<br>${x.locations.map(l=>this.esc(l.locator)).join('<br>')}</p>`).join('')||'<p>No PDFs attached yet.</p>'}`,null);}catch(e){this.notice(e.message);}},
    async paymentRail(id) {
        try {
            const state=await this.request(`/portfolio/observations/${id}/state`);
            const rail=state.observation.payment_rail;
            const options=this.context.payment_rails;
            this.modal('Payment Rail',`<label>Payment Rail<select name="payment_rail" required>${this.options(options,'value','value',rail)}</select></label><details><summary>What each option includes</summary>${options.map(o=>`<p><strong>${this.esc(o.value)}</strong>: ${this.esc(o.includes)}</p>`).join('')}</details>`+this.field('evidence','Supporting evidence or reason'),async f=>this.command('set_payment_rail',{observation_id:id,payment_rail:f.get('payment_rail'),expected_payment_rail:rail,evidence:f.get('evidence')}));
        } catch(e) {this.notice(e.message);}
    },
    async classify(id,bankId) {
        const bank=this.context.banks.find(b=>b.account_id===bankId);if(!bank){this.notice('Bank account not in the current context.');return;}
        const accounts=(await this.request('/portfolio/records/accounts?limit=500&entity_id='+bank.entity_id)).rows.filter(a=>!['bank','bridge','due_from','due_to','custody_asset','custody_liability','payable','receivable'].includes(a.role));
        this.modal('Classify bank activity',`<label>Category<select name="offset_account_id"><option value="">Unclear — record in suspense</option>${this.options(accounts,'account_id','name')}</select></label><label>Property<select name="property_id"><option value="">Unallocated</option>${this.options(this.context.properties)}</select></label>`+this.field('rationale','What supports this classification?'),async f=>this.command('post_bank',{observation_id:id,offset_account_id:Number(f.get('offset_account_id'))||null,property_id:Number(f.get('property_id'))||null,rationale:f.get('rationale')}),'Post activity');
    },
    async resolve(id,entityId) {
        const accounts=(await this.request('/portfolio/records/accounts?limit=500&entity_id='+entityId)).rows.filter(a=>!a.role.startsWith('suspense')&&!['bank','bridge','due_from','due_to','custody_asset','custody_liability','payable','receivable'].includes(a.role));
        this.modal('Resolve suspense',`<label>Correct category<select name="account_id" required><option value="">Choose a category</option>${this.options(accounts,'account_id','name')}</select></label><label>Property<select name="property_id"><option value="">Unallocated</option>${this.options(this.context.properties)}</select></label>`+this.field('date','Correction date','date',this.state.end)+this.field('evidence','Explanation or supporting document reference'),async f=>this.command('correct_suspense',{review_id:id,account_id:Number(f.get('account_id')),property_id:Number(f.get('property_id'))||null,date:f.get('date'),evidence:f.get('evidence')}),'Post correction');
    },
    importForm() {
        const context = this.context, workspace = document.querySelector('.re-workspace');
        const {company_session_id, command_schema_digest} = context.connection;
        const banks = context.banks.filter(b => !this.state.entity_id || String(b.entity_id) === String(this.state.entity_id));
        if (!banks.length) return this.notice('Choose an entity with a bank account or add a bank account before importing.');
        if (!company_session_id || !command_schema_digest) return this.notice('Reload the book to verify its identity before importing.');
        if (document.querySelector('dialog.re-import[open]')) return;
        const choices = banks.map(b => {
            const holder = context.entities.find(e => e.id === b.entity_id);
            const label = b.name.replace(/\d{5,}/g, n => '••••' + n.slice(-4));
            return {id:b.account_id, name:`${holder?.name || 'Entity #' + b.entity_id} — ${label} (#${b.account_id})`};
        });
        const selected = banks.length === 1 ? banks[0].account_id : this.state.bank_id;
        const body = `<section data-source>
            <label>Bank account<select name="account_id" required>
                <option value="">Choose a holder and bank account</option>${this.options(choices,'id','name',selected)}
            </select></label>
            <label>Export file<input type="file" name="file" accept=".csv,.tsv,.xls,.xlsx,.ofx,.qbo,.qfx" required></label>
            <p class="re-note">Choose a bank export up to 25 MB. Use the issuer workflow for credit cards. PDF statements are supporting documents.</p>
            <div data-columns>
                <p>Use the exact column headings in the file. Leave unused optional columns blank.</p>
                <div data-sheet hidden><label>Worksheet name (required for multiple sheets)<input name="sheet" type="text"></label></div>
                <div class="re-columns">
                    ${this.field('date','Date column','text','Date')}
                    <label>Date format<select name="date_format"><option value="%Y-%m-%d">2026-12-31</option><option value="%m/%d/%Y">12/31/2026</option><option value="%m/%d/%y">12/31/26</option></select></label>
                </div>
                <div class="re-columns">
                    <label>Amount format<select name="amount_format"><option value="signed">Signed amount</option><option value="split">Separate debit and credit</option></select></label>
                    <div data-signed>${this.field('amount','Signed amount column','text','Amount')}</div>
                </div>
                <div data-split hidden><div class="re-columns">${this.field('debit','Debit column','text','Debit')}${this.field('credit','Credit column','text','Credit')}</div></div>
                <p class="re-note" data-signs></p>
                <div class="re-columns">
                    <div><label>Description column (optional)<input name="description" value="Description"></label>
                    <label>Reference or check number column (optional)<input name="reference"></label></div>
                    <div><label>External ID column (optional)<input name="external_id"></label>
                    <label>Payment Rail column (optional)<input name="payment_rail"></label></div>
                </div>
            </div>
        </section><p role="status" data-status></p>`;
        // Keep the file and its review in one dialog. A late response to a
        // cancelled preview must never reopen it or replace a later preview.
        const dialog = this.modal('Preview bank import',body,null);
        dialog.classList.add('re-import');
        const form = dialog.querySelector('form'), source = form.querySelector('[data-source]');
        const file = form.elements.file, mode = form.elements.amount_format;
        const close = form.querySelector('[data-cancel]'), status = form.querySelector('[data-status]');
        const error = form.querySelector('.re-error'), heading = form.querySelector('h2');
        const submit = document.createElement('button');
        submit.className = 'btn btn-primary';
        submit.type = 'submit';
        submit.textContent = 'Preview';
        close.after(submit);
        const statement = () => /\.(ofx|qbo|qfx)$/i.test(file.value);
        const updateFields = () => {
            const mapped = !statement(), split = mode.value === 'split';
            const show = (selector, visible) => {
                const part = source.querySelector(selector);
                part.hidden = !visible;
                part.querySelectorAll('input,select').forEach(el => el.disabled = !visible);
            };
            show('[data-columns]', mapped);
            show('[data-sheet]', mapped && /\.xlsx?$/i.test(file.value));
            show('[data-signed]', mapped && !split);
            show('[data-split]', mapped && split);
            source.querySelector('[data-signs]').textContent = split
                ? 'Use nonnegative values. A row can have a debit or a credit.'
                : 'Positive amounts are deposits. Negative amounts are withdrawals.';
            error.textContent = '';
        };
        file.onchange = mode.onchange = updateFields;
        updateFields();

        let busy = false, command = null;
        const current = () => dialog.open && workspace.isConnected && context === this.context;
        const confirm = () => form.querySelector('[name=confirm_bank]');
        const setSubmit = () => { submit.disabled = busy || confirm()?.checked === false; };
        dialog.addEventListener('cancel', event => { if (busy && command) event.preventDefault(); });
        form.onsubmit = async event => {
            event.preventDefault();
            if (busy || !dialog.open || confirm()?.checked === false) return;
            if (!current()) {
                error.textContent = 'The book or view changed. Close this window and preview again.';
                return;
            }
            const sending = Boolean(command), fields = new FormData(form);
            const lock = [...form.elements].filter(el => !el.disabled && (sending || el !== close));
            busy = true;
            lock.forEach(el => el.disabled = true);
            error.textContent = '';
            status.textContent = sending ? 'Importing bank rows…' : 'Reading the bank file…';
            try {
                if (sending) {
                    // Retries reuse the exact reviewed payload and key, even
                    // if the first response was lost after the database commit.
                    const result = await this.request('/portfolio/commands',{method:'POST',body:command});
                    if (!current()) return;
                    await this.refresh();
                    dialog.close();
                    this.notice(`Imported ${result.count} ${result.count === 1 ? 'movement' : 'movements'}. Already recorded ${result.duplicate_ids.length}. Awaiting duplicate review ${result.possible_duplicate_ids.length}.`);
                    return;
                }
                const target = choices.find(b => b.id === Number(fields.get('account_id')));
                const upload = new FormData(), mapping = {};
                const bankFile = statement();
                upload.set('file',fields.get('file'));
                if (!bankFile) {
                    for (const name of ['date','description','reference','external_id','payment_rail','amount','debit','credit']) {
                        if (fields.get(name)) mapping[name] = fields.get(name);
                    }
                    if (fields.get('sheet')) upload.set('sheet',fields.get('sheet'));
                    upload.set('date_format',fields.get('date_format'));
                }
                upload.set('mapping',JSON.stringify(mapping));
                const preview = await this.request('/portfolio/imports/preview',{method:'POST',body:upload});
                if (!current()) return;
                const {source_name,source_sha256,rows,statement_account:account} = preview;
                if (account?.account_type === 'credit_card') throw new Error('This is a credit card statement. Use the issuer workflow instead of a bank account.');
                if (bankFile && (account?.account_type !== 'bank' || account.currency !== 'USD' || !account.account_id)) {
                    throw new Error('The bank and currency could not be verified. Choose a USD bank statement.');
                }
                const payload = JSON.stringify({
                    operation:'import_bank', key:crypto.randomUUID(),
                    expected_connection:{company_session_id,command_schema_digest},
                    data:{account_id:target.id,source_name,source_sha256,rows}
                });
                this.importReview(source,preview,target);
                command = payload;
                if (confirm()) confirm().onchange = setSubmit;
                dialog.classList.add('re-wide');
                heading.textContent = 'Import preview';
                heading.tabIndex = -1;
                heading.focus();
                dialog.scrollTop = 0;
                submit.textContent = 'Import bank rows';
            } catch (err) {
                if (current()) error.textContent = sending && !err.status
                    ? 'The result is uncertain. Retry here to recover this same import safely.'
                    : err.message;
            } finally {
                busy = false;
                status.textContent = '';
                lock.forEach(el => el.disabled = false);
                setSubmit();
                if (dialog.open && !current()) {
                    submit.disabled = true;
                    error.textContent = 'The book or view changed. Close this window and check bank activity before retrying.';
                }
            }
        };
    },
    importTotals(rows) {
        // The sum of 20,000 valid rows can exceed Number.MAX_SAFE_INTEGER.
        let credits = 0n, debits = 0n, count = 0;
        for (const row of rows) {
            if (row.amount_cents > 0) { credits += BigInt(row.amount_cents); count++; }
            else debits += BigInt(row.amount_cents);
        }
        const signed = cents => {
            const abs = cents < 0n ? -cents : cents;
            const sign = cents < 0n ? '-' : cents > 0n ? '+' : '';
            return `${sign}$${(abs / 100n).toLocaleString('en-US')}.${String(abs % 100n).padStart(2,'0')}`;
        };
        return `<div class="re-periods" aria-label="Full file totals">
            <span>Debits (${rows.length-count}) <strong>${signed(debits)}</strong></span>
            <span>Credits (${count}) <strong>${signed(credits)}</strong></span>
            <span>Net <strong>${signed(credits+debits)}</strong></span></div>`;
    },
    importReview(section,preview,target) {
        const {rows,source_name,statement_account:account} = preview;
        const mask = value => '••••' + (value.length > 4 ? value.slice(-4) : '');
        const bank = account ? mask(account.account_id) : '';
        // A short account suffix such as "1" must not change unrelated dates,
        // check numbers or row positions. Mask longer IDs even inside memos.
        const show = value => this.esc(account && account.account_id.length > 4
            ? String(value ?? '').replaceAll(account.account_id, () => bank) : value);
        const name = show(source_name.replace(/\d{5,}/g,mask));
        const sheet = rows[0].source_sheet;
        section.className = 're-import-review re-detail';
        section.innerHTML = `<p><strong>${show(target.name)}</strong></p>
            <p>${rows.length} bank ${rows.length === 1 ? 'movement' : 'movements'} from ${name}${sheet ? ' · ' + show(sheet) : ''}</p>
            ${this.importTotals(rows)}
            <div class="re-section-head"><span role="status" data-range></span><div>
                <button type="button" class="btn btn-sm" data-prev>Previous</button>
                <button type="button" class="btn btn-sm" data-next>Next</button>
            </div></div>
            <div data-rows></div>
            <p>Import preserves bank evidence. Classification and posting follow separately.</p>
            ${account ? `<label><input type="checkbox" name="confirm_bank" required>I verified that USD bank account ${this.esc(bank)} belongs to ${show(target.name)}.</label>` : ''}`;
        const previous = section.querySelector('[data-prev]'), next = section.querySelector('[data-next]');
        const size = 25, showId = rows.some(row => row.external_id);
        const page = start => {
            const end = Math.min(start + size, rows.length);
            section.querySelector('[data-range]').textContent = `Rows ${start+1}–${end} of ${rows.length}`;
            previous.disabled = start === 0;
            next.disabled = end === rows.length;
            previous.onclick = () => page(start-size);
            next.onclick = () => page(end);
            section.querySelector('[data-rows]').innerHTML = this.table(
                ['Row','Date','Description','Reference',...(showId ? ['External ID'] : []),'Payment Rail','Debit','Credit'],
                rows.slice(start,end).map((r,i) => [
                    this.esc(r.physical_row ?? start+i+1), this.esc(r.date), show(r.description), show(r.reference),
                    ...(showId ? [show(r.external_id)] : []), show(r.payment_rail || 'Other/Unknown'),
                    r.amount_cents < 0 ? this.money(r.amount_cents) : '',
                    r.amount_cents > 0 ? '+' + this.money(r.amount_cents) : ''
                ])
            );
        };
        page(0);
    },
};
