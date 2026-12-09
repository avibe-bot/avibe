"""Add content-addressed payload_blobs side-table for reader-first hydration.

Revision ID: 20261209_0110
Revises: 20261209_0109

Independent empty table only: no history scan, backfill, or epoch transition.
"""
from alembic import op
import sqlalchemy as sa

revision = "20261209_0110"
down_revision = "20261209_0109"
branch_labels = None
depends_on = None
MIGRATION_SAFETY = "additive"
MIGRATION_COMPATIBILITY = "additive"


def upgrade() -> None:
    op.create_table(
        "payload_blobs",
        sa.Column("sha256", sa.String(64), primary_key=True, nullable=False),
        sa.Column("codec", sa.String(16), nullable=False),
        sa.Column("raw_bytes", sa.Integer(), nullable=False),
        sa.Column("data", sa.LargeBinary(), nullable=False),
        sa.Column("created_at", sa.String(64), nullable=False),
        if_not_exists=True,
    )


def downgrade() -> None:
    op.drop_table("payload_blobs")
