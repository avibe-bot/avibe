"""One optional self-description per Session and seeks for the Harness roster."""

from alembic import op
import sqlalchemy as sa

revision = "20261130_0102"
down_revision = "20261127_0101"
branch_labels = None
depends_on = None
MIGRATION_SAFETY = "additive"
MIGRATION_COMPATIBILITY = "additive"


def upgrade() -> None:
    op.add_column("agent_sessions", sa.Column("who_line", sa.Text(), nullable=True))
    op.add_column("agent_sessions", sa.Column("who_set_at", sa.String(), nullable=True))
    op.create_index("ix_turns_session_started", "session_turns", ["session_id", "started_at", "id"])
    op.create_index("ix_delegations_recipient_message", "session_delegations", ["recipient_session_id", "message_id"])
    op.create_index("ix_turns_state_created", "session_turns", ["state", "created_at", "session_id"])
    op.create_index("ix_delegations_sender_updated", "session_delegations", ["sender_session_id", "updated_at"])
    op.create_index("ix_runs_status_session", "agent_runs", ["status", "session_id"])
    op.create_index(
        "ix_definitions_armed_kind", "run_definitions", ["definition_type", "enabled", "deleted_at", "retired_at"]
    )
    op.create_index("ix_agents_archived", "agents", ["archived_at"])


def downgrade() -> None:
    op.drop_index("ix_agents_archived", table_name="agents")
    op.drop_index("ix_definitions_armed_kind", table_name="run_definitions")
    op.drop_index("ix_runs_status_session", table_name="agent_runs")
    op.drop_index("ix_delegations_sender_updated", table_name="session_delegations")
    op.drop_index("ix_delegations_recipient_message", table_name="session_delegations")
    op.drop_index("ix_turns_session_started", table_name="session_turns")
    op.drop_index("ix_turns_state_created", table_name="session_turns")
    op.drop_column("agent_sessions", "who_set_at")
    op.drop_column("agent_sessions", "who_line")
