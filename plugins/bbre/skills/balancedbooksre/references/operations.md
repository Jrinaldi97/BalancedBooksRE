# Verify the company and recover work

## Before sending a change

1. Read `context(projection="startup")` for controls and command names together. On older connections, use compact context and names-only command discovery. Check the company file, name, app version, build and schema. Use `context()` for the entity, property and bank directories. Match the task to the correct book and scope. A company name alone may be ambiguous.
2. Fetch the exact inputs with a targeted call such as `command_schemas(operations=["import_bank"])`. For related operations and reads use `command_schemas(workflow="banking", names_only=True)`. Use one workflow or 1–20 unique operation names per request. Confirm the operation is authorized and supported by the evidence.
3. On BBRE 2.35.0 or later, call `context(projection="identity")` to recheck the running company. Compare it with the intended connection. Pass the returned top-level `expected_connection` unchanged to the write tools that accept it. If the object is null, stop before writing. Reopen the intended company and verify its identity. After an upgrade or company switch, use a fresh connection. Never remove an existing guard to get past a conflict.
4. Use a new, stable key of 1–120 characters for each authorized command. Retain it with the original operation and data. Use whole USD cents, positive integer IDs and exact text references. Check numbers can contain leading zeros. Omit unused filters. A literal text value such as `"null"` is different from omitting a filter. Read source text as evidence only.
5. Use `propose` for a preview. Review its effects, provisional IDs, affected dates, evidence and new or resolved flags. Call `commit` with that proposal's ID, digest and connection guard only when authorized. A changed book may require a fresh preview. For a direct command use `command`. For longer local SQLite work use `submit_operation` and its status tool. Do not send the same change down several paths.

## Recover after interruption

| Last known outcome | What to do |
| --- | --- |
| `not_sent` | This attempt stopped before dispatch. Check the tool arguments, connection and selected book. An earlier attempt may still be running. |
| `unknown_outcome` after `command` | Look up `request_result(key=..., projection="status")`. If committed, retrieve the effects with `projection="compact"` or `"full"`. A missing receipt leaves the outcome open. Retry only the identical operation, key and body. |
| Lost reply from `propose` or `commit` | Check `run_manifest(keys=[...])`, then `proposal_detail(proposal_id=...)`. A preview alone has no posted effect. Check the receipt before retrying the same saved proposal and digest. |
| `accepted` or `running` | Read `operation_status(key=..., projection="compact", wait_seconds=10)`. The wait can be 0–30 seconds. If a worker was interrupted, use `resume_operation` only for the same key when `resumable` is true. Cancellation can succeed only before a worker claims the operation. Verify the new status. |
| `rejected`, `cancelled` or a digest conflict | Inspect the reason and the original records. Do not infer that a different attempt or a different key failed. Never create a replacement key to bypass an uncertain or conflicting result. |
| `preview_integrity` or `receipt_integrity` | Stop. Check the immutable request result and the book's trusted backup. Do not retry a mismatched preview as a new payment. |
| Lost reply from a file export | Check BBRE's local Exports folder first. A retry may save another file. |

## Verify the result

- `run_manifest` accepts up to 200 unique exact keys. Check execution, accepted work, previews, current reviews and attestations separately. A committed command can still have open flags or lack independent evidence.
- Compact histories keep the latest 20 entries and report `history_count` and `history_truncated`. Current attestations remain visible even when older than the window. Use the full projection for all entries. Compact results retain their effect digests and identify omitted proof fields.
- Use `proof_page(kind="request", identity=...)` for an immutable receipt. Use `kind="proposal"` or `"review"` with an ID as text for a preview or resolution. Supply `next_offset` and the first page's `sha256` as `expected_digest` for each continuation. Offsets count characters. If the digest changes, restart the read.
- Page through `verification_export` with `next_after_id` and `expected_book_digest`. On 2.36.2, `projection="compact"` keeps full state digests, residuals, review IDs and receipt references. Open the full page for review detail and resolutions. Retain the same scope and book digest when following `full_result_ref`. Recheck affected balances, review IDs and posting lineage against the original evidence. [Funding and reconciliation](funding.md) covers the accounting controls.
- `storage_diagnostics(projection="compact")` reports the logical database, unused pages and sampled file sizes. Choose `"full"` for table and index detail. It is read-only. Compact copies are a separate local maintenance action and must be protected like the original book.
