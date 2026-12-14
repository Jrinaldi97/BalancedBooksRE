"""Versioned payees, with virtual unresolved slots on every bank/card observation."""

from alembic import op
from sqlalchemy import select
from app.portfolio import models as m
from app.portfolio.guards import install_payee_guards

revision = "bb0009"
down_revision = "bb0008"
branch_labels = None
depends_on = None
tables = (m.Payee, m.PayeeProfile, m.PayeeAssignment, m.PayeeTax)


def upgrade():
    bind = op.get_bind()
    for model in tables:
        model.__table__.create(bind, checkfirst=True)
    # Account-holder identities can be used for verified reciprocal transfers.
    # A directory label alone is not a legal-name or tax attestation.
    for ident, name, party in bind.execute(
        select(m.Entity.id, m.Entity.name, m.Party.id)
        .outerjoin(m.Party, m.Party.entity_id == m.Entity.id)
        .order_by(m.Entity.id)
    ).all():
        existing = bind.execute(
            select(m.Payee.id).where(m.Payee.entity_id == ident)
        ).first()
        if not existing:
            row = bind.execute(
                m.Payee.__table__.insert().values(
                    code=f"entity:{ident}", entity_id=ident, party_id=party
                )
            )
            bind.execute(
                m.PayeeProfile.__table__.insert().values(
                    payee_id=row.inserted_primary_key[0],
                    revision=1,
                    display_name=name,
                    kind="entity",
                    contact={},
                    evidence="Maintained account holder",
                    actor="migration",
                )
            )
    if bind.dialect.name == "sqlite":
        install_payee_guards(bind)


def downgrade():
    bind = op.get_bind()
    if any(bind.execute(select(t.id).limit(1)).first() for t in tables):
        raise RuntimeError("Restore a verified backup to preserve payee records.")
    for model in reversed(tables):
        model.__table__.drop(bind)
