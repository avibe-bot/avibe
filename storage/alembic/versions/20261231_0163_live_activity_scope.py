"""Add tracking scope (turn vs partner) to native Live Activity rows."""

from alembic import op
import sqlalchemy as sa

revision = "20261231_0163"
down_revision = "20261230_0162"
branch_labels = None
depends_on = None
MIGRATION_SAFETY = "additive"
MIGRATION_COMPATIBILITY = "additive"


def _has_column(table: str, column: str) -> bool:
    inspector = sa.inspect(op.get_bind())
    return any(col["name"] == column for col in inspector.get_columns(table))


def upgrade() -> None:
    if not _has_column("live_activity_trackings", "scope"):
        op.add_column(
            "live_activity_trackings",
            sa.Column("scope", sa.String(), nullable=False, server_default="turn"),
        )


def downgrade() -> None:
    if _has_column("live_activity_trackings", "scope"):
        with op.batch_alter_table("live_activity_trackings") as batch_op:
            batch_op.drop_column("scope")
