"""Topic rooms own their history independently of the Bot's transcript."""

from alembic import op
import sqlalchemy as sa

revision = "20261221_0136"
down_revision = "20261221_0135"
branch_labels = None
depends_on = None
MIGRATION_SAFETY = "additive"
MIGRATION_COMPATIBILITY = "additive"


def upgrade() -> None:
    op.create_table(
        "topics",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("title_source", sa.String(), nullable=False),
        sa.Column("bot_handles_json", sa.Text(), nullable=False),
        sa.Column("state", sa.String(), nullable=False),
        sa.Column("created_at", sa.String(), nullable=False),
        sa.Column("updated_at", sa.String(), nullable=False),
        sa.Column("last_message_at", sa.String(), nullable=False),
        sa.Column("last_message_seq", sa.Integer(), nullable=False),
        sa.Column("last_preview_json", sa.Text()),
        sa.Column("message_count", sa.Integer(), nullable=False),
        sa.Column("read_seq", sa.Integer(), nullable=False),
        sa.Column("archived_at", sa.String()),
        if_not_exists=True,
    )
    # Both recency indexes walk backwards, with the id breaking timestamp ties.
    op.create_index("ix_topics_recent", "topics", ["state", "last_message_at", "id"], if_not_exists=True)
    op.create_index("ix_topics_bot_recent", "topics", ["state", "bot_handles_json", "last_message_at", "id"],
                    if_not_exists=True)
    op.create_table(
        "topic_messages",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("topic_id", sa.String(), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("direction", sa.String(), nullable=False),
        sa.Column("sender_kind", sa.String(), nullable=False),
        sa.Column("sender_handle", sa.String()),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("content_json", sa.Text(), nullable=False),
        sa.Column("in_reply_to", sa.String()),
        sa.Column("delivery_id", sa.String()),
        sa.Column("receipt_key", sa.String()),
        sa.Column("created_at", sa.String(), nullable=False),
        if_not_exists=True,
    )
    op.create_index("ix_topic_messages_seq", "topic_messages", ["topic_id", "seq"], unique=True, if_not_exists=True)
    op.create_index("ix_topic_messages_unread", "topic_messages", ["topic_id", "direction", "seq"], if_not_exists=True)
    op.create_index("ix_topic_messages_receipt", "topic_messages", ["topic_id", "receipt_key"],
                    unique=True, if_not_exists=True)


def downgrade() -> None:
    op.drop_table("topic_messages", if_exists=True)
    op.drop_table("topics", if_exists=True)
