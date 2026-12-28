"""A reminder on a chat, independent of message read receipts."""
from alembic import op
import sqlalchemy as sa

revision = "20261228_0153"
down_revision = "20261227_0152"
branch_labels = None
depends_on = None
MIGRATION_SAFETY = "additive"
MIGRATION_COMPATIBILITY = "additive"


def upgrade() -> None:
    if "marked_unread_at" not in {column["name"] for column in sa.inspect(op.get_bind()).get_columns("agent_sessions")}:
        op.add_column("agent_sessions", sa.Column("marked_unread_at", sa.String()))
    op.create_index("ix_agent_sessions_marked", "agent_sessions", ["marked_unread_at", "id", "scope_id", "status", "visibility"],
                    sqlite_where=sa.text("marked_unread_at IS NOT NULL"), if_not_exists=True)


def downgrade() -> None:
    op.drop_index("ix_agent_sessions_marked", table_name="agent_sessions")
    op.drop_column("agent_sessions", "marked_unread_at")
