"""One durable local message number per Agent Run, without rewriting old Runs."""

from alembic import op
import sqlalchemy as sa

revision = "20261224_0141"
down_revision = "20261223_0138"
branch_labels = None
depends_on = None
MIGRATION_SAFETY = "additive"
MIGRATION_COMPATIBILITY = "additive"


def upgrade() -> None:
    op.create_table(
        "agent_messages",
        sa.Column("number", sa.Integer(), primary_key=True),
        sa.Column("run_id", sa.String(), unique=True),
        sa.Column("sender_session_id", sa.String()),
        sa.Column("receiver_session_id", sa.String(), nullable=False),
        sa.Column("wished", sa.String(), nullable=False),
        sa.Column("reply_wanted", sa.Integer(), nullable=False),
        sa.Column("answers", sa.Integer()),
        sa.Column("created_at", sa.String(), nullable=False),
        sqlite_autoincrement=True,
        if_not_exists=True,
    )


def downgrade() -> None:
    # Older binaries ignore this table. Dropping it would also discard sqlite_sequence's high-water mark.
    pass
