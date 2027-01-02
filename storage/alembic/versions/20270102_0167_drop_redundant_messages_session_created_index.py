"""Retire redundant ix_messages_session_created (strict left-prefix of ix_messages_session_created_id).

v3.3.0, gh-v3.3.1rc7, and gh-v3.3.1rc8 all already use ix_messages_session_created_id
in storage/cache_window.py and never pin ix_messages_session_created.
"""

from alembic import op

revision = "20270102_0167"
# 0166 is allocated by PR #7403 (device passkeys).
down_revision = "20261231_0165"
branch_labels = None
depends_on = None
MIGRATION_SAFETY = "additive"
MIGRATION_COMPATIBILITY = "additive"


def upgrade() -> None:
    op.drop_index("ix_messages_session_created", table_name="messages", if_exists=True)


def downgrade() -> None:
    op.create_index("ix_messages_session_created", "messages", ["session_id", "created_at"], if_not_exists=True)
