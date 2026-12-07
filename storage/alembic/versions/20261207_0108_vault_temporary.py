"""Track standalone temporary Vault lifecycles without changing legacy tables."""
from alembic import op
import sqlalchemy as sa

revision = "20261207_0108"
down_revision = "20261201_0107"
branch_labels = None
depends_on = None
MIGRATION_SAFETY = "additive"
MIGRATION_COMPATIBILITY = "additive"


def upgrade() -> None:
    op.create_table(
        "vault_temporary_lifetimes",
        sa.Column("secret_id", sa.String(), primary_key=True),
        sa.Column("request_id", sa.String(), nullable=False, unique=True),
        sa.Column("expires_at", sa.String(), nullable=False),
        sa.Column("parent_updated_at", sa.String(), nullable=False),
        if_not_exists=True,
    )
    op.create_index(
        "ix_vault_temporary_lifetimes_expiry", "vault_temporary_lifetimes", ["expires_at"],
        unique=False, if_not_exists=True,
    )


def downgrade() -> None:
    raise RuntimeError("Temporary Vault storage is a forward-only migration")
