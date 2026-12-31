"""Add partner tracking scope, quiet_since, and stable partner stretch IDs."""

from alembic import op
import sqlalchemy as sa

revision = "20261231_0163"
down_revision = "20261230_0162"
branch_labels = None
depends_on = None
MIGRATION_SAFETY = "additive"
MIGRATION_COMPATIBILITY = "additive"


def upgrade() -> None:
    if "scope" not in {column["name"] for column in sa.inspect(op.get_bind()).get_columns("live_activity_trackings")}:
        op.add_column(
            "live_activity_trackings",
            sa.Column("scope", sa.String(), nullable=False, server_default="turn"),
        )
    if "quiet_since" not in {column["name"] for column in sa.inspect(op.get_bind()).get_columns("live_activity_trackings")}:
        op.add_column(
            "live_activity_trackings",
            sa.Column("quiet_since", sa.Integer(), nullable=True),
        )
    op.create_table(
        "live_activity_partner_stretches",
        sa.Column("session_id", sa.String(), primary_key=True),
        sa.Column("stretch_id", sa.String(), nullable=False),
        sa.Column("quiet_since", sa.Integer(), nullable=True),
        sa.Column("updated_at", sa.Integer(), nullable=False),
        if_not_exists=True,
    )


def downgrade() -> None:
    op.drop_table("live_activity_partner_stretches", if_exists=True)
    existing = {column["name"] for column in sa.inspect(op.get_bind()).get_columns("live_activity_trackings")}
    drop = [name for name in ("quiet_since", "scope") if name in existing]
    if drop:
        with op.batch_alter_table("live_activity_trackings") as batch_op:
            for name in drop:
                batch_op.drop_column(name)
