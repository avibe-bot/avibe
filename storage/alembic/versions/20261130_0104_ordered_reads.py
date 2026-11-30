"""Order global Run pages by their timestamp and stable tie-breaker."""
from alembic import op

revision = "20261130_0104"
down_revision = "20261130_0103"
branch_labels = None
depends_on = None
MIGRATION_SAFETY = "additive"
MIGRATION_COMPATIBILITY = "additive"


def upgrade() -> None:
    op.create_index("ix_agent_runs_created_id", "agent_runs", ["created_at", "id"], if_not_exists=True)


def downgrade() -> None:
    op.drop_index("ix_agent_runs_created_id", table_name="agent_runs", if_exists=True)
