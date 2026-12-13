"""Optional, independent restore-point storage; no transcript backfill."""
from alembic import op
import sqlalchemy as sa

revision = "20261213_0111"
down_revision = "20261209_0110"
branch_labels = None
depends_on = None
MIGRATION_SAFETY = "additive"
MIGRATION_COMPATIBILITY = "additive"


def upgrade() -> None:
    op.create_table(
        "context_versions",
        sa.Column("id", sa.String(64), primary_key=True, nullable=False),
        sa.Column("body", sa.LargeBinary(), nullable=False),
        sa.Column("tokens", sa.Integer(), nullable=False),
        if_not_exists=True,
    )
    op.create_table(
        "restore_points",
        sa.Column("id", sa.String(), primary_key=True, nullable=False),
        sa.Column("session_id", sa.String(), nullable=False),
        sa.Column("version_id", sa.String(64), nullable=False),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("label", sa.String(), nullable=False),
        sa.Column("created_at", sa.String(), nullable=False),
        if_not_exists=True,
    )
    op.create_index("ix_points_session", "restore_points", ["session_id", "created_at", "id"], if_not_exists=True)
    op.create_index("ix_points_kind", "restore_points", ["kind", "created_at", "id"], if_not_exists=True)
    op.create_index("ix_points_version", "restore_points", ["version_id"], if_not_exists=True)
    op.create_table(
        "restore_point_budget",
        sa.Column("id", sa.Integer(), primary_key=True, nullable=False),
        sa.Column("used", sa.Integer(), nullable=False),
        sa.Column("cursor", sa.String(), nullable=False),
        sa.Column("point_cursor", sa.String(), nullable=False),
        if_not_exists=True,
    )


def downgrade() -> None:
    op.drop_table("restore_points", if_exists=True)
    op.drop_table("context_versions", if_exists=True)
    op.drop_table("restore_point_budget", if_exists=True)
