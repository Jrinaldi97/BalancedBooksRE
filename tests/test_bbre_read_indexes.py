"""SQLite release migration and mixed historical/new storage acceptance."""

from datetime import datetime
import json

import pytest
from sqlalchemy import create_engine, event

from app import database
from app.models.audit import AuditLog
from app.portfolio import models
from migrations.versions import bb0012_bounded_reads as migration


@pytest.fixture
def migrated(db_session, monkeypatch):
    connection = db_session.connection()
    monkeypatch.setattr(migration.op, "get_bind", lambda: connection)
    for old, _ in migration._REPLACEMENTS:
        if migration._definition(connection, old[0]) is None:
            connection.exec_driver_sql(migration._sql(old))
    migration.upgrade()
    return connection


def test_read_indexes_round_trip_without_rewriting_records(migrated):
    conn = migrated
    conn.exec_driver_sql(
        "INSERT INTO audit_log(table_name,record_id,action,username,new_values) "
        """VALUES ('docs',7,'INSERT','operator','{"a": 1}')"""
    )
    conn.exec_driver_sql(
        "INSERT INTO re_events(code,kind,date,description,rationale,actor,source) "
        """VALUES ('example','sample','2026-01-01','Example','Test','Test','{"observation_ids": [1, 2]}')"""
    )

    def sample():
        return [
            conn.exec_driver_sql(f"SELECT * FROM {table} ORDER BY id").all()
            for table in ("audit_log", "re_events")
        ]

    original = sample()
    for func, expected in [
        (migration.upgrade, 1),
        (migration.downgrade, 0),
        (migration.upgrade, 1),
    ]:
        func()
        func()
        for pair in migration._REPLACEMENTS:
            active, inactive = pair[expected], pair[1 - expected]
            assert migration._definition(conn, active[0]) == migration._sql(active)
            assert migration._definition(conn, inactive[0]) is None
        assert sample() == original
        assert conn.exec_driver_sql("PRAGMA integrity_check").scalar() == "ok"


def test_read_indexes_preserve_custom_lookups(migrated):
    conn = migrated
    migration.downgrade()
    conn.exec_driver_sql("DROP INDEX ix_re_review_items_observation_id")
    custom = "CREATE INDEX ix_re_review_items_observation_id ON re_review_items(status)"
    conn.exec_driver_sql(custom)
    other = "CREATE INDEX ix_re_event_arrays ON re_events(code)"
    conn.exec_driver_sql(other)
    conn.exec_driver_sql("DROP INDEX ix_audit_log_timestamp")
    for apply in [migration.upgrade, migration.downgrade]:
        apply()
        assert (
            migration._definition(conn, "ix_re_review_items_observation_id") == custom
        )
        assert migration._definition(conn, "ix_re_event_arrays") == other
        assert migration._definition(conn, "ix_re_events_source_observations_kind")
        assert migration._definition(conn, "ix_audit_log_action")
        assert migration._definition(conn, "ix_re_review_register") is None


@pytest.mark.parametrize(
    "occupied",
    [
        "CREATE INDEX IX_RE_EVENT_ARRAYS ON re_events(code)",
        "CREATE TABLE ix_re_event_arrays(id INTEGER)",
        "CREATE VIEW Ix_Re_Event_Arrays AS SELECT id FROM re_events",
    ],
)
def test_nonstock_names_are_reserved_in_both_directions(migrated, occupied):
    migration.downgrade()
    old, new = migration._REPLACEMENTS[2]
    migrated.exec_driver_sql(occupied)
    for apply in (migration.upgrade, migration.downgrade):
        apply()
        assert migration._definition(migrated, new[0]) == occupied
        assert migration._definition(migrated, old[0]) == migration._sql(old)


@pytest.mark.parametrize("forward", [True, False])
@pytest.mark.parametrize("dependent", ["view", "trigger"])
def test_locally_pinned_indexes_keep_working(migrated, forward, dependent):
    if forward:
        migration.downgrade()
    original, target = migration._REPLACEMENTS[0]
    if not forward:
        original, target = target, original
    read = f'SELECT id FROM audit_log INDEXED BY "{original[0].upper()}"'
    if dependent == "view":
        migrated.exec_driver_sql(f"CREATE VIEW custom_history AS {read}")
    else:
        migrated.exec_driver_sql(
            f"CREATE TRIGGER custom_check AFTER INSERT ON audit_log BEGIN {read}; END"
        )
    (migration.upgrade if forward else migration.downgrade)()
    assert migration._definition(migrated, original[0]) == migration._sql(original)
    assert migration._definition(migrated, target[0]) is None
    migrated.exec_driver_sql(
        "INSERT INTO audit_log(table_name,record_id,action) VALUES ('docs',7,'INSERT')"
    )
    if dependent == "view":
        assert migrated.exec_driver_sql("SELECT id FROM custom_history").first()


@pytest.mark.parametrize(
    "declaration,stored,match",
    [
        ("VARCHAR(10) COLLATE NOCASE", "insert", "InSeRt"),
        ("TEXT COLLATE RTRIM", "DELETE  ", "DELETE"),
        ("NUMERIC", "1", "01"),
    ],
)
def test_nonstandard_audit_actions_keep_column_equality(
    declaration, stored, match, monkeypatch
):
    from sqlalchemy.orm import Session
    from app.routes.audit import _filter_action

    engine = create_engine("sqlite://")
    old, new = migration._REPLACEMENTS[0]
    try:
        with Session(engine) as db:
            conn = db.connection()
            monkeypatch.setattr(migration.op, "get_bind", lambda: conn)
            conn.exec_driver_sql(
                f"CREATE TABLE audit_log(id INTEGER PRIMARY KEY, action {declaration}, "
                "timestamp TEXT, record_id INTEGER)"
            )
            conn.exec_driver_sql(migration._sql(old))
            conn.exec_driver_sql(
                "CREATE INDEX ix_audit_log_timestamp ON audit_log (timestamp)"
            )
            conn.exec_driver_sql("INSERT INTO audit_log(action) VALUES (?)", (stored,))
            migration.upgrade()
            assert migration._definition(conn, old[0]) == migration._sql(old)
            assert migration._definition(conn, new[0]) is None
            # Even a manually installed expression index must not narrow equality.
            for add_index in (False, True):
                if add_index:
                    conn.exec_driver_sql(migration._sql(new))
                query = _filter_action(db, db.query(AuditLog.id), match)
                assert query.all() == [(1,)]
    finally:
        engine.dispose()


def test_failed_replacement_does_not_leave_a_half_migrated_schema(
    migrated, monkeypatch
):
    migration.downgrade()
    before = migrated.exec_driver_sql(
        "SELECT name,sql FROM sqlite_schema WHERE type='index' ORDER BY name"
    ).all()
    actual = migration._install

    def fail(conn, old, new):
        actual(conn, old, new)
        if new[0] == "ix_re_review_register":
            raise RuntimeError("interrupted")

    monkeypatch.setattr(migration, "_install", fail)
    with pytest.raises(RuntimeError, match="interrupted"):
        migration.upgrade()
    assert (
        before
        == migrated.exec_driver_sql(
            "SELECT name,sql FROM sqlite_schema WHERE type='index' ORDER BY name"
        ).all()
    )


@pytest.mark.parametrize("action", ["INSERT", "UPDATE", "DELETE", "EXPORT", "X' OR 1"])
def test_audit_pages_keep_ties_filters_and_redaction(
    client, db_session, migrated, action
):
    for i in range(5):
        for label in ("INSERT", "UPDATE", "DELETE", "EXPORT", "X' OR 1"):
            db_session.add(
                AuditLog(
                    table_name="api_tokens",
                    action=label,
                    record_id=i + 1,
                    new_values={"token_hash": "must-stay-private"},
                    timestamp=datetime(2026, 1, 10),
                )
            )
    db_session.commit()
    observed = []

    def capture(_conn, _cursor, sql, parameters, *_other):
        if "FROM audit_log" in sql and "ORDER BY" in sql:
            observed.append((sql, parameters))

    event.listen(migrated.engine, "before_cursor_execute", capture)
    try:
        page = client.get(
            "/api/audit",
            params={
                "action": action,
                "offset": 1,
                "limit": 2,
                "start_date": "2026-01-10",
                "end_date": "2026-01-10",
            },
        )
    finally:
        event.remove(migrated.engine, "before_cursor_execute", capture)
    assert page.status_code == 200 and "must-stay-private" not in page.text
    assert [(r["action"], r["record_id"]) for r in page.json()] == [
        (action, 4),
        (action, 3),
    ]
    assert len(observed) == 1
    sql, params = observed[0]
    plan = " ".join(
        row[-1] for row in migrated.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, params)
    )
    assert "ix_audit_log_action_code" in plan
    assert action in params
    assert not client.get(
        "/api/audit",
        params={
            "action": action,
            "start_date": "2026-01-11",
            "end_date": "2026-01-11",
            "table_name": "api_tokens",
        },
    ).json()


def test_indexed_event_arrays_and_review_groups_use_covering_scans(migrated):
    def explain(sql):
        return " ".join(
            row[-1] for row in migrated.exec_driver_sql("EXPLAIN QUERY PLAN " + sql)
        )

    groups = explain(
        "SELECT observation_id,code,count(*) FROM re_review_items "
        "WHERE status='resolved' AND entity_id=1 GROUP BY observation_id,code ORDER BY observation_id,code"
    )
    assert "COVERING INDEX ix_re_review_register" in groups
    assert "TEMP B-TREE" not in groups
    linked = explain(
        "SELECT re_events.id FROM re_events JOIN json_each(json_extract(source, '$.observation_ids')) ids "
        "WHERE json_type(source,'$.observation_ids')='array' AND ids.value=4"
    )
    assert "ix_re_event_arrays" in linked


def test_new_sqlite_json_round_trips_existing_shapes_and_keys():
    if not database._is_sqlite:
        pytest.skip("SQLite storage only")
    payload = {
        "check": "0001",
        "source": ["café ☀", None, False, -199, 9007199254740993, "a: b, c"],
    }
    engine = create_engine("sqlite://", **database._engine_kwargs)
    table = models.RequestRecord.__table__
    table.create(engine)
    try:
        with engine.begin() as conn:
            conn.execute(
                table.insert().values(
                    key="new",
                    digest="sample",
                    operation="test",
                    actor="operator",
                    result=payload,
                )
            )
            conn.exec_driver_sql(
                "INSERT INTO re_requests(key,digest,operation,actor,result) VALUES(?,?,?,?,?)",
                ("old", "sample", "test", "operator", json.dumps(payload)),
            )
            stored = dict(
                conn.exec_driver_sql("SELECT key,result FROM re_requests").all()
            )
            assert stored["old"] == json.dumps(payload)
            assert stored["new"] == json.dumps(payload, separators=(",", ":"))
            assert len(stored["new"]) < len(stored["old"])
            assert all(row.result == payload for row in conn.execute(table.select()))
            assert (
                conn.exec_driver_sql(
                    "SELECT count(*) FROM re_requests WHERE json_extract(result,'$.check')='0001'"
                ).scalar()
                == 2
            )
    finally:
        engine.dispose()


def test_absent_action_probes_index_without_reading_snapshots(client, migrated):
    observed = []

    def capture(_conn, _cursor, sql, parameters, *_other):
        if "FROM audit_log" in sql:
            observed.append((sql, parameters))

    event.listen(migrated.engine, "before_cursor_execute", capture)
    try:
        page = client.get("/api/audit", params={"action": "EXPORT"})
    finally:
        event.remove(migrated.engine, "before_cursor_execute", capture)
    assert page.status_code == 200 and page.json() == []
    ((sql, params),) = observed
    assert "new_values" not in sql and "old_values" not in sql
    plan = " ".join(
        row[-1] for row in migrated.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, params)
    )
    assert "SCAN audit_log" not in plan
    assert plan.count("ix_audit_log_action_code") == 2

    # No negative cache. A matching row must be visible on the next request.
    migrated.exec_driver_sql(
        "INSERT INTO audit_log(table_name, record_id, action) VALUES ('records',7,'EXPORT')"
    )
    page = client.get("/api/audit", params={"action": "EXPORT"})
    assert [row["record_id"] for row in page.json()] == [7]


def test_action_filter_keeps_hr_scoping(client, db_session, migrated):
    from tests.test_audit_hr_rows import _sign_in, ROLE_BOOKKEEPER

    for table in ("employees", "customers"):
        db_session.add(AuditLog(table_name=table, record_id=9, action="EXPORT"))
    db_session.commit()
    params = {"action": "EXPORT", "record_id": 9}
    rows = client.get("/api/audit", params=params).json()
    assert {row["table_name"] for row in rows} == {"employees", "customers"}
    _sign_in(client, db_session, ROLE_BOOKKEEPER)
    rows = client.get("/api/audit", params=params).json()
    assert [row["table_name"] for row in rows] == ["customers"]
    params["table_name"] = "employees"
    assert client.get("/api/audit", params=params).json() == []


def test_pending_audit_rows_keep_session_query_semantics(migrated, db_session):
    from app.routes.audit import _filter_action

    added = AuditLog(table_name="records", record_id=42, action="EXPORT")
    db_session.add(added)
    query = _filter_action(db_session, db_session.query(AuditLog), "EXPORT")
    db_session.flush()
    assert query.one() is added
    added.action = "REVIEW"
    query = _filter_action(db_session, db_session.query(AuditLog), "REVIEW")
    db_session.flush()
    assert query.one() is added


@pytest.mark.parametrize("record_id", [-9, 0, 7])
def test_audit_record_and_action_use_both_keys(client, migrated, record_id):
    # Most rows share a record number, and most actions are inserts. Only
    # two rows have both. Exercise the route with tied timestamps.
    migrated.exec_driver_sql(
        "INSERT INTO audit_log(table_name,record_id,action,timestamp) "
        "VALUES (?,?,?,'2026-01-10 13:00:00')",
        [("wrong", record_id, "UPDATE"), ("wrong", record_id + 1, "INSERT")] * 1200
        + [("older", record_id, "INSERT"), ("newer", record_id, "INSERT")]
        + [("text", record_id, "0")],
    )
    reads = []

    def capture(_conn, _cursor, sql, parameters, *_other):
        if "FROM audit_log" in sql:
            reads.append((sql, parameters))

    event.listen(migrated.engine, "before_cursor_execute", capture)
    try:
        params = {"action": "INSERT", "record_id": record_id, "limit": 1}
        response = client.get("/api/audit", params=params)
    finally:
        event.remove(migrated.engine, "before_cursor_execute", capture)
    assert response.status_code == 200
    assert [row["table_name"] for row in response.json()] == ["newer"]
    ((sql, args),) = reads
    plan = [
        row[-1] for row in migrated.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, args)
    ]
    assert any(
        "ix_audit_log_action_code" in step and "record_id=?" in step for step in plan
    )
    params["offset"] = 1
    assert [
        r["table_name"] for r in client.get("/api/audit", params=params).json()
    ] == ["older"]
    assert (
        client.get(
            "/api/audit", params={"action": "EXPORT", "record_id": record_id}
        ).json()
        == []
    )
    other = client.get(
        "/api/audit", params={"action": "0", "record_id": record_id}
    ).json()
    assert [r["table_name"] for r in other] == ["text"]
    history = migrated.exec_driver_sql(
        "EXPLAIN QUERY PLAN SELECT id FROM audit_log WHERE record_id=? ORDER BY id",
        (record_id,),
    ).all()
    assert any("ix_audit_log_record_id" in row[-1] for row in history)
    assert not any("TEMP B-TREE" in row[-1] for row in history)


def test_audit_without_record_column_keeps_original_lookup(monkeypatch):
    engine = create_engine("sqlite://")
    old, new = migration._REPLACEMENTS[0]
    try:
        with engine.begin() as conn:
            monkeypatch.setattr(migration.op, "get_bind", lambda: conn)
            conn.exec_driver_sql(
                "CREATE TABLE audit_log(id INTEGER PRIMARY KEY, action TEXT, timestamp TEXT)"
            )
            conn.exec_driver_sql(migration._sql(old))
            conn.exec_driver_sql(
                "CREATE INDEX ix_audit_log_timestamp ON audit_log (timestamp)"
            )
            migration.upgrade()
            assert migration._definition(conn, old[0]) == migration._sql(old)
            assert migration._definition(conn, new[0]) is None
    finally:
        engine.dispose()


def test_skewed_audit_histories_choose_both_access_paths(migrated, db_session):
    from app.routes.audit import _filter_action

    migrated.exec_driver_sql(
        "INSERT INTO audit_log(table_name, record_id, action) VALUES ('records',?,?)",
        [(i, "INSERT") for i in range(1200)] + [(1201, "1"), (1202, "0")],
    )
    for action, expected, n in (
        ("INSERT", "timestamp", 100),
        ("1", "action_code", 1),
        ("0", "action_code", 1),
    ):
        q = _filter_action(db_session, db_session.query(AuditLog), action)
        page = q.order_by(AuditLog.timestamp.desc(), AuditLog.id.desc()).limit(100)
        stmt = page.statement.compile(
            dialect=migrated.dialect, compile_kwargs={"literal_binds": True}
        )
        plan = " ".join(
            row[-1]
            for row in migrated.exec_driver_sql("EXPLAIN QUERY PLAN " + str(stmt))
        )
        assert "ix_audit_log_" + expected in plan
        result = page.all()
        assert len(result) == n and all(row.action == action for row in result)

    # The action is numerous but absent from the recent range. A gap in
    # row IDs must not hide its older matches or force a chronological scan.
    migrated.exec_driver_sql(
        "INSERT INTO audit_log(id,table_name,record_id,action) "
        "VALUES (100000,'records',1,'UPDATE')"
    )
    page = _filter_action(db_session, db_session.query(AuditLog), "INSERT")
    assert "CASE audit_log.action" in str(page.statement)
    assert page.count() == 1200


@pytest.mark.parametrize("pair", migration._REPLACEMENTS[3:])
def test_sparse_foreign_keys_and_optional_dimensions_remain_indexed(migrated, pair):
    original, replacement = pair
    table, col = original[1].split()
    for predicate in ("= ?", "IN (?, ?)"):
        plan = migrated.exec_driver_sql(
            f"EXPLAIN QUERY PLAN SELECT rowid FROM {table} WHERE {col} {predicate}",
            (1,) * predicate.count("?"),
        )
        assert replacement[0] in " ".join(row[-1] for row in plan)


def test_failed_creation_restores_stock_index_on_file_database(tmp_path, monkeypatch):
    # SQLite drivers can run DDL without starting a transaction. Verify that
    # even a first operation in a fresh connection stays inside the savepoint.
    engine = create_engine(f"sqlite:///{tmp_path / 'migration.db'}")
    old, new = migration._REPLACEMENTS[0]
    with engine.begin() as setup:
        setup.exec_driver_sql(
            "CREATE TABLE audit_log(id INTEGER PRIMARY KEY, action TEXT, timestamp TEXT, record_id INTEGER)"
        )
        setup.exec_driver_sql(migration._sql(old))
        setup.exec_driver_sql(
            "CREATE INDEX ix_audit_log_timestamp ON audit_log (timestamp)"
        )
    with engine.connect() as bind:
        monkeypatch.setattr(migration.op, "get_bind", lambda: bind)

        def abort(conn, _cursor, statement, *_):
            if statement == migration._sql(new):
                assert migration._definition(conn, old[0]) is None
                raise RuntimeError("no space")

        event.listen(bind, "before_cursor_execute", abort)
        with pytest.raises(RuntimeError, match="no space"):
            migration.upgrade()
        bind.commit()
    with engine.connect() as after:
        assert migration._definition(after, old[0]) == migration._sql(old)
        assert migration._definition(after, new[0]) is None
    engine.dispose()
