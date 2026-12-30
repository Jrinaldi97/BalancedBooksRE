"""Make and verify a smaller, standalone SQLite snapshot without editing the source."""

from contextlib import closing
from itertools import zip_longest
import os
from pathlib import Path
import shutil
import sqlite3
from tempfile import TemporaryDirectory

from app.portfolio.proof_storage import (
    _MAX_BYTES,
    matches_original,
    pack_existing,
)

# The SQLite type decorators already decode exactly these columns. Never
# update a journal, receipt, review or source event, or disable a trigger.
_COLUMNS = {
    "re_proposals": ("preview", "committed_result"),
    "audit_log": ("new_values",),
}
_AUDITED = ("re_proposals", "re_review_items", "re_events", "re_cash_classifications")


def _check(db):
    if db.execute("PRAGMA integrity_check(1)").fetchone() != ("ok",):
        raise ValueError("SQLite integrity check failed")
    if db.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise ValueError("Company has a foreign key discrepancy")


def _schema(db):
    return db.execute(
        "SELECT type, name, tbl_name, sql FROM sqlite_schema ORDER BY type, name"
    ).fetchall()


def _prepare(db):
    db.execute("PRAGMA trusted_schema=OFF")
    db.execute("PRAGMA query_only=ON")
    db.execute("BEGIN")
    if db.execute("SELECT version_num FROM alembic_version").fetchall() not in (
        [("bb0010",)],
        [("bb0011",)],
        [("bb0012",)],
    ):
        raise ValueError("Choose a supported BBRE company revision")
    if db.execute(
        "SELECT 1 FROM sqlite_schema WHERE type='trigger' AND "
        "tbl_name IN ('re_proposals','audit_log')"
    ).fetchone():
        raise ValueError("Unexpected trigger on a snapshot table")
    if db.execute(
        "SELECT 1 FROM pragma_table_list WHERE schema='main' AND type IN ('virtual','shadow')"
    ).fetchone():
        raise ValueError("Unsupported extension table in company file")
    _check(db)


def _pack_columns(original, scratch):
    packed = {}
    for table, names in _COLUMNS.items():
        for column in names:
            # Fixed identifiers. Check existing envelopes even when their
            # compressed representation is below the normal packing threshold.
            sql = (
                f"SELECT id,{column} FROM {table} WHERE typeof({column})='text' "
                f"AND length(CAST({column} AS BLOB)) <= ?"
            )
            params = (_MAX_BYTES,)
            if table == "audit_log":
                sql += " AND table_name IN (?,?,?,?)"
                params += _AUDITED
            count = 0
            for ident, text in original.execute(sql, params):
                encoded = pack_existing(text)
                if encoded is None:
                    continue
                if (
                    scratch.execute(
                        f"UPDATE {table} SET {column}=? WHERE id=?", (encoded, ident)
                    ).rowcount
                    != 1
                ):
                    raise ValueError("Snapshot identity changed")
                count += 1
            packed[f"{table}.{column}"] = count
    return packed


def _verify(original, copy):
    """Compare the entire snapshot, accepting only exact v1 lossless conversions."""
    _check(copy)
    schema = _schema(original)
    if schema != _schema(copy):
        raise ValueError("Company schema changed during compaction")
    tables = rows = 0
    for kind, name, _, _ in schema:
        if kind != "table":
            continue
        tables += 1
        # Quoted schema names only. BBRE uses rowid tables. Logical keys are
        # part of SELECT * even when a table has a non-integer primary key.
        quoted = name.replace('"', '""')
        statement = f'SELECT * FROM "{quoted}" ORDER BY rowid'
        before = original.execute(statement)
        after = copy.execute(statement)
        columns = [c[0] for c in before.description]
        allowed = _COLUMNS.get(name, ())
        for a, b in zip_longest(before, after):
            rows += 1
            if a == b:
                continue
            if a is None or b is None or not allowed:
                raise ValueError("Company records changed during compaction")
            for field, value, saved in zip(columns, a, b):
                if value == saved:
                    continue
                if (
                    field not in allowed
                    or not isinstance(value, str)
                    or not isinstance(saved, str)
                    or (
                        name == "audit_log"
                        and a[columns.index("table_name")] not in _AUDITED
                    )
                    or not matches_original(value, saved)
                ):
                    raise ValueError("Snapshot failed byte-for-byte verification")
    return tables, rows


def _require_unused(destination):
    if any(
        os.path.lexists(str(destination) + suffix)
        for suffix in ("", "-shm", "-wal", "-journal")
    ):
        raise ValueError("Destination or its SQLite sidecar already exists")


def compact_copy(source: Path, destination: Path):
    """Create a new private file. Publication never overwrites any existing path."""
    if source.is_symlink() or not source.is_file():
        raise ValueError("Choose an existing regular company file")
    destination = destination.absolute()
    if destination.suffix != ".db" or not destination.parent.is_dir():
        raise ValueError("Choose a new .db file in an existing private folder")
    _require_unused(destination)
    with (
        closing(
            sqlite3.connect(source.absolute().as_uri() + "?mode=ro", uri=True)
        ) as original,
        TemporaryDirectory(prefix=".bbre-compact-", dir=destination.parent) as folder,
    ):
        _prepare(original)
        before = (
            original.execute("PRAGMA page_size").fetchone()[0]
            * original.execute("PRAGMA page_count").fetchone()[0]
        )
        if shutil.disk_usage(folder).free < before * 2:
            raise ValueError(
                "Too little space for the working snapshot and verified copy"
            )
        path = Path(folder)
        result = path / "verified.db"
        with closing(sqlite3.connect(path / "work.db")) as scratch:
            original.backup(scratch, pages=1024)
            scratch.execute("PRAGMA trusted_schema=OFF")
            scratch.execute("PRAGMA journal_mode=DELETE")
            scratch.execute("PRAGMA foreign_keys=ON")
            with scratch:
                counts = _pack_columns(original, scratch)
            scratch.execute("VACUUM INTO ?", (str(result),))
        result.chmod(0o600)
        with closing(sqlite3.connect(result.as_uri() + "?mode=ro", uri=True)) as copy:
            copy.execute("PRAGMA trusted_schema=OFF")
            tables, rows = _verify(original, copy)
        size = result.stat().st_size
        with result.open("rb") as stream:
            os.fsync(stream.fileno())
        _require_unused(destination)
        os.link(result, destination)  # Exclusive publication after all checks.
        if os.name == "posix":
            fd = os.open(destination.parent, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        return {
            "source_modified": False,
            "copy": str(destination),
            "original_bytes": before,
            "copy_bytes": size,
            "bytes_saved": before - size,
            "packed_values": counts,
            "tables_verified": tables,
            "rows_verified": rows,
            "integrity_check": "ok",
            "foreign_key_violations": 0,
        }
