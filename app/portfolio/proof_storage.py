"""Lossless storage for large SQLite proposal and audit snapshots.

Never pack SQL-queryable requests, receipts, events or review resolutions.
The original objects remain visible to every reader through the existing v1
envelope. Older plain JSON needs no conversion to be read.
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


def _pack(raw, *, level=3):
    if not _MIN_BYTES <= len(raw) <= _MAX_BYTES:
        return None
    data = b64encode(zlib.compress(raw, level=level)).decode("ascii")
    if len(data) + 128 >= len(raw):
        return None
    return {_FORMAT: data, "bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}


def _encode(value):
    if not isinstance(value, dict):
        return value
    # Preserve field order, normal JSON key conversion and exact strings.
    raw = json.dumps(value, separators=(",", ":")).encode("ascii")
    return _pack(raw) or value


def _unpack(value):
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
        return raw
    except (KeyError, TypeError, ValueError, zlib.error) as exc:
        raise ValueError("Cannot verify stored proposal proof") from exc


def _decode(value):
    if not isinstance(value, dict) or _FORMAT not in value:
        return value
    try:
        result = json.loads(_unpack(value))
        if not isinstance(result, dict):
            raise ValueError
        return result
    except (ValueError, RecursionError) as exc:
        raise ValueError("Cannot verify stored proposal proof") from exc


def pack_existing(text):
    """Pack only a plain object. Retain even the original JSON whitespace."""
    if not isinstance(text, str):
        return None
    value = json.loads(text)
    if not isinstance(value, dict):
        return None
    if _FORMAT in value:
        _decode(value)  # Never nest an envelope or carry forward a corrupt one.
        return None
    packed = _pack(text.encode(), level=6)
    return json.dumps(packed, separators=(",", ":")) if packed else None


def matches_original(text, packed):
    """Check an offline conversion byte for byte, including string escapes."""
    value = json.loads(packed)
    return isinstance(value, dict) and _unpack(value) == text.encode()


class ProposalJSON(TypeDecorator):
    """JSON envelope at rest, original dictionary for all application callers."""

    impl = JSON
    cache_ok = True

    def process_bind_param(self, value, dialect):
        return _encode(value)

    def process_result_value(self, value, dialect):
        return _decode(value)


# Exact field sets of large portfolio audit snapshots. No attachments,
# employee documents or other rows searched as JSON by audit redaction.
_AUDIT_FIELDS = (
    {"id", "request", "digest", "revisions", "preview", "committed_result"},
    {"committed_result"},
    {"status", "resolution"},
    {"status", "resolution", "resolved_event_id"},
    {
        "actor",
        "code",
        "corrects_id",
        "created_at",
        "date",
        "description",
        "id",
        "kind",
        "rationale",
        "source",
    },
    {"cash_flow", "date", "event_id", "id", "line_id", "reason"},
)


class AuditSnapshotJSON(ProposalJSON):
    """Keep every audit field while avoiding work on ordinary small rows."""

    cache_ok = True

    def process_bind_param(self, value, dialect):
        if isinstance(value, dict) and any(
            len(value) == len(fields) and value.keys() == fields
            for fields in _AUDIT_FIELDS
        ):
            return _encode(value)
        return value
