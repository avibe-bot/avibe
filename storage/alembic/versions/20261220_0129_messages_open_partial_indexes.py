"""Index open agent messages without removing the predecessor's access paths."""

from alembic import op
import sqlalchemy as sa

revision = "20261220_0129"
down_revision = "20261220_0128"
branch_labels = None
depends_on = None
MIGRATION_SAFETY = "additive"
MIGRATION_COMPATIBILITY = "additive"


def upgrade() -> None:
    op.create_index(
        "ix_messages_unread_scope_open",
        "messages",
        ["platform", "type", "author", "read_at", "scope_id", "session_id"],
        unique=False,
        if_not_exists=True,
        sqlite_where=sa.text("author = 'agent' AND read_at IS NULL AND type <> 'assistant'"),
    )
    op.create_index(
        "ix_messages_unread_session_open",
        "messages",
        ["platform", "type", "author", "read_at", "session_id"],
        unique=False,
        if_not_exists=True,
        sqlite_where=sa.text("author = 'agent' AND read_at IS NULL AND type <> 'assistant'"),
    )
    op.create_index(
        "ix_messages_mark_read_open",
        "messages",
        ["session_id", "author", "read_at", sa.text("coalesce(delivered_at, created_at)"), "id"],
        unique=False,
        if_not_exists=True,
        sqlite_where=sa.text("author = 'agent' AND read_at IS NULL"),
    )


def downgrade() -> None:
    op.drop_index("ix_messages_mark_read_open", table_name="messages", if_exists=True)
    op.drop_index("ix_messages_unread_session_open", table_name="messages", if_exists=True)
    op.drop_index("ix_messages_unread_scope_open", table_name="messages", if_exists=True)
