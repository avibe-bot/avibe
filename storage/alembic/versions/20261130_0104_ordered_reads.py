"""Seek ordered pages and unread rows without ANALYZE or rebuilding tables."""
from alembic import op

revision = "20261130_0104"
down_revision = "20261130_0103"
branch_labels = None
depends_on = None
MIGRATION_SAFETY = "additive"
MIGRATION_COMPATIBILITY = "additive"


def upgrade() -> None:
    op.create_index("ix_agent_runs_created_id", "agent_runs", ["created_at", "id"], if_not_exists=True)
    op.create_index("ix_show_session_events_session_id_id", "show_session_events", ["session_id", "id"], if_not_exists=True)
    op.create_index("ix_messages_unread_all_platforms", "messages", ["type", "author", "read_at", "session_id"], if_not_exists=True)
    op.create_index("ix_vault_audit_ts_id", "vault_audit", ["ts", "id"], if_not_exists=True)
    op.create_index("ix_vault_audit_secret_ts_id", "vault_audit", ["secret_name", "ts", "id"], if_not_exists=True)
    op.create_index("ix_vault_audit_tombstone", "vault_audit", ["secret_name", "event", "ts", "id"], if_not_exists=True)


def downgrade() -> None:
    op.drop_index("ix_vault_audit_tombstone", table_name="vault_audit", if_exists=True)
    op.drop_index("ix_vault_audit_secret_ts_id", table_name="vault_audit", if_exists=True)
    op.drop_index("ix_vault_audit_ts_id", table_name="vault_audit", if_exists=True)
    op.drop_index("ix_messages_unread_all_platforms", table_name="messages", if_exists=True)
    op.drop_index("ix_show_session_events_session_id_id", table_name="show_session_events", if_exists=True)
    op.drop_index("ix_agent_runs_created_id", table_name="agent_runs", if_exists=True)
