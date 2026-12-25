"""One durable local message number per Agent Run, without rewriting old Runs."""

from alembic import op
import sqlalchemy as sa

revision = "20261225_0143"
down_revision = "20261225_0142"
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
        sa.Column("given", sa.String()),
        sa.Column("held_state", sa.String()),
        sa.Column("settled_at", sa.String()),
        sa.Column("body_until", sa.String()),
        sa.Column("reply_wanted", sa.Integer(), nullable=False),
        sa.Column("answers", sa.Integer()),
        sa.Column("created_at", sa.String(), nullable=False),
        sqlite_autoincrement=True,
        if_not_exists=True,
    )
    op.create_table("agent_message_bodies", sa.Column("number", sa.Integer(), primary_key=True),
                    sa.Column("body", sa.Text(), nullable=False), if_not_exists=True)
    op.create_table("session_message_when", sa.Column("session_id", sa.String(), primary_key=True),
                    sa.Column("line", sa.Text(), nullable=False), sa.Column("set_at", sa.String(), nullable=False),
                    if_not_exists=True)
    op.create_index("ix_agent_messages_in", "agent_messages", ["receiver_session_id", "held_state", "created_at"],
                    if_not_exists=True)
    op.create_index("ix_agent_messages_out", "agent_messages", ["sender_session_id", "created_at"], if_not_exists=True)
    op.create_index("ix_agent_messages_pair", "agent_messages", ["sender_session_id", "receiver_session_id", "created_at"],
                    if_not_exists=True)
    op.create_index("ix_agent_messages_answer", "agent_messages", ["answers"],
                    sqlite_where=sa.text("answers IS NOT NULL"), if_not_exists=True)
    op.create_index("ix_agent_messages_expire", "agent_messages", ["body_until"],
                    sqlite_where=sa.text("body_until IS NOT NULL"), if_not_exists=True)


def downgrade() -> None:
    # Older binaries ignore the tables. Dropping them would also discard sqlite_sequence's high-water mark.
    pass
