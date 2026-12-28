"""Give SQLite dated ledger queries the lookup paths declared by the models."""

from alembic import op

revision = "bb0011"
down_revision = "bb0010"
branch_labels = None
depends_on = None

# Existing installations created by the original Alembic migrations lack
# these indexes. Metadata-created databases may already have them.
_LOOKUPS = {
    "ix_transaction_lines_transaction_id": "transaction_lines(transaction_id)",
    "ix_transaction_lines_account_id": "transaction_lines(account_id)",
    "ix_transactions_date": "transactions(date)",
    "ix_re_reconciliations_account_id": "re_reconciliations(account_id)",
}

# Key-only lookups avoid parsing every immutable receipt on each export page.
# These literal JSON paths must match verification_export on SQLite.
_RECEIPTS = {
    f"ix_re_receipt_{key}": (
        f"re_requests(json_extract(result, '$.{key}')) "
        f"WHERE json_extract(result, '$.{key}') IS NOT NULL"
    )
    for key in ("event_id", "validated_event_id", "review_id")
}
_RECEIPTS["ix_re_receipt_event_ids"] = (
    "re_requests(json_extract(result, '$.event_ids')) "
    "WHERE json_type(result, '$.event_ids')='array'"
)

# Each of these IDs is already the table's INTEGER PRIMARY KEY on SQLite.
# Leave non-unique record_id and all evidence, period and lookup indexes alone.
_REDUNDANT = ("audit_log", "transactions", "transaction_lines")
# Username is a displayed attribution. The application has no username query
# on this log. Preserve the column, every value and the server edition index.
_RETIRE = [(table, "id") for table in _REDUNDANT] + [("audit_log", "username")]


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "sqlite":
        return
    # Release the redundant pages first so SQLite can reuse them immediately.
    # Leave custom, partial and unique indexes intact.
    for table, column in _RETIRE:
        name = f"ix_{table}_{column}"
        pk = bind.exec_driver_sql(
            f"SELECT name, type FROM pragma_table_info('{table}') WHERE pk>0"
        ).all()
        removable = bind.exec_driver_sql(
            f"SELECT 1 FROM pragma_index_list('{table}') "
            f"WHERE name='{name}' AND [unique]=0 AND partial=0"
        ).scalar()
        columns = bind.exec_driver_sql(
            f"SELECT name,[desc],coll FROM pragma_index_xinfo('{name}') WHERE [key]=1"
        ).all()
        if (
            pk == [("id", "INTEGER")]
            and removable
            and columns == [(column, 0, "BINARY")]
        ):
            bind.exec_driver_sql(f"DROP INDEX {name}")
    for name, expression in {**_LOOKUPS, **_RECEIPTS}.items():
        bind.exec_driver_sql(f"CREATE INDEX IF NOT EXISTS {name} ON {expression}")


def downgrade():
    bind = op.get_bind()
    if bind.dialect.name != "sqlite":
        return
    for table, column in _RETIRE:
        bind.exec_driver_sql(
            f"CREATE INDEX IF NOT EXISTS ix_{table}_{column} ON {table}({column})"
        )
    for name, expression in _RECEIPTS.items():
        existing = bind.exec_driver_sql(
            "SELECT sql FROM sqlite_schema WHERE type='index' "
            "AND tbl_name='re_requests' AND name=?",
            (name,),
        ).scalar()
        if existing == f"CREATE INDEX {name} ON {expression}":
            bind.exec_driver_sql(f"DROP INDEX {name}")
    # Keep the additive lookup indexes, which can predate this revision.
