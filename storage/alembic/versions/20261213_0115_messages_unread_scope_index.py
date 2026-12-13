"""Add additive covering index on messages for unread_counts() scope aggregation."""

from alembic import op

revision = "20261213_0115"
down_revision = "20261213_0114"
branch_labels = None
depends_on = None
MIGRATION_SAFETY = "additive"
MIGRATION_COMPATIBILITY = "additive"


def upgrade() -> None:
    op.create_index(
        "ix_messages_unread_scope",
        "messages",
        ["platform", "type", "author", "read_at", "scope_id", "session_id"],
        unique=False,
        if_not_exists=True,
    )


def downgrade() -> None:
    op.drop_index(
        "ix_messages_unread_scope",
        table_name="messages",
        if_exists=True,
    )
