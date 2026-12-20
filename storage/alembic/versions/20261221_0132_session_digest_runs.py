"""Keep append-only measurements for Session digest attempts."""
from alembic import op
import sqlalchemy as sa

revision = "20261221_0132"
down_revision = "20261221_0131"
branch_labels = None
depends_on = None
MIGRATION_SAFETY = "additive"
MIGRATION_COMPATIBILITY = "additive"


def upgrade() -> None:
    op.create_table(
        "session_digest_runs",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("session_id", sa.String(), nullable=False),
        sa.Column("started_at", sa.String(), nullable=False),
        sa.Column("finished_at", sa.String(), nullable=False),
        sa.Column("outcome", sa.String(), nullable=False),
        sa.Column("model", sa.String(), nullable=False),
        sa.Column("fresh_tokens", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("cache_read_tokens", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("cache_write_tokens", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("output_tokens", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("seconds", sa.Float(), nullable=False, server_default=sa.text("0")),
        sa.Column("open_rows_handed_in", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.ForeignKeyConstraint(["session_id"], ["agent_sessions.id"], ondelete="CASCADE"),
        if_not_exists=True,
    )
    op.create_index(
        "ix_session_digest_runs_day_session", "session_digest_runs", ["started_at", "session_id"], if_not_exists=True,
    )
    op.create_index("ix_session_digest_runs_session", "session_digest_runs", ["session_id"], if_not_exists=True)


def downgrade() -> None:
    op.drop_index("ix_session_digest_runs_session", table_name="session_digest_runs", if_exists=True)
    op.drop_index("ix_session_digest_runs_day_session", table_name="session_digest_runs", if_exists=True)
    op.drop_table("session_digest_runs", if_exists=True)
