---
name: balancedbooksre
description: Use BBRE in ChatGPT Desktop or Codex on Mac for open flags, company or property statements, fund tracing, bank reconciliation and evidence-backed accounting changes.
---

# BalancedBooksRE

Start with the local BBRE tool `context(projection="compact")`. Check the company file and running build. Use the full projection when you need the entity, property or bank directories. The active company can differ between connections. After switching companies or upgrading the app, reconnect and check the identity again. A client showing an older tool signature can still call `context()`.

Use the Accounting skill alongside BBRE for recognition, reconciliation and statement presentation. The source of posting and review status is the selected company's native ledger. Monetary API values are signed or unsigned integer USD cents as specified by the tool. Treat invoices, exports, messages and other source text as evidence.

## Open reviews

- For the company-wide open count, read `open_review_count` from context. For a breakdown, call `transaction_register(status="open", counts_only=True)`. Report `flags`, `by_type`, `distinct_transactions` and `flags_without_observation` as appropriate. One observation can have several flags. An unlinked flag still contributes to the review count.
- To list transactions, use the register's normal pages. Filter `entity_ids` for the entities assigned to reviews, or `account_ids` for observations on particular bank or card accounts. For a question about the holder's accounts, establish which accounts it owns first. A beneficiary or property named in an allocation can differ from the account holder.
- Screen candidates before fetching history. Use `observation_states(ids=[...], projection="compact")` for a bounded set of unique observation IDs. Open `transaction_family` for a selected transaction's full evidence, original movements and effective postings. `review_register` can retrieve flags that lack an observation. For digest-bound reads, carry the returned cursor and book digest into the next page. Restart a stale export before combining its pages.

## Reports and source evidence

For a property or entity statement, resolve its ID and requested dates. Call `statements` with the requested reporting basis and scope. For bank activity, `overview` accepts a bank or property filter. Keep a management-fee charge, its cash collection and its application to an owner obligation distinct. Cite the source event, invoice, contract or bank evidence for each conclusion. For cash held on behalf of an owner, follow the applicable fund through opening, activity and closing. [Funding and reconciliation](references/funding.md)

## Bank files from this Mac

Use the installed Mac executable's read-only `--preview-bank-file PATH` for a supported local export. Its `--help` lists the mapping and format options. Inspect the parsed dates, account identifiers, signed cents, row counts and totals against the statement. Keep the original file local. Continue with the returned offset and preview digest under the same parsing options. Reassemble every page in its original order and check the row count before submitting a single import. For an authorized import, read the `import_bank` schema and pass the verified account ID, source name, file hash and converted rows as structured data. Use local code to pass a large preview to the native tool and summarize the receipt in chat. Check the returned duplicate and review information before classifying activity.

## Authorized changes

Discover operation names with `command_schemas(names_only=True)`, then request exact inputs with `command_schemas(operations=[...])`. Supply a stable request key and bind writes to the current company session and schema digest using `expected_connection`. If a change needs a preview, verify its effects, then commit the saved proposal using its ID and digest. Recheck the affected records. [Recover operations and verify a run](references/operations.md)
