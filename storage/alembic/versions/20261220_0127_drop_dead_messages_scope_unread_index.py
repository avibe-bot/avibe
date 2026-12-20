"""Retire the unpinned scope/read_at index, keeping scope_created for history and cascades."""

from alembic import op

revision = "20261220_0127"
down_revision = "20261220_0126"
branch_labels = None
depends_on = None
MIGRATION_SAFETY = "additive"
MIGRATION_COMPATIBILITY = "additive"


def upgrade() -> None:
    op.drop_index("ix_messages_scope_unread", table_name="messages", if_exists=True)


def downgrade() -> None:
    op.create_index("ix_messages_scope_unread", "messages", ["scope_id", "read_at"], if_not_exists=True)
