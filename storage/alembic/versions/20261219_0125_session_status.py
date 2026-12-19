"""One latest self-report and its refresh admission per Session."""

from alembic import op
import sqlalchemy as sa

revision = "20261219_0125"
down_revision = "20261219_0124"
branch_labels = None
depends_on = None
MIGRATION_SAFETY = "additive"
MIGRATION_COMPATIBILITY = "additive"


def upgrade() -> None:
    op.create_table(
        "session_status",
        sa.Column("session_id", sa.String(), sa.ForeignKey("agent_sessions.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("last_attempt_at", sa.String(), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("error", sa.String()),
        sa.Column("digest_json", sa.Text()),
        if_not_exists=True,
    )


def downgrade() -> None:
    op.drop_table("session_status", if_exists=True)
