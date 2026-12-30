"""Cover register and event reads and keep the audit viewer in timestamp order."""

from alembic import op

revision = "bb0012"
down_revision = "bb0011"
branch_labels = None
depends_on = None

# Each pair is a replacement, never a reason to discard a custom index. The
# expressions must also appear literally in their SQLite read paths.
_REPLACEMENTS = (
    (
        ("ix_audit_log_action", "audit_log (action)"),
        (
            # SQLite stores integers 0 and 1 with no value bytes. Keep
            # uncommon and custom action names as text, without collisions.
            # A record number can recur across many tables and updates.
            "ix_audit_log_action_code",
            "audit_log(CASE action WHEN 'INSERT' THEN 0 WHEN 'UPDATE' THEN 1 ELSE action END, record_id)",
        ),
    ),
    (
        ("ix_re_review_items_observation_id", "re_review_items (observation_id)"),
        (
            "ix_re_review_register",
            "re_review_items(observation_id, code, status, entity_id)",
        ),
    ),
    (
        (
            "ix_re_events_source_observations_kind",
            "re_events(json_type(source, '$.observation_ids'))",
        ),
        (
            "ix_re_event_arrays",
            "re_events(json_type(source, '$.observation_ids'), kind, "
            "json_extract(source, '$.observation_ids')) "
            "WHERE json_type(source, '$.observation_ids')='array'",
        ),
    ),
) + tuple(
    (
        (f"ix_{table}_{column}", f"{table} ({column})"),
        (
            f"ix_{table}_{column}_present",
            f"{table}({column}) WHERE {column} IS NOT NULL",
        ),
    )
    # These lookups use equality, IN, joins or IS NOT NULL. SQLite can also
    # use the partial index for foreign-key checks on non-null references.
    for table, column in (
        ("transaction_lines", "deposit_transaction_id"),
        ("re_line_scopes", "property_id"),
        ("re_line_scopes", "fund_id"),
        ("re_line_scopes", "item"),
        ("re_events", "corrects_id"),
        ("re_review_items", "resolved_event_id"),
    )
)


def _definition(bind, name):
    # SQLite reserves a single, case-insensitive namespace for tables,
    # views and indexes. An existing object can also have no stored SQL.
    return bind.exec_driver_sql(
        "SELECT coalesce(sql, '') FROM sqlite_schema "
        "WHERE type IN ('table','view','index') AND name=? COLLATE NOCASE",
        (name,),
    ).scalar()


def _sql(index):
    name, spec = index
    return f"CREATE INDEX {name} ON {spec}"


def _replace(forward):
    bind = op.get_bind()
    if bind.dialect.name != "sqlite":
        return
    # Free the previous action index first so its pages are reusable.
    with bind.begin_nested():
        # INDEXED BY is a requirement, not a hint. A custom trigger or view
        # can depend on the original name, even when its definition is stock.
        dependents = "\n".join(
            bind.exec_driver_sql(
                "SELECT lower(sql) FROM sqlite_schema "
                "WHERE type IN ('trigger','view') AND sql IS NOT NULL"
            ).scalars()
        )
        for old, new in _REPLACEMENTS:
            if not forward:
                old, new = new, old
            if old[0] in dependents:
                continue
            if old[0] == "ix_audit_log_action" and not _standard_audit(bind):
                continue
            _install(bind, old, new)


def _standard_audit(bind):
    # Only substitute the smaller key when equality is ordinary text
    # equality and there is a chronological path for frequent actions.
    return (
        _definition(bind, "ix_audit_log_timestamp")
        == _sql(("ix_audit_log_timestamp", "audit_log (timestamp)"))
        and "COLLATE" not in (_definition(bind, "audit_log") or "").upper()
        and bind.exec_driver_sql(
            "SELECT upper(type) FROM pragma_table_info('audit_log') WHERE name='action'"
        ).scalar()
        in ("TEXT", "VARCHAR(10)")
        and bind.exec_driver_sql(
            "SELECT 1 FROM pragma_table_info('audit_log') WHERE name='record_id'"
        ).scalar()
        == 1
    )


def _install(bind, old, new):
    # An absent or customized original is not a stock replacement pair.
    if _definition(bind, old[0]) != _sql(old):
        return
    current = _definition(bind, new[0])
    if current is not None and current != _sql(new):
        return
    # The enclosing savepoint protects both DDL statements. Free stock
    # pages first, so a large company can build the new index in place.
    bind.exec_driver_sql(f"DROP INDEX {old[0]}")
    if current is None:
        bind.exec_driver_sql(_sql(new))


def upgrade():
    _replace(True)


def downgrade():
    _replace(False)
