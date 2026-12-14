"""Lossless SQLite storage for new, large portfolio proposal snapshots.

Keep requests, immutable receipts, transfer links and review resolutions
queryable as their original JSON/text. Only proof copies with no SQL path
readers use this representation. Older rows need no conversion.
"""

from base64 import b64decode, b64encode
import hashlib
import json
import zlib

from sqlalchemy import JSON
from sqlalchemy.types import TypeDecorator

_FORMAT = "_bbre_proof_zlib_v1"
_MIN_BYTES = 8192
_MAX_BYTES = 32 * 1024 * 1024


def _encode(value):
    if not isinstance(value, dict):
        return value
    # Preserve field order, normal JSON key conversion and exact strings.
    raw = json.dumps(value, separators=(",", ":")).encode("ascii")
    if not _MIN_BYTES <= len(raw) <= _MAX_BYTES:
        return value
    data = b64encode(zlib.compress(raw, level=3)).decode("ascii")
    if len(data) + 128 >= len(raw):
        return value
    return {_FORMAT: data, "bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}


def _decode(value):
    if not isinstance(value, dict) or _FORMAT not in value:
        return value
    try:
        size, data = value["bytes"], value[_FORMAT]
        if (
            len(value) != 3
            or type(size) is not int
            or not _MIN_BYTES <= size <= _MAX_BYTES
            or not isinstance(data, str)
            or len(data) > size
        ):
            raise ValueError
        reader = zlib.decompressobj()
        raw = reader.decompress(b64decode(data, validate=True), size + 1)
        if (
            not reader.eof
            or reader.unconsumed_tail
            or reader.unused_data
            or len(raw) != size
            or hashlib.sha256(raw).hexdigest() != value["sha256"]
        ):
            raise ValueError
        result = json.loads(raw)
        if not isinstance(result, dict):
            raise ValueError
        return result
    except (KeyError, TypeError, ValueError, zlib.error) as exc:
        raise ValueError("Cannot verify stored proposal proof") from exc


class ProposalJSON(TypeDecorator):
    """JSON envelope at rest, original dictionary for all application callers."""

    impl = JSON
    cache_ok = True

    def process_bind_param(self, value, dialect):
        return _encode(value)

    def process_result_value(self, value, dialect):
        return _decode(value)


class AuditSnapshotJSON(ProposalJSON):
    """Only the proposal's INSERT and committed-result UPDATE snapshots.

    Every audit row and field is retained, including the original text
    serialization produced by the audit hook. Ordinary audit inserts are
    passed through without an extra serialization step.
    """

    cache_ok = True

    def process_bind_param(self, value, dialect):
        if isinstance(value, dict) and (
            value.keys()
            == {"id", "request", "digest", "revisions", "preview", "committed_result"}
            or value.keys() == {"committed_result"}
        ):
            return _encode(value)
        return value
