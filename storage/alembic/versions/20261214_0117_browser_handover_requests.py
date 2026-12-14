"""Add the instance-local browser handover request table."""

from alembic import op
import sqlalchemy as sa

revision = "20261214_0117"
down_revision = "20261214_0116"
branch_labels = None
depends_on = None
MIGRATION_SAFETY = "additive"
MIGRATION_COMPATIBILITY = "additive"


def upgrade() -> None:
    op.create_table(
        "browser_handover_requests",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("connection_id", sa.String(), nullable=False),
        sa.Column("device_id", sa.String(), nullable=False),
        sa.Column("account_id", sa.String(), nullable=False),
        sa.Column("session_id", sa.String(), nullable=False),
        sa.Column("run_chain_id", sa.String(), nullable=False),
        sa.Column("target", sa.String(), nullable=False),
        sa.Column("expires_at", sa.Integer(), nullable=False),
        sa.Column("instance_name", sa.String(), nullable=False),
        sa.Column("chat_title", sa.String()),
        sa.Column("state", sa.String(), nullable=False),
    )
    op.create_index("ix_browser_handover_connection", "browser_handover_requests", ["connection_id"])


def downgrade() -> None:
    op.drop_table("browser_handover_requests")
