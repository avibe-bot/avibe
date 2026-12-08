"""Add additive indexes for hot cache-metrics, vault, and harness lookups."""

from alembic import op

revision = "20261209_0108"
down_revision = "20261201_0107"
branch_labels = None
depends_on = None
MIGRATION_SAFETY = "additive"
MIGRATION_COMPATIBILITY = "additive"


def upgrade() -> None:
    op.create_index(
        "ix_agent_events_created_visibility_type",
        "agent_events",
        ["created_at", "visibility", "event_type"],
        unique=False,
        if_not_exists=True,
    )
    op.create_index(
        "ix_messages_author_type_created_context",
        "messages",
        ["author", "type", "created_at", "context_seq"],
        unique=False,
        if_not_exists=True,
    )
    op.create_index(
        "ix_vault_audit_secret_event_ts_id",
        "vault_audit",
        ["secret_name", "event", "ts", "id"],
        unique=False,
        if_not_exists=True,
    )
    op.create_index(
        "ix_agent_runs_definition_type_updated_id",
        "agent_runs",
        ["definition_id", "run_type", "updated_at", "id"],
        unique=False,
        if_not_exists=True,
    )
    op.create_index(
        "ix_vault_requests_status_expires",
        "vault_requests",
        ["status", "expires_at"],
        unique=False,
        if_not_exists=True,
    )


def downgrade() -> None:
    op.drop_index("ix_vault_requests_status_expires", table_name="vault_requests", if_exists=True)
    op.drop_index("ix_agent_runs_definition_type_updated_id", table_name="agent_runs", if_exists=True)
    op.drop_index("ix_vault_audit_secret_event_ts_id", table_name="vault_audit", if_exists=True)
    op.drop_index("ix_messages_author_type_created_context", table_name="messages", if_exists=True)
    op.drop_index("ix_agent_events_created_visibility_type", table_name="agent_events", if_exists=True)
