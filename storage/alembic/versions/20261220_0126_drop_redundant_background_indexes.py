"""Retire unpinned, non-unique background indexes covered by surviving keys.

Keep the literal drops in sync with storage.redundant_background_indexes.
The six background_* names survive only on some homes renamed by 0003.
"""

from alembic import op

revision = "20261220_0126"
down_revision = "20261219_0125"
branch_labels = None
depends_on = None
MIGRATION_SAFETY = "additive"
MIGRATION_COMPATIBILITY = "additive"


def upgrade() -> None:
    op.drop_index("ix_background_runs_session_created", table_name="agent_runs", if_exists=True)
    op.drop_index("ix_background_runs_task_created", table_name="agent_runs", if_exists=True)
    op.drop_index("ix_background_runs_status", table_name="agent_runs", if_exists=True)
    op.drop_index("ix_background_tasks_type_enabled", table_name="run_definitions", if_exists=True)
    op.drop_index("ix_background_tasks_session", table_name="run_definitions", if_exists=True)
    op.drop_index("ix_background_tasks_updated", table_name="run_definitions", if_exists=True)
    op.drop_index("ix_agent_runs_definition_created", table_name="agent_runs", if_exists=True)
    op.drop_index("ix_agent_runs_session_status", table_name="agent_runs", if_exists=True)
    op.drop_index("ix_agent_runs_source_actor", table_name="agent_runs", if_exists=True)
    op.drop_index("ix_agent_runs_sender_status", table_name="agent_runs", if_exists=True)
    op.drop_index("ix_run_definitions_session", table_name="run_definitions", if_exists=True)


def downgrade() -> None:
    # Restore the 0125 schema, not the incidental pre-rename names.
    op.create_index(
        "ix_agent_runs_definition_created", "agent_runs", ["definition_id", "created_at"], if_not_exists=True
    )
    op.create_index("ix_agent_runs_session_status", "agent_runs", ["session_id", "status"], if_not_exists=True)
    op.create_index("ix_agent_runs_source_actor", "agent_runs", ["source_kind", "source_actor"], if_not_exists=True)
    op.create_index(
        "ix_agent_runs_sender_status", "agent_runs", ["source_kind", "source_actor", "status"], if_not_exists=True
    )
    op.create_index("ix_run_definitions_session", "run_definitions", ["session_id"], if_not_exists=True)
