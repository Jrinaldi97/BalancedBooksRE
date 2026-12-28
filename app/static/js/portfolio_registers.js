/* Read-only portfolio views. Every request uses the native ledger's figures. */
const PortfolioRegisters = (() => {
    const page = PortfolioPage;
    const escape = value => page.esc(value);
    const money = n => n == null ? 'Unknown' : page.money(n);
    const value = n => `<span class="re-value">${money(n)}</span>`;
    const note = text => `<small>${escape(text)}</small>`;
    const entity = id => page.context.entities.find(e => e.id === id)?.name || (id ? 'Entity #' + id : 'Unassigned');
    const bank = id => page.context.banks.find(b => b.account_id === id)?.name || (id ? 'Bank #' + id : 'Unknown bank');
    const event = id => id ? `<button class="btn btn-sm" type="button" onclick="PortfolioPage.event(${Number(id)})">Entry ${Number(id)}</button>` : '';
    const labels = counts => Object.entries(counts).map(([k,v]) => v + ' ' + k.replaceAll('_',' ')).join(' · ');
    const reportNotes = notes => `<details class="re-note"><summary>Scope and evidence limits</summary><ul>${notes.map(n=>`<li>${escape(n)}</li>`).join('')}</ul></details>`;

    // All page navigation belongs to the dialog in which it was requested.
    // Reject a stale book, and ignore late responses after a filter change.
    function register({title, scope, controls='', endpoint, filters, render, configure, digest}) {
        const dialog = page.modal(title,
            `<p>${escape(scope)}</p><div class="re-report-tools">${controls}</div>
            <div class="re-detail" aria-live="polite"></div><div class="re-page"></div>`);
        dialog.classList.add('re-wide','re-register');
        const form = dialog.querySelector('form');
        form.setAttribute('data-readonly-ok','');
        const body = form.querySelector('.re-detail'), nav = form.querySelector('.re-page');
        const limit = 40;
        let sequence = 0, queryKey;
        async function load(offset=0) {
            const seq = ++sequence;
            body.textContent = 'Reading the selected records…';
            nav.replaceChildren();
            try {
                const q = filters(form.elements);
                if (queryKey !== q.toString()) offset = 0;
                queryKey = q.toString();
                q.set('limit',limit);
                q.set('offset',offset);
                if (digest) q.set('expected_book_digest',digest);
                const data = await page.request('/portfolio/'+endpoint+'?'+q);
                if (!dialog.open || seq !== sequence) return;
                digest = data.book_digest;
                const {html,total,ready} = render(data,form.elements,()=>load());
                body.innerHTML = html;
                ready?.(body);
                const count = document.createElement('span');
                count.textContent = total ? `Showing ${offset+1}–${offset+data.rows.length} of ${total}` : 'No matching records';
                nav.append(count);
                for (const [label,target] of [['Previous',offset ? Math.max(0,offset-limit) : null],['Next',data.next_offset]]) {
                    if (target == null) continue;
                    const button = document.createElement('button');
                    button.type = 'button';
                    button.textContent = label;
                    button.className = 'btn btn-sm';
                    button.onclick = () => load(target);
                    nav.append(button);
                }
                dialog.scrollTop = 0;
            } catch (err) {
                if (dialog.open && seq === sequence) body.textContent = err.message;
            }
        }
        form.onsubmit = e => { e.preventDefault(); load(); };
        configure?.(form.elements,()=>load());
        load();
    }

    function properties() {
        let query;
        try { query = page.pinnedReport(); }
        catch (err) { page.notice(err.message); return; }
        query.delete('compare_start');
        query.delete('compare_end');
        const basis = query.get('basis') === 'accrual' ? 'Accrual' : 'Modified cash by bank posting';
        const holder = query.has('entity_id') ? entity(Number(query.get('entity_id'))) : 'All entities';
        const fields = {
            results: [[T('Income'),'income'],['Cost of sales','cost_of_goods_sold'],['Expenses','expense'],[T('Net Income'),'net_income']],
            bank: [[T('Income'),'bank_management_income'],['Expenses','bank_management_expense'],['Other','bank_management_other'],['Net allocation','bank_management_net'],['Bank ledger change','bank_movement']],
            deposit: [['Opening','deposit_opening'],['Change','deposit_change'],['Closing','deposit_ending']],
            last: [['Opening','last_month_rent_opening'],['Change','last_month_rent_change'],['Closing','last_month_rent_ending']],
        };
        register({
            title:'Property summary',
            scope:`Current period · ${query.get('start')} to ${query.get('end')} · ${holder} · ${basis}`,
            endpoint:'property-summary',
            controls:`<label>Group by<select name="grouping"><option value="properties">Property</option><option value="property_entity">Property and entity</option></select></label>
                <label>Figures<select name="figures"><option value="results">${escape(Terms.text('Income and expenses'))}</option><option value="bank">Bank allocations and movement</option><option value="deposit">Security deposits</option><option value="last">Last-month rent</option></select></label>
                ${query.has('property_id')?'':'<label class="re-field-inline"><input type="checkbox" name="unassigned">Unassigned only</label>'}`,
            configure(c,load) {
                c.grouping.onchange = c.figures.onchange = load;
                if (c.unassigned) c.unassigned.onchange = load;
            },
            filters(c) {
                const q = new URLSearchParams(query);
                q.set('view',c.grouping.value);
                if (c.unassigned?.checked) q.set('unassigned_only','true');
                return q;
            },
            render(d,c) {
                const cols = fields[c.figures.value];
                const split = d.view === 'property_entity';
                const amounts = r => cols.map(([,key])=>value(r[key+'_cents']));
                const rows = d.rows.map(r=>[
                    r.unassigned ? 'Unassigned' : escape(r.property_name)+note('Property #'+r.property_id),
                    ...(split?[escape(entity(r.entity_id))]:[]), ...amounts(r)]);
                const header = ['Property',...(split?['Entity']:[]),...cols.map(([name])=>name)];
                if (rows.length) rows.push(['Total · all pages',...(split?['']:[]),...amounts(d.totals)]);
                const text = {results:'Unassigned rows include general activity. A property without relevant entries can be absent.',
                    bank:'Allocations follow the management records. The bank ledger includes financing and internal property transfers. Reallocating cash between properties can leave the actual bank balance unchanged.',
                    deposit:'These are posted liability balances. Compare them with the tenant records and funds held.',
                    last:'These are posted liability balances. Compare them with the tenant records and funds held.'};
                return {total:d.row_count,html:`<p>Provisional · ${d.property_count} properties · ${text[c.figures.value]}</p>`+
                    reportNotes(d.notes)+page.table(header,rows),
                    ready:body=>{if(rows.length)body.querySelector('tbody tr:last-child').classList.add('re-total');}};
            },
        });
    }

    function shortages() {
        const {entity_id} = page.state;
        const field = document.querySelector('.re-filters [data-period=end]');
        if (!field?.value || !field.reportValidity()) {
            page.notice('Enter a complete Through date to assess shortages.');
            return;
        }
        const end = field.value;
        let selected;
        register({
            title:'Shortages by bank and fund',
            scope:`Currently open through ${end} · ${entity_id ? entity(Number(entity_id)) : 'All entities'} · All properties`,
            endpoint:'shortage-register',
            controls:`<label>Show<select name="show"><option value="groups">Bank and fund groups</option><option value="alerts">Individual alerts</option></select></label>
                <button type="button" class="btn btn-sm" name="clearGroup" hidden>All groups</button>`,
            configure(c,load) {
                c.show.onchange = () => { selected = null; c.clearGroup.hidden = true; load(); };
                c.clearGroup.onclick = () => { c.show.value='groups'; c.show.onchange(); };
            },
            filters(c) {
                const q = new URLSearchParams({through:end,view:c.show.value});
                if (entity_id) q.set('entity_id',entity_id);
                if (selected) {
                    for (const key of ['entity_id','account_id','fund_id','scope']) {
                        if (selected[key] != null) q.set(key,selected[key]);
                    }
                }
                return q;
            },
            render(d,c,load) {
                const groups = d.view === 'groups';
                const heads = groups ? ['Bank and holder','Scope','Alert dates','Alerts','Assessment','At cutoff']
                    : ['Review','Bank and scope','Alert date','Original close','Revised close','At cutoff','Assessment'];
                const rows = d.rows.map((r,i)=>groups ? [
                    escape(r.account_name||'Unknown bank')+note(entity(r.entity_id)),
                    escape(r.fund_code || r.scope)+(r.fund_id?note('Fund #'+r.fund_id):''),
                    escape(r.first_alert_date || 'Undated')+(r.distinct_alert_dates>1 ? note('to '+r.last_alert_date) : ''),
                    `<button type="button" class="re-account-link" data-group="${i}">View ${r.open_alerts}</button>`,
                    escape(labels(r.by_classification)),value(r.effective_current_balance_cents)] : [
                    '#'+r.review_id+note(r.review_code.replaceAll('_',' '))+event(r.original_event_id),
                    escape(bank(r.account_id))+note(entity(r.entity_id))+
                        note(r.fund_id ? 'Fund #'+r.fund_id : r.scope),
                    escape(r.alert_date || 'Undated'),value(r.original_scope_balance_cents),
                    value(r.effective_historical_balance_cents),value(r.effective_current_balance_cents),
                    escape(r.classification.replaceAll('_',' '))]);
                const summary = `<p>${d.open_alerts} open alerts · ${d.group_count} groups · ${d.excluded_after_cutoff} later alerts · ${d.excluded_evidence_gaps} evidence gaps excluded</p>
                    <p class="re-note">Do not add these balances. Alerts can overlap. Later funds cannot establish what was available on the alert date.</p>`;
                return {total:groups?d.group_count:d.open_alerts,html:summary+reportNotes(d.limitations)+page.table(heads,rows),
                    ready:body=>body.querySelectorAll('button[data-group]').forEach(button=>{
                        button.onclick = () => {
                            selected = d.rows[Number(button.dataset.group)];
                            c.show.value = 'alerts';
                            c.clearGroup.hidden = false;
                            load();
                        };
                    })};
            },
        });
    }

    function checks() {
        if (document.querySelector('#re-notice[data-date-notice]')) {
            page.notice('Wait for a complete period to load before searching checks.');
            return;
        }
        const {entity_id,bank_id,start,end} = page.state;
        const holder = entity_id ? entity(Number(entity_id)) : 'All entities';
        const account = bank_id ? bank(Number(bank_id)) : 'All banks';
        register({
            title:'Check register',
            scope:`${start} to ${end} · ${holder} · ${account} · All properties`,
            endpoint:'check-register',
            controls:`<label>Exact check number<input type="text" name="reference" maxlength="200" autocomplete="off"></label>
                <label class="re-field-inline"><input type="checkbox" name="missing">Missing number only</label>
                <button type="submit" class="btn btn-primary">Search checks</button><button class="btn" name="clearSearch" type="button">Clear</button>`,
            configure(c,load) {
                c.missing.onchange = () => {
                    c.reference.disabled = c.missing.checked;
                    if (c.missing.checked) c.reference.value = '';
                    load();
                };
                c.clearSearch.onclick = () => { c.reference.value = ''; c.missing.checked = false; c.missing.onchange(); };
            },
            filters(c) {
                const q = new URLSearchParams({start,end});
                if (entity_id) q.set('entity_id',entity_id);
                if (bank_id) q.set('account_id',bank_id);
                if (c.missing.checked) q.set('missing_reference','true');
                else if (c.reference.value.trim()) q.set('check_number',c.reference.value.trim());
                return q;
            },
            render(d,c) {
                const t = d.totals;
                const summary = `<p>${t.observations} checks · ${t.missing_reference_count} without a number · ${t.repeated_number_count} repeated numbers by account</p>
                    <p>Incoming ${money(t.incoming_cents)} · Outgoing ${money(t.outgoing_cents)} · Net ${money(t.net_cents)}</p>
                    <p class="re-note">Only bank activity marked as checks is included. Leading zeros matter. Inspect the underlying evidence before identifying the recipient.</p>`;
                const docs = r => {
                    const links = r.linked_documents.map(l=>'#'+l.document_id+(l.page?' · '+l.page:''));
                    const periods = r.covering_statements.map(s=>s.start+' to '+s.end+(s.document_id?' · #'+s.document_id:''));
                    return `<details><summary>${r.linked_document_count} linked · ${r.covering_statement_count} statements</summary>
                        ${note('Linked documents') }${escape(links.join(', ')||'None')}
                        ${note('Statement periods') }${escape(periods.join(', ')||'None')}
                        ${r.linked_document_count>links.length||r.covering_statement_count>periods.length ? note('Additional references available in the evidence plan.') : ''}</details>`;
                };
                const rows = d.rows.map(r=>[
                    escape(r.date)+note('Observation #'+r.observation_id),
                    escape(bank(r.account_id))+note(entity(r.entity_id)),
                    escape(r.check_number || (r.missing_reference?'Missing':'Withheld'))+
                        (r.repeated_number ? note(r.same_account_count+' uses') : ''),
                    escape(r.payee.display_name || '—')+note((r.payee.status||'unresolved').replaceAll('_',' ')),
                    value(r.amount_cents),docs(r),event(r.event_id)||escape(r.observation_status)]);
                const heads = ['Date','Account','Number','Payee status','Movement','Evidence','Source'];
                return {total:t.observations,html:summary+reportNotes(d.limitations)+page.table(heads,rows)};
            },
        });
    }

    function find() {
        if (!document.querySelector('.re-workspace') || document.querySelector('dialog[open]')) return;
        const dialog = page.modal('Find in this company', `
            <label>Find a page, entity, property or bank account
            <input name="query" type="search" autocomplete="off" placeholder="Type a name, code or ID"></label>
            <p class="re-note">Choose a record to replace the current filters and keep the dates. Use the arrow keys and Return to open a result.</p>
            <div role="status"></div><div class="re-hits"></div>`);
        const form = dialog.querySelector('form');
        form.setAttribute('data-readonly-ok','');
        const field = form.elements.query, results = form.querySelector('.re-hits');
        const pages = [
            ['Portfolio overview','#/'],['Bank activity','#/portfolio/activity'],
            ['Needs review','#/portfolio/review'],['Financial statements','#/portfolio/reports'],
            ['Entities and properties','#/portfolio/setup'],
        ].map(([name,url])=>({name,url,category:'Page',label:'Keep filters'}));
        const records = [
            ...page.context.entities.map(r=>({name:r.name,code:r.code,id:r.id,category:'Entity',label:'Overview',
                url:'#/',filters:{entity_id:String(r.id)}})),
            ...page.context.properties.map(r=>({name:r.name,code:r.code,id:r.id,category:'Property',label:'Statements',
                url:'#/portfolio/reports',filters:{property_id:String(r.id)}})),
            ...page.context.banks.map(r=>({name:r.name,id:r.account_id,category:'Bank',label:entity(r.entity_id)+' · Bank activity',
                url:'#/portfolio/activity',filters:{entity_id:String(r.entity_id),bank_id:String(r.account_id)}})),
        ];
        const normalize = s => s.normalize('NFKD').replace(/\p{M}/gu,'').toLocaleLowerCase();
        function draw() {
            const terms = normalize(field.value.trim()).split(/\s+/);
            const matches = [...pages,...records].filter(r=>{
                const text = normalize([r.name,r.code,r.category,r.id && '#'+r.id,r.filters?.bank_id && r.label].filter(Boolean).join(' '));
                return terms.every(t=>text.includes(t));
            });
            form.querySelector('[role=status]').textContent = matches.length ? `${matches.length} results` : 'No matches in this company';
            results.replaceChildren();
            for (const r of matches) {
                const button = document.createElement('button');
                button.type = 'button';
                const kind = document.createElement('small'), name = document.createElement('strong'), target = document.createElement('span');
                kind.textContent = r.category+(r.id ? ' #'+r.id : '');
                name.textContent = r.name+(r.code && r.code!==r.name ? ' · '+r.code : '');
                target.textContent = r.label;
                button.append(kind,name,target);
                button.onclick = () => {
                    dialog.close();
                    if (r.filters) Object.assign(page.state,{entity_id:'',property_id:'',bank_id:''},r.filters);
                    page.offset = page.reviewOffset = 0;
                    page.refreshEpoch = (page.refreshEpoch||0)+1;
                    App.navigate(r.url);
                };
                results.append(button);
            }
            results.scrollTop = 0;
        }
        field.addEventListener('input',draw);
        field.addEventListener('search',draw);
        form.onsubmit = e => { e.preventDefault(); results.firstElementChild?.click(); };
        form.addEventListener('keydown', e=>{
            if (e.isComposing || !['ArrowDown','ArrowUp'].includes(e.key)) return;
            const buttons = [field, ...results.children];
            const i = buttons.indexOf(e.target);
            if (i === -1) return;
            e.preventDefault();
            buttons[(i+(e.key==='ArrowDown'?1:-1)+buttons.length)%buttons.length].focus();
        });
        draw();
        field.focus();
    }

    return {checks,properties,shortages,find};
})();
