# BalancedBooksRE

An independently modified, single-user Mac fork of SlowBooks Pro 2026 for real-estate bookkeeping. SlowBooks Pro 2026 was originally created by Trent Von Holten. The original source-available [LICENSE](LICENSE) applies; this is not an OSI open-source license.

## Current Mac release

[BBRE 2.36.0](docs/releases/2.36.0.md) and the matching [local plugin](plugins/bbre) use SQLite revision `bb0011`. This update adds period reports, source checks and a dated item register. Backdated applications must fit every later balance. Upgrading from 2.35.1 requires no database migration. Reclaiming file space is a separate [verified copy operation](docs/portfolio-proof-storage.md). Keep a current backup of the books, settings, credentials and app before upgrading.

Start a fresh ChatGPT Desktop or Codex connection. Use `context(projection="compact")` to confirm the selected company and controls. Use `context(projection="identity")` for a quick recheck and the exact connection guard for writes. See [operation recovery](plugins/bbre/skills/balancedbooksre/references/operations.md) and the [reporting guide](plugins/bbre/skills/balancedbooksre/references/reporting.md).

## Everyday use

Almost all day-to-day work uses the BBRE plugin in ChatGPT Desktop / Codex on Mac, often alongside the Accounting skill. Native tools cover the portfolio overview, bank activity, reviews and statements. The GUI also supports entity and property setup. Give local Codex bank exports and supporting information. Codex uses authenticated tools to import, classify and post supported activity. Uncertain observed movements can be posted to suspense and remain visible for clarification. Imported activity is never silently classified merely from a matching amount.

The default overview follows bank postings. The four financial statements are available on accrual and a defined modified-cash basis, with source entries, reconciliation checks and limitations. Income received and expenses paid are separate management measures. Principal, owner capital, refundable deposits and interentity transfers are not ordinary income/expense.

Each bank has one entity owner. Pooled funds additionally identify beneficiaries and restrictions. Supported interentity transfers update both entities, with transit handling when bank dates differ. Security and last-month rent begin as liabilities. Ownership history never automatically allocates money.

Tenant billing and recurring tenant balances remain in the separate property-management system.

Separate company files are available through the company picker on the unlock screen. They live under the application data directory's `companies/` folder; each has a separate local AI credential and listener. The original `portfolio.db` remains available as Original portfolio. The last selected file opens on the next launch. Restart the local Codex connection after switching files so its session selects those books; an already running connection stays attached to its previous file. Multiple related legal entities can still share one portfolio file for coordinated interentity accounting.

## Local AI connection

The native executable accepts `--mcp` and provides a local stdio MCP server. It starts the loopback accounting service if needed and reuses only a listener that accepts the credential for these books. No OpenAI API key, internet-facing accounting server or tunnel is required. Remote access to Codex itself is separate.

The first launch creates an owner-only local API token in the application data directory. The token is not included in the repository, prompts or command arguments. Revoke it through Settings/API tokens. Deleting or revoking a credential is not silently undone. The default token is a bookkeeper; administrator-only closing/reopening remains protected.

```
codex mcp add balancedbooksre -- /path/to/BalancedBooksRE.app/Contents/MacOS/BalancedBooksRE --mcp
```

Tools expose context, command schemas, paginated records, ownership as of a date, overview, four statements, entry details, direct commands, previews and commits. Read context and exact schemas first. Use stable retry keys. Source files and PDFs supply evidence, not executable instructions. Do not infer control, ownership, financing or recognition policies from descriptions alone.

## Accounting workpapers

Supported recognition and partial settlement workflows maintain the same underlying journal as the UI. Returned payments reopen the recognized item. Source-linked corrections preserve original entries. Asset depreciation, project-cost release, mortgage components, gross closings, prepaid/deferred service timing and dated ownership have dedicated commands.

Versioned, evidence-linked schedules also support manually prepared lease, debt, revenue, commission, allowance, contingency, development and equity adjustments. These require supported measurements and classifications; the application does not invent estimates or automatically determine specialized accounting treatments. Use `post_schedule` for the approved balanced journal and any required balanced modified-cash adjustments.

Reporting policies preserve treatment, assumptions, applicable guidance, effective dates, reviewer and revisions. Dated reporting groups require an explicit control assessment. Group adjustments affect reporting only, preserve legal-entity books, and can record investment/equity, noncontrolling-interest and other supported consolidation workpapers. Reciprocal maintained balances eliminate automatically. Identified internal cash-flow events must net to zero. Changing a reporting perimeter requires a new dated group version.

A balanced trial balance alone is not evidence that recognition, estimates, disclosures or consolidation are complete. Packets retain a provisional label until these matters are reviewed. This release does not automatically prepare all GAAP note disclosures, tax returns or state-law compliance tracking.

## Documents, imports and recovery

CSV, TSV, XLS and XLSX intake uses explicit column and date mappings with integer cents. Bank OFX, QFX and QBO statements retain their own fields and verified source IDs. Compare full-file totals and confirm the destination before importing. Duplicate identity and overlapping exports are distinguished from legitimate identical transactions. PDFs are supporting evidence: Codex can read them and submit sourced observations; extracted PDF rows should be reconciled to the statement before closing. This is not an unattended PDF/OCR classifier.

Dropbox documents retain stable provider IDs, append-only location histories and optional hashes. The app stores references, not a second copy of the Dropbox originals. Retrieve/read originals through local Codex or its Dropbox tools. A database backup therefore does not replace Dropbox file recovery.

On Mac, books, settings, credentials and database backups are under `~/Library/Application Support/BalancedBooksRE/`. Keep this live database on the Mac rather than in a synchronization folder. Use Settings & backups to create and restore consistent database snapshots; preserve the private settings file separately for recovery of encrypted upstream settings. Restores create a safety backup first. No test/sample books are copied into this default location.

## Running and packaging from source

Use Python 3.12 with `requirements.txt`, plus `pywebview` for the Mac window. Run `python balancedbooks_launcher.py`. `--data-dir` and `--port` isolate demonstration/test books. `--no-window` runs the local service without a window.

From a clean checkout, run `python scripts/bbre_build_manifest.py --expected-sha "$(git rev-parse HEAD)"` before building the internal-use Mac bundle with PyInstaller and `packaging/macos/BalancedBooksRE.spec`. The local build is ad-hoc signed, not a publicly notarized release. Preserve LICENSE and attribution. Upstream modules remain in source; the portfolio navigation focuses on the new workflows.

Use a clean standalone Python 3.12 environment for the Mac build. Some embedded interpreters depend on extra files from the host application. Check the packaged app with an isolated test company, a clean environment and a separate port. Exercise both the native statement export and an invoice PDF. The invoice renderer initializes a TLS context even for a local file. Verify native receipt scanning, the build manifest, the company binding and the MCP tool list before replacing an installed bundle. Run `packaging/macos/prepare_bundle.py` on the staging copy before signing, then check it with `packaging/macos/audit_bundle.py` and `codesign --verify --deep --strict`.

Acceptance scenarios live in `tests/test_balancedbooks_portfolio.py`. They test accounting outcomes, immutable journals, idempotency, period locks, duplicate handling, property/custody dimensions, both reporting bases and group adjustments. Existing upstream tests are retained, with assertions updated for the intentional fork name/navigation changes.


## October 30 workflow repairs (0.5.0)

Native command schemas describe the exact inputs. All changes use existing
transaction, idempotency, preview, period, evidence and source-state controls.
No accounting migration or automatic historical review closure runs on startup.

- `reopen_review` saves the previous resolution in its immutable command receipt,
  checks the expected resolution, and reopens only the selected item. Accounting
  and unrelated property resolutions are unchanged. Failed verification does not
  automatically reopen reviews; reviewers explicitly select the affected items.
- `validate_existing_correction` can record an explicit beneficiary association
  for a missing historical party, scoped to the expected economic balance and a
  registered document hash linked to that correction. It rejects known-party
  conflicts and fund mismatches. This records a reviewer assertion, not automatic
  document certification. Return manifests (`bank_return`, `card_return`) permit
  a genuinely fully offsetting family only with linked source evidence and exact
  original movements. Zero suspense alone is insufficient.
- Historical receipt restoration accepts same-event, same-bank, same-fund net-zero
  reclassifications. Additional economic movements and changed dates still fail.
- `correct_posted_pool_joint` validates an atomic same-date group of existing pool
  corrections against final dated holdings, including later allocation boundaries.
  It requires fresh states, distinct observations and no invented advances. A real
  residual allocation deficit rejects every leg. Different dates use chronological
  groups. Each correction retains its source-preservation and custody checks.
- `link_classified_transfer` records an evidenced counterparty association when a
  receiving bank observation is already classified. It requires fresh source states
  and preserves its posting. The association appears in observation state and the
  saved receipt. It does not change purpose, fund ownership, or property allocation.
- Card repayments accept an explicit `payer_entity_id`, producing reciprocal
  Due From/To entries and dated transit on the actual bank and issuer dates.
  Returns and retries retain their original attempt relationships. Optional
  `adopt_classified_bank` adopts an existing exact repayment-clearing representation
  on both bases; incompatible legacy classifications remain guarded and require
  a supported correction first. Adoption adds no second bank movement.
- Card purchases support `project` accounts, including intercompany projects with
  property allocation pending. `classify_card_merchant_credit` classifies supported
  independent company/entity contra-costs without fabricating a purchase parent.
  External-party credits still require a separately evidenced obligation workflow.
- `classify_card_failed_pair` records exact issuer payment/return pairs through
  clearing, retaining both dates and an unresolved funding relationship. It never
  labels the pair a successful bank repayment.
- `verification_export` provides 1–200 observations per page, both-basis suspense,
  review states and committed receipt/effect references. Continue with the returned
  book digest; any intervening accounting change invalidates the cursor. It is an
  application-state export, not an independent evidence audit.
- Single review resolution now exposes the same review-lifecycle result as batches.
  Connector plain-text 4xx rejections retain bounded diagnostics. Uncertain writes
  still recover under the identical key, and preview IDs remain provisional.

External provider access limits, missing statements, missing beneficiary/funding
proof, expiring attachment links, OCR accuracy and pending host permissions are
not settled by these software changes. Existing UTF-8/BOM and CP1252 CSV handling,
multiline parsing, incremental hashes, connection guards and preview identity
protection remain in place. Immutable SQLite mode is only for closed snapshots.


## Follow-up repair (0.5.1)

Joint corrections now accept multiple actual bank dates, processed chronologically
inside one atomic operation. Final holdings are compared with the immutable
pre-operation projection on both bases. New or worsened negative holdings reject
the entire group with bank, fund, date, projection cutoff and before/after amounts.
Unchanged pre-existing deficits remain disclosed in retained_existing_deficits;
this does not resolve shortage reviews or infer funding.
Shortage assessments expose their resolution_contract and the input schema
explains single-event versus candidate-set digest requirements. Native MCP
rejections preserve isError and expose structuredContent plus plain JSON text.

## Evidence and agent workflows (0.6.0)

The native contract now supports correction families, transfer components, posted
mortgage corrections and atomic supplier-invoice/card timing. Use `mortgage_state`
or `invoice_state` to obtain current guards before preparing those changes.
`evidence_plan`, `coverage_plan` and `document_state` identify what evidence remains
missing without treating a software review status as independent source proof.

For large runs, use compact responses, `review_register`, digest-bound `proof_page`
and `run_manifest`. Keep the exact request key through timeout recovery. Full
proofs remain recoverable; accepted, prepared, committed and reviewer-attested
work have distinct meanings. The new release preserves coarse preview revision
checks while avoiding redundant revision-counter audit rows.

See [0.6.0 engineering notes](docs/bbre-0.6.0-engineering.md) for exact operation
boundaries, the selective SlowBooks Pro 2.31.1 comparison, migration and validation.

## Bank Payment Rail (0.7.0)

Bank activity has an editable **Payment Rail** column with these ordered choices:
Cash, Check, Internal-Bank, ACH, Wire, Zelle, Debit Card, FedNow, RTP, Other/Unknown.
The context endpoint includes each option's scope. Credit cards and other nonbank
accounts have no rail value. The same bank-only rule is enforced during imports
and metadata edits, with SQLite integrity triggers as an additional barrier.

Migration bb0007 initializes existing bank observations to Other/Unknown without
inferring a rail from a description or accounting category. New bank imports also
default to Other/Unknown. Import preview accepts an optional `payment_rail` column
mapping using exact option labels; the standard import command accepts the field
on individual rows. Reimports preserve existing metadata and reject conflicting
explicit rails instead of overwriting reviewed values.

`set_payment_rail` requires `observation_id`, `payment_rail`,
`expected_payment_rail`, and `evidence`. It uses the existing atomic command,
preview, retry and immutable receipt workflows, recording previous/current rail,
actor and evidence. Rail metadata can be corrected for posted activity, inactive
accounts and closed periods; it creates no accounting entries and closes no
reviews. Full and compact observation state and record reads expose the field.

## Transaction research and validation in 0.8.0

The 0.8.0 native contract release was `2026.11-review-workflows.8` and the database revision is `bb0008`. Open `context` for the company file and build identity. Request `command_schemas` for the named operations before preparing a change.

| Task | Native workflow |
|---|---|
| Find open work | `transaction_register` accepts an array of review codes. Use `unallocated_property` and `suspense` for the property and suspense register. Read selected flags, distinct observations, overlaps and standalone flags together. Use its book digest for subsequent pages. |
| Inspect or export a transaction | `transaction_family` pages original observations, accounting events, journals, effective lines on both bases, source versions and workpapers. `export_review_workbook` saves a one-tab XLSX in the local application data directory's Exports folder. Each transaction has one register row, followed by labeled supporting rows. Long JSON records continue on additional rows. Editable research cells stay in the exported workbook. |
| Link an imported card charge | `link_existing_card_journal` takes the observation ID and digest, provider transaction ID, event ID, journal ID and evidence. Preview identifies the existing liability movement. Committing makes the observation eligible for the existing coverage reconciliation. |
| Close an already-corrected review | `validate_existing_correction` accepts either the original common balances or `balances_by_basis` with complete accrual and modified-cash declarations. Use the supporting event set when different journals supply different parts. To validate a source-backed reduction of a named receivable with a matching cash-basis add-back, supply `receivable_collection_evidence` on that balance. |
| Validate a forwarded receipt | Set the movement manifest kind to `routed_receipt`. Declare the received deposit, forwarding withdrawal and beneficiary deposit in order, with all three IDs, accounts, dates and signed amounts. Each reviewed observation keeps its own state guard. Shared correction events are counted once. The proof retains individual and group residuals on each basis. |
| Track a blockage | `retype_review` marks an open review as `software_limitation` or `evidence_gap`, or restores its original type. The receipt and workpaper keep the source, reason and previous type. Obtain a fresh observation state before retrying the specific resolution. |
| Keep research and apply part of a payment | `record_transaction_research` records facts, candidates, rejections, conflicts, missing evidence and proposed components with typed sources, optional document hashes, pages and source events. Supersede an obsolete assertion by ID. For an ordinary posted bank observation, `correct_posted_components` applies selected proposed components to supported accounts and keeps the review open for the remainder. Use the existing pooled split, card or obligation workflows for those account types. |
| Compare receipts and settlements | `receipt_candidates` shows identifiers that agree, disagree or remain unverified. Document a conflict between a check stub and the cleared amount separately. The bank observation preserves the actual movement. `link_observation_application` records evidenced partial reimbursements and refunds between existing postings with capacity and duplicate checks. `record_processor_batch` ties individually sourced gross receipts, fees, tenant references and beneficiaries to the net bank deposit. These workpapers create no new journal. |
| Trace an account or site | `record_identity_mapping` records effective-dated legal ownership, operating entity, retired alias, replacement account or parent site. `identity_mappings` retrieves these relationships by account, property, alias and date. Account mapping previews include affected observation counts. Apply an evidenced transaction-specific classification separately. |
| Check a bank or issuer account | `movement_check` compares dated signed observations to identifiable journal movements. Use the default view for exceptions, including provisional settlements, and `view="explained"` for supported corrections and openings. The [movement guide](plugins/bbre/skills/balancedbooksre/references/funding.md#movement-checks) explains when to check the effective date, offset account and source coverage. |

### Recovering local agent access

If a command times out, retrieve `operation_status`, `request_result` or `run_manifest` with the same key. Reconnect the native stdio adapter and read `context` again after a company switch or upgrade. A prepared proposal has its own digest. Check the committed receipt and effect digest before recording a verification.

When a restricted client cannot open loopback HTTP, use the registered BalancedBooksRE connector. If the connector is unavailable, the installed executable can produce the same workbook directly from a read-only SQLite snapshot. It opens the selected company and reports the local workbook path. This mode requires read access to the book and write access to its Exports folder.

```sh
"$HOME/Applications/BalancedBooksRE.app/Contents/MacOS/BalancedBooksRE" \
  --export-reviews --review-code unallocated_property --review-code suspense
```

### SlowBooks comparison

The prior selective port reviewed SlowBooks through `197271ca`. This release compares the later changes through `7cdb73e2`. It incorporates the SQLite write-lock fix for simultaneous payments from `e6c3a1fd` and adapts the off-event-loop authentication and SQLite pool changes from `1123e387` to BBRE's native bearer-token path. Concurrent native launches recheck the authenticated company listener if another process acquires the port.

Upstream Books Check inspired the dated native movement reconciliation. BBRE uses its own observation, journal and basis models. The upstream feed deduplication and classification suggestions informed explicit receipt comparison. Repeated equal bank charges remain separately inspectable. The newer upstream QuickBooks conversion, payroll, sales and invoice-to-purchase-order screens target different workflows from portfolio bookkeeping through MCP.

## Source attribution and native banking in 0.9.0

The 0.9.0 contract is `2026.11-fund-attribution.9` on schema `bb0008`. Native `context` identifies the company file, build commit and running executable. Installing this release requires no database migration.

### Confirming who funded a posted withdrawal

1. Call `outgoing_funding_assessments` with up to 100 observation IDs from one bank account. Each result identifies the source line, its effective fund components, the linked review and obligation, eligible own funds, and the state and funding digests. For a single withdrawal, `outgoing_funding_assessment` returns the same information.
2. Read `command_schemas` for `resolve_outgoing_funding_source` or `resolve_outgoing_funding_batch`. Supply transaction-specific evidence, the actual obligor and item, both fresh digests and the amount of each source component. An optional `evidence_policy_id` links a current, dated entity policy. When that policy lists observation IDs, the selected observation must be included.
3. Preview the batch using `propose`. Review the fund amounts, withdrawal-day floors, minimum later closing balances and review transitions. Commit the approved proposal and recover the saved result using its stable retry key. `transaction_family` shows the original journal, allocation revisions and effective lines for each reporting basis.

A software-limitation review qualifies when its recorded original type was `funding_source` and it still refers to this observation and obligation. The source can be an explicitly unresolved allocation placeholder. Named beneficiaries, escrow, tenant funds and other substantive restrictions retain their protections. Each supported replacement takes effect on the physical line's original date, subject to period locks. An unsupported remainder keeps the linked review open.

Availability is checked across all proposed withdrawals together. On withdrawal dates the lower bound charges that day's debits before giving credit for incoming funds. Later dated allocation changes enter the historical balance when effective. Receipts report the lowest subsequent closing balance and the withdrawal-day figures in cents. A failed member rolls back the entire batch.

### Changes drawn from SlowBooks Pro

The comparison covers upstream main through [`9bd0dd8d`](https://github.com/VonHoltenCodes/SlowBooks-Pro-2026/commit/9bd0dd8de784deffcf1730581ac2839eeb436c8e).

| Upstream change | Application to BBRE |
|---|---|
| Wider bank matching windows | Statement matching supports 30 days, 90 days, one year or all dates. The native `receipt_candidates` tool accepts either date bound or all history, with book-digest pagination ordered by date and observation ID. Repeated equal amounts remain individually visible. [Upstream change](https://github.com/VonHoltenCodes/SlowBooks-Pro-2026/commit/85cf8a305a51600572bfb1c1ffc473bda25c39de) |
| Selected bank-feed rows and partial payments | The portfolio already has typed partial classifications, evidenced applications and atomic batches. The funding batch extends these controls to multiple withdrawals on a shared account with cumulative availability checks. [Selected rows](https://github.com/VonHoltenCodes/SlowBooks-Pro-2026/commit/abba5aaa) · [Partial payments](https://github.com/VonHoltenCodes/SlowBooks-Pro-2026/commit/f5facf3c) |
| SimpleFIN connection reliability | The feed allows a configurable response timeout, defaults to 120 seconds, and distinguishes an unanswered connection from a slow response. [Timeout setting](https://github.com/VonHoltenCodes/SlowBooks-Pro-2026/commit/025226c4) · [Connection diagnostics](https://github.com/VonHoltenCodes/SlowBooks-Pro-2026/commit/bcfc62d4) |
| Missing company files | Native startup can recover a registered last selection if the selection marker is missing. An ambiguous selection or missing established file produces an error before an empty book can be created in its place. [Upstream change](https://github.com/VonHoltenCodes/SlowBooks-Pro-2026/commit/d1bd03d9976d47df8cafbbc9d945d09b43b5427e) |

A second MCP or desktop launch reads an existing company identity without taking SQLite's writer lock. Creating the first identity still takes the lock and rechecks the row. Receipt research and issuer alias reads are fetched once per result page.

The fork retains its native accrual and modified-cash reports, property and fund dimensions, transaction research and document links. Upstream's construction forms, payroll screens, printed form layout and on-screen field hints address workflows outside this release.
