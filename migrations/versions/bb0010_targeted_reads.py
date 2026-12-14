"""Bounded lookup indexes for open flags, transfer links and preview keys."""

from alembic import op

revision = "bb0010"
down_revision = "bb0009"
branch_labels = None
depends_on = None

# Keep reviewed history and unrelated request bodies out of the two hot
# indexes. The expression index must match run_manifest's literal JSON path.
INDEXES = {
    "ix_re_open_reviews": "re_review_items(status,id,code,observation_id,entity_id) WHERE status='open'",
    "ix_re_link_receipts": "re_requests(operation) WHERE operation='link_classified_transfer'",
    "ix_re_proposal_key": "re_proposals(json_extract(request, '$.key'))",
}


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name == "sqlite":
        for name, expression in INDEXES.items():
            bind.exec_driver_sql(f"CREATE INDEX IF NOT EXISTS {name} ON {expression}")


def downgrade():
    bind = op.get_bind()
    if bind.dialect.name == "sqlite":
        for name in reversed(INDEXES):
            bind.exec_driver_sql(f"DROP INDEX IF EXISTS {name}")
