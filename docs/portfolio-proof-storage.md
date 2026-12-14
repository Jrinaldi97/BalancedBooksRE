# Portfolio reads and proof storage

## Reading a company's history

For a prepared change, use `proposal_detail` to retrieve the preview and its status. Use `request_result` to recover the immutable receipt by its original key. A manifest looks up the current reviews and latest attestations for a group of keys. An empty lookup cannot rule out work still in progress.

SQLite schema `bb0010` adds indexes for open reviews, classified transfer links and proposal request keys. The first two contain only matching rows. The migration leaves historical proposals, receipts, reviews and audit records intact.

## How a large proposal is saved

BBRE can compress new SQLite proposal previews, proposal copies of a committed result and their corresponding audit snapshots. The request, original receipt and review resolution remain in their existing representation. This change reduces future growth. Existing files keep their old history and gain the lookup indexes.

The SQLite representation is a JSON object with the fields below. BBRE's model layer decodes it before the API, audit reader or proof export sees it.

| Field | Meaning |
| --- | --- |
| `_bbre_proof_zlib_v1` | A base64 string carrying one zlib stream |
| `bytes` | Exact length of the uncompressed JSON bytes |
| `sha256` | SHA-256 of those bytes |

The encoder preserves JSON field order and escapes Unicode in the stream. Only payloads from 8 KiB through 32 MiB are eligible. Plain JSON remains when compression would increase the size. Reads enforce the length limit, require one complete stream and verify the digest before decoding. A corrupt proof raises an error. Keep a verified backup and recover the affected record from trusted history.

Use the native API or the current SQLAlchemy models to inspect full snapshots. A direct SQL reader of a compressed field must recognize the envelope. The storage digest checks the encoded content and is separate from the proposal digest, the accounting effect digest and independent verification of source evidence. Compression provides no confidentiality.

## Reporting controls

A property report considers the original property and every potentially applicable allocation through the requested date. The projection then selects the effective component for that date. A component can enter or leave the property on a later revision. Reports batch event, fund and account lookups within one read snapshot. No report cache persists between requests.

For compact review exports continue with the book digest. For proof pages use the proof digest. Start a new export if the source changed. Large manifest reads calculate the full receipt digest one result at a time.
