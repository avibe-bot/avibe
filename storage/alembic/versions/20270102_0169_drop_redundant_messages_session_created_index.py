"""Retire two redundant indexes on messages in one migration (0169).

- ix_messages_session_created (session_id, created_at): strict left-prefix
  duplicate of ix_messages_session_created_id (session_id, created_at, id).
  v3.3.0, gh-v3.3.1rc7, and gh-v3.3.1rc8 all use ix_messages_session_created_id
  in storage/cache_window.py.
- ix_messages_platform_session_created_id (platform, session_id, created_at, id):
  zero production queries or predecessor tags pin it; platform/session reads
  are served by ix_messages_session_created_id, ix_messages_unread_session,
  ix_messages_inbox_*, and the native-message unique indexes.
"""

from alembic import op

revision = "20270102_0169"
# Chains after 20270102_0168 (waiting_since); installed_head requires revision > parent.
down_revision = "20270102_0168"
branch_labels = None
depends_on = None
MIGRATION_SAFETY = "additive"
MIGRATION_COMPATIBILITY = "additive"


def upgrade() -> None:
    op.drop_index("ix_messages_session_created", table_name="messages", if_exists=True)
    op.drop_index("ix_messages_platform_session_created_id", table_name="messages", if_exists=True)


def downgrade() -> None:
    op.create_index("ix_messages_session_created", "messages", ["session_id", "created_at"], if_not_exists=True)
    op.create_index(
        "ix_messages_platform_session_created_id",
        "messages",
        ["platform", "session_id", "created_at", "id"],
        if_not_exists=True,
    )
