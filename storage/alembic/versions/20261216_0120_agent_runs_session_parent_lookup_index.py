"""Add additive covering index on agent_runs for recall sessions parent_session_id lookup."""

from alembic import op

revision = "20261216_0120"
down_revision = "20261215_0119"
branch_labels = None
depends_on = None
MIGRATION_SAFETY = "additive"
MIGRATION_COMPATIBILITY = "additive"


def upgrade() -> None:
    op.create_index(
        "ix_agent_runs_session_parent_lookup",
        "agent_runs",
        ["source_kind", "session_id", "created_at", "id", "session_policy", "source_actor"],
        unique=False,
        if_not_exists=True,
    )


def downgrade() -> None:
    op.drop_index(
        "ix_agent_runs_session_parent_lookup",
        table_name="agent_runs",
        if_exists=True,
    )
