"""Offline proof packing must not change a single accounting or audit value."""

from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import stat
import sys

import pytest

import balancedbooks_launcher
from app.portfolio import compact_copy as maintenance
from app.portfolio.proof_storage import (
    AuditSnapshotJSON,
    ProposalJSON,
    matches_original,
    pack_existing,
)


def _company(file):
    db = sqlite3.connect(file)
    db.executescript("""
        CREATE TABLE alembic_version(version_num TEXT PRIMARY KEY);
        INSERT INTO alembic_version VALUES ('bb0010');
        CREATE TABLE re_proposals(id INTEGER PRIMARY KEY, request JSON,
            digest TEXT, preview JSON, committed_result JSON);
        CREATE INDEX ix_key ON re_proposals(json_extract(request, '$.key'));
        CREATE TABLE audit_log(id INTEGER PRIMARY KEY, table_name TEXT, old_values JSON, new_values JSON);
        CREATE TABLE re_requests(key TEXT PRIMARY KEY, result JSON);
        CREATE TRIGGER guard BEFORE UPDATE ON re_requests
          BEGIN SELECT RAISE(ABORT,'immutable'); END;
        CREATE TABLE journal(id INTEGER PRIMARY KEY, debit INTEGER, payload BLOB);
        INSERT INTO journal VALUES(7,9007199254740993,x'00FF07');
        CREATE TABLE detail(id INTEGER PRIMARY KEY, journal_id INTEGER REFERENCES journal(id));
        INSERT INTO detail VALUES(1,7);
        """)
    data = {"nested": [True, None, {"source": "🏠 façade\n\t\\" * 2600}]}
    text = json.dumps(data, ensure_ascii=False, indent=4)
    envelope = pack_existing(text)
    db.execute(
        "INSERT INTO re_proposals VALUES(1,?,?,?,?)",
        (json.dumps({"key": "same-key", "input": data}), "digest", text, text),
    )
    db.execute(
        "INSERT INTO re_proposals VALUES(5,?,?,?,?)",
        ('{"key":"prior"}', "earlier-digest", envelope, None),
    )
    db.execute("INSERT INTO re_requests VALUES('same-key',?)", (text,))
    db.executemany(
        "INSERT INTO audit_log VALUES(?,?,?,?)",
        [(1, "re_review_items", text, text), (3, "attachments", text, text)],
    )
    db.commit()
    db.close()
    return text


def _row(db, sql):
    return db.execute(sql).fetchone()[0]


def test_exact_private_snapshot_is_repeatable_and_the_ledger_is_still_sealed(tmp_path):
    source = tmp_path / "original.db"
    target = tmp_path / "copy.db"
    text = _company(source)
    original = source.read_bytes()
    info = maintenance.compact_copy(source, target)
    assert source.read_bytes() == original
    assert info["bytes_saved"] == len(original) - target.stat().st_size > 0
    assert info["rows_verified"] == 8
    assert info["tables_verified"] == 6
    assert list(info["packed_values"].values()) == [1, 1, 1]
    assert info["source_modified"] is False
    assert not list(tmp_path.glob("copy.db-*"))
    if os.name == "posix":
        assert stat.S_IMODE(target.stat().st_mode) == 0o600
    with closing(sqlite3.connect(target)) as db:
        for column in ("preview", "committed_result"):
            packed = _row(db, f"SELECT {column} FROM re_proposals WHERE id=1")
            assert matches_original(text, packed)
            assert not matches_original(text + " ", packed)
            assert ProposalJSON().process_result_value(
                json.loads(packed), None
            ) == json.loads(text)
        assert _row(db, "SELECT preview FROM re_proposals WHERE id=5") == pack_existing(
            text
        )
        assert _row(db, "SELECT result FROM re_requests") == text
        assert (
            _row(
                db,
                "SELECT id FROM re_proposals WHERE json_extract(request,'$.key')='same-key'",
            )
            == 1
        )
        assert _row(db, "SELECT old_values FROM audit_log WHERE id=1") == text
        assert _row(db, "SELECT new_values FROM audit_log WHERE id=3") == text
        assert matches_original(
            text, _row(db, "SELECT new_values FROM audit_log WHERE id=1")
        )
        assert db.execute("SELECT * FROM journal").fetchone() == (
            7,
            9007199254740993,
            b"\x00\xff\x07",
        )
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            db.execute("UPDATE re_requests SET result='{}'")
    again = maintenance.compact_copy(target, tmp_path / "second.db")
    assert sum(again["packed_values"].values()) == 0


def test_active_wal_is_included_and_concurrent_commit_is_not_mixed(
    tmp_path, monkeypatch
):
    source, target = tmp_path / "original.db", tmp_path / "copy.db"
    _company(source)
    original_pack = maintenance._pack_columns
    with closing(sqlite3.connect(source)) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("INSERT INTO journal VALUES(8,2,NULL)")
        writer.commit()
        assert Path(str(source) + "-wal").stat().st_size > 0

        def concurrent(original, scratch):
            writer.execute("INSERT INTO journal VALUES(9,4,NULL)")
            writer.commit()
            return original_pack(original, scratch)

        monkeypatch.setattr(maintenance, "_pack_columns", concurrent)
        maintenance.compact_copy(source, target)
        assert _row(writer, "SELECT count(*) FROM journal") == 3
        with closing(sqlite3.connect(target)) as copy:
            assert copy.execute("SELECT id FROM journal ORDER BY id").fetchall() == [
                (7,),
                (8,),
            ]


@pytest.mark.parametrize("suffix", ["", "-wal", "-shm", "-journal"])
def test_never_overwrites_existing_data_or_sidecars(tmp_path, suffix):
    source, target = tmp_path / "original.db", tmp_path / "new.db"
    _company(source)
    conflict = Path(str(target) + suffix)
    conflict.write_bytes(b"prior")
    with pytest.raises(ValueError, match="already exists"):
        maintenance.compact_copy(source, target)
    assert conflict.read_bytes() == b"prior"
    with pytest.raises(ValueError, match="already exists"):
        maintenance.compact_copy(source, source)


@pytest.mark.parametrize(
    "problem",
    ["schema", "foreign_key", "tamper", "trigger", "proof", "late_sidecar", "no_space"],
)
def test_refuse_unverified_copy_and_cleanup(tmp_path, monkeypatch, problem):
    source, target = tmp_path / "original.db", tmp_path / "new.db"
    _company(source)
    with closing(sqlite3.connect(source)) as db:
        if problem == "schema":
            db.execute("UPDATE alembic_version SET version_num='future'")
        if problem == "foreign_key":
            db.execute("INSERT INTO detail VALUES(2,999)")
        if problem == "trigger":
            db.execute(
                "CREATE TRIGGER extra AFTER UPDATE ON audit_log BEGIN DELETE FROM journal; END"
            )
        if problem == "proof":
            db.execute(
                """UPDATE re_proposals SET preview='{"_bbre_proof_zlib_v1":"broken"}'"""
            )
        db.commit()
    original = source.read_bytes()
    pack = maintenance._pack_columns

    def altered(original, scratch):
        result = pack(original, scratch)
        if problem == "tamper":
            scratch.execute("UPDATE journal SET debit=0")
        if problem == "late_sidecar":
            Path(str(target) + "-wal").write_bytes(b"later")
        return result

    monkeypatch.setattr(maintenance, "_pack_columns", altered)
    if problem == "no_space":
        from types import SimpleNamespace

        monkeypatch.setattr(
            maintenance.shutil, "disk_usage", lambda path: SimpleNamespace(free=0)
        )
    with pytest.raises(ValueError):
        maintenance.compact_copy(source, target)
    assert source.read_bytes() == original and not target.exists()
    assert not list(tmp_path.glob(".bbre-compact-*"))


def test_new_large_audit_values_use_the_existing_format_and_preserve_text():
    codec = AuditSnapshotJSON()
    review = {
        "status": "resolved",
        "resolution": "Evidence 🏠" * 6000,
        "resolved_event_id": 33,
    }
    packed = codec.process_bind_param(review, None)
    assert "_bbre_proof_zlib_v1" in packed
    assert codec.process_result_value(packed, None) == review
    other = {"employee_id": 54, "description": review["resolution"]}
    assert codec.process_bind_param(other, None) is other


def test_cli_requires_an_explicit_company_and_never_initializes_one(
    tmp_path, monkeypatch, capsys
):
    source = tmp_path / "portfolio.db"
    target = tmp_path / "new.db"
    args = ["app", "--data-dir", str(tmp_path), "--compact-company-copy", str(target)]
    monkeypatch.setattr(sys, "argv", args)
    with pytest.raises(SystemExit):
        balancedbooks_launcher.main()
    args.extend(["--company-file", "portfolio.db"])
    with pytest.raises(SystemExit):
        balancedbooks_launcher.main()
    assert not source.exists() and not target.exists()
    _company(source)
    assert balancedbooks_launcher.main() == 0
    assert json.loads(capsys.readouterr().out)["copy"] == str(target)
    assert set(tmp_path.iterdir()) == {target, source}
