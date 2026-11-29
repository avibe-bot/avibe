"""One optional self-description per Session and seeks for the Harness roster."""

from alembic import op
import sqlalchemy as sa

revision = "20261130_0103"
down_revision = "20261129_0102"
branch_labels = None
depends_on = None
MIGRATION_SAFETY = "additive"
MIGRATION_COMPATIBILITY = "additive"


def upgrade() -> None:
    op.create_table(
        "session_who_lines",
        sa.Column("session_id", sa.String(), primary_key=True),
        sa.Column("line", sa.Text(), nullable=False),
        sa.Column("set_at", sa.String(), nullable=False),
        if_not_exists=True,
    )
    op.create_index(
        "ix_turns_session_started",
        "session_turns",
        ["session_id", "start_receipt_outcome", "started_at", "id"],
        if_not_exists=True,
    )
    op.create_index(
        "ix_who_messages_accepted",
        "messages",
        ["session_id", "type", "author", "delivered_at", "id"],
        if_not_exists=True,
    )
    op.create_index(
        "ix_who_messages_legacy",
        "messages",
        ["session_id", "type", "author", "delivered_at", "created_at", "id"],
        if_not_exists=True,
    )
    op.create_index(
        "ix_who_runs_incoming",
        "agent_runs",
        ["session_id", "status", "run_type", "created_at", "id"],
        if_not_exists=True,
    )
    op.create_index(
        "ix_who_runs_outgoing",
        "agent_runs",
        ["source_kind", "source_actor", "status", "run_type", "session_id"],
        if_not_exists=True,
    )
    op.create_index(
        "ix_delegations_recipient_message",
        "session_delegations",
        ["recipient_session_id", "message_id"],
        if_not_exists=True,
    )
    op.create_index(
        "ix_turns_state_created", "session_turns", ["state", "created_at", "session_id"], if_not_exists=True
    )
    op.create_index(
        "ix_delegations_sender_updated", "session_delegations", ["sender_session_id", "updated_at"], if_not_exists=True
    )
    op.create_index("ix_runs_status_session", "agent_runs", ["status", "session_id"], if_not_exists=True)
    op.create_index(
        "ix_definitions_armed_kind",
        "run_definitions",
        ["definition_type", "enabled", "deleted_at", "retired_at"],
        if_not_exists=True,
    )
    op.create_index("ix_agents_archived", "agents", ["archived_at"], if_not_exists=True)


def downgrade() -> None:
    op.drop_index("ix_agents_archived", table_name="agents")
    op.drop_index("ix_definitions_armed_kind", table_name="run_definitions")
    op.drop_index("ix_runs_status_session", table_name="agent_runs")
    op.drop_index("ix_delegations_sender_updated", table_name="session_delegations")
    op.drop_index("ix_delegations_recipient_message", table_name="session_delegations")
    op.drop_index("ix_who_runs_incoming", table_name="agent_runs")
    op.drop_index("ix_who_runs_outgoing", table_name="agent_runs")
    op.drop_index("ix_who_messages_accepted", table_name="messages")
    op.drop_index("ix_who_messages_legacy", table_name="messages")
    op.drop_index("ix_turns_session_started", table_name="session_turns")
    op.drop_index("ix_turns_state_created", table_name="session_turns")
    op.drop_table("session_who_lines", if_exists=True)
