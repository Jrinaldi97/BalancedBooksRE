# Portfolio reads and proof storage

## Reading a company's history

Use `proposal_detail` to retrieve a preview and its status. Use `request_result` to recover the immutable receipt by its original key. A manifest looks up the current reviews and latest attestations for a group of keys. An empty lookup cannot rule out work still in progress.

SQLite revision `bb0010` indexed open reviews, classified transfers and proposal request keys. Revision `bb0011` adds lookup paths for dated ledger reads, reconciliation accounts, receipt event IDs and review IDs. It retires three indexes that duplicate integer primary keys and an unused audit username index on SQLite. The log still contains every attribution. SQLite can reuse released pages for new writes. The physical size may remain unchanged until a compact copy is made.

Revision `bb0012` replaces stock SQLite indexes inside a savepoint. A compact expression index pairs each audit action with its record number. The audit viewer can page through the timestamp index for frequent actions or look up a sparse action directly. The existing record index keeps review history in row ID order. A covering index supports review counts, and an event index stores the kind and observation array only for events that have such an array. Indexes on optional references omit null entries. Historical values and custom indexes stay in place. New SQLite JSON writes omit separator spaces. The proof format, compression threshold and SQLite page size stay the same.

The upgrade checks each original definition and leaves custom or missing indexes alone. It also skips conflicting names and indexes named by stored views or triggers. The audit viewer keeps ordinary column equality for customized collations and types. External reports using raw SQL should check their query plans, particularly for matches on missing values or filters on audit actions. Remove hard-coded index names from external queries before changing the schema.

## How a large proposal is saved

BBRE can compress SQLite proposal previews, their copies of a committed result, and selected large portfolio audit snapshots. The original requests, receipts, source events and review resolutions stay directly queryable. A normal upgrade leaves historical values in place. The SQLite representation is a JSON object with the fields below. BBRE's model layer decodes it before the API, audit reader or proof export sees it.

| Field | Meaning |
| --- | --- |
| `_bbre_proof_zlib_v1` | A base64 string carrying one zlib stream |
| `bytes` | Exact length of the uncompressed JSON bytes |
| `sha256` | SHA-256 of those bytes |

Only payloads from 8 KiB through 32 MiB are eligible. Plain JSON remains when the encoded value would consume more space. Reads enforce the length limit, require one complete stream and verify the digest before decoding. A corrupt proof raises an error. Recover the affected record from trusted history.

Use the native API or current SQLAlchemy models to inspect full snapshots. A direct SQL reader of a compressed field must recognize the envelope. The storage digest checks the encoded content and is separate from the proposal digest, accounting effect digest and independent verification of source evidence. Compression provides no confidentiality.

## Make a verified compact copy

This optional Mac maintenance command creates a **separate snapshot** of an existing BBRE SQLite company at `bb0010`, `bb0011` or `bb0012`. It never installs the result, changes the selected company or overwrites the input. The native plugin exposes only read-only storage diagnostics.

1. Save a current private backup of the company, settings, local credential and active company selection. Keep the corresponding app and plugin. Preserve any external source documents.
2. Pick a private local folder outside cloud sync. Have at least twice the logical company size free for the working snapshot and verified output, plus normal working headroom. Close writers first if you intend to replace the original later.
3. In a terminal, substitute the registered filename from `context` for `example.db`. Use `portfolio.db` for the original portfolio. Choose a new destination name on a local filesystem supporting hard links.

```sh
umask 077
private_dir="$(mktemp -d "$HOME/Library/Application Support/BBRE-copy.XXXXXXXX")" || exit 1
"$HOME/Applications/BalancedBooksRE.app/Contents/MacOS/BalancedBooksRE" \
  --company-file example.db \
  --compact-company-copy "$private_dir/verified.db"
```

The command uses a read transaction and SQLite's backup API. Committed pages in a write-ahead log are included. SQLite can manage shared-memory files during a read. Never discard the original database's journal or sidecars. A writer committing after the snapshot starts will have newer work in the original only.

The working copy can pack plain `re_proposals.preview` and `re_proposals.committed_result` values. It can also pack `audit_log.new_values` for proposals, reviews, events and cash classifications. It preserves original JSON bytes, including whitespace and escapes. Existing envelopes are never nested. The command builds a standalone file with `VACUUM INTO`, checks integrity and foreign keys, compares the schema and all table rows, and accepts only exact lossless conversions. It publishes with owner-only access after these checks. An existing destination or associated SQLite sidecar blocks publication.

The JSON result reports both sizes, the number of packed values, tables and rows verified, and integrity results. Space savings depend on the available proof data and unused pages. The copy and backup require additional disk space until you decide which files to keep.

**Do not register the snapshot as another independent company.** It inherits the same accounting history, company session identity and credential hashes. For a replacement, stop every writer, confirm there have been no intervening commits, retain the original and its recovery material, and use the same company filename, settings and credential. Reconnect to the intended company and compare the company identity, review count, journal totals and source-linked balances before resuming. Never place an older backup over newer work.

## Reporting controls

A property report considers the original property and every potentially applicable allocation through the requested date. The projection then selects the effective component for that date. A component can enter or leave the property on a later revision. Reports batch event, fund and account lookups within one read snapshot. No report cache persists between requests.

Continue review exports with the book digest. Continue proof pages with the proof digest. Start a new export if the source changed. Large manifest reads calculate the full receipt digest one result at a time.
