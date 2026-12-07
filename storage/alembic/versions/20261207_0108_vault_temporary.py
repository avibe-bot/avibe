"""Keep temporary Vault envelopes unavailable to pre-feature readers."""
from alembic import op
from sqlalchemy import Column, Integer, String, Text, text

revision = "20261207_0108"
down_revision = "20261201_0107"
branch_labels = None
depends_on = None
MIGRATION_SAFETY = "additive"


def upgrade() -> None:
    from storage.models import VAULT_TEMPORARY_TRIGGERS

    op.add_column("vault_secrets", Column("temporary_envelopes", Text))
    op.add_column("vault_secrets", Column("temporary_expires_at", String))
    op.add_column("vault_secrets", Column("temporary_session_id", String))
    op.add_column("vault_requests", Column("temporary_minutes", Integer))
    op.create_index("ix_vault_secrets_temporary_expiry", "vault_secrets", ["temporary_expires_at"],
                    sqlite_where=text("temporary_expires_at IS NOT NULL"))
    op.create_index("ix_vault_requests_pending_temporary", "vault_requests", ["secret_name"],
                    sqlite_where=text("request_type = 'provision' AND status = 'pending' AND temporary_minutes IS NOT NULL"))
    for statement in VAULT_TEMPORARY_TRIGGERS:
        op.execute(statement)


def downgrade() -> None:
    raise RuntimeError("Temporary Vault storage is a forward-only migration")
