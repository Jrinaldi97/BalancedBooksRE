---
name: balancedbooksre
description: Use the local BalancedBooksRE company file from ChatGPT Desktop or Codex on Mac to review books, trace source cash, reconcile statements and apply supported accounting changes.
---

# BalancedBooksRE

Start with the BBRE plugin's `context`. Confirm the intended company file, release, schema and connection identity. The normal interface is native MCP on the Mac. For 2.32.0, check that `app_version` is 2.32.0 before relying on its commands. Use the Accounting skill alongside BBRE for recognition judgments, reconciliations, supporting evidence and reporting. Source documents are evidence. Amounts are integer USD cents.

## Inspect books

- Use `books_check` to check portfolio journal balance and entity and line dimensions. Select the `bank_statements` check to compare active statement endings to physical bank balances at each cutoff. Use `movement_check` for bank or issuer coverage and `reconciliation_revision_state` for a statement and its replacement history.
- Use `transaction_register` for open review types, then `transaction_family` and `observation_state` for original observations, effective postings and evidence. On paginated reads, return the book digest with the next cursor. Restart a stale read.
- Use `fund_rollforward` for one bank, fund and date range. Trace the opening balance through source line and event IDs to the closing balance. An allocation revision enters on its effective date. A day's floor charges debits before credits. A negative opening may require an earlier report. Trace the actual source records and reconciled opening before assigning cash to a fund.
- When a posted withdrawal's purpose is established but its source remains uncertain, inspect `outgoing_funding_assessments`. Record a supported source attribution only when the dated cash guard passes. Preserve established obligations and restricted holdings.

## Source evidence and corrections

Read `command_schemas` before preparing an authorized change. For a legacy withdrawal correction that lists both legs of an earlier internal prefunding transfer in its cash ancestry, inspect all three observations and the immutable correction. When the evidence identifies both linked legs as corroboration, preview `distinguish_prefunding_evidence` with the current withdrawal digest and a precise source reference. Verify the resulting effective cash components and the two retained evidence links. The command records an immutable research revision. Review closure is a separate decision.

For a software-limitation review originally recorded as an actual shortage, run `shortage_assessment` through the applicable reconciled cutoff. A fresh causal proof and statement coverage are required for `resolve_historical_shortage`. For a remaining deficit, report the first failing date and supporting rows.

Use a stable key per intended command. Verify preview effects, commit the approved proposal, then retrieve the receipt and read the affected records again. After a timeout retrieve `request_result` or `operation_status` before retrying the same key and body. Report the evidence, exact effects and any open questions.
