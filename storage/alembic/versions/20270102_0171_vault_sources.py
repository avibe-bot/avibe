"""Connected vault metadata and per-account HTTP request counts."""

from alembic import op
import sqlalchemy as sa

revision = "20270102_0171"
down_revision = "20270102_0169"
branch_labels = None
depends_on = None
MIGRATION_SAFETY = "additive"
MIGRATION_COMPATIBILITY = "additive"


def upgrade() -> None:
    op.create_table(
        "vault_sources",
        sa.Column("source_id", sa.String(), primary_key=True),
        sa.Column("connected_at", sa.Integer(), nullable=False),
        sa.Column("connected_by", sa.String(), nullable=False),
        sa.Column("organization_id", sa.String()),
        sa.Column("last_look", sa.Integer(), nullable=False),
        sa.Column("last_code", sa.String()),
        sa.Column("retry_until", sa.Integer()),
        sa.Column("look_id", sa.String()),
        if_not_exists=True,
    )
    op.create_table(
        "vault_source_vaults",
        sa.Column("source_id", sa.String(), primary_key=True),
        sa.Column("vault_id", sa.String(), primary_key=True),
        sa.Column("title", sa.String(), nullable=False),
        sa.Column("content_version", sa.Integer()),
        sa.Column("state", sa.String(), nullable=False),
        sa.Column("active_items", sa.Integer(), nullable=False),
        if_not_exists=True,
    )
    op.create_table(
        "vault_source_requests",
        sa.Column("source_id", sa.String(), primary_key=True),
        sa.Column("utc_hour", sa.Integer(), primary_key=True),
        sa.Column("requests", sa.Integer(), nullable=False),
        if_not_exists=True,
    )


def downgrade() -> None:
    # Never orphan an envelope, release reserved names or bypass grant retirement.
    if op.get_bind().execute(sa.text("SELECT 1 FROM vault_sources LIMIT 1")).first():
        raise RuntimeError("Disconnect external Vault sources before removing their schema")
    op.drop_table("vault_source_requests")
    op.drop_table("vault_source_vaults")
    op.drop_table("vault_sources")
