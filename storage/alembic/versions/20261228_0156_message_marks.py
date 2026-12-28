"""Message to-dos shared by managers, and each reader's private keeps."""
from alembic import op
import sqlalchemy as sa

revision = "20261228_0156"
down_revision = "20261228_0154"
branch_labels = None
depends_on = None
MIGRATION_SAFETY = "additive"
MIGRATION_COMPATIBILITY = "additive"


def upgrade() -> None:
    op.create_table(
        "message_todos",
        sa.Column("message_id", sa.Text(), primary_key=True), sa.Column("n", sa.Integer(), primary_key=True),
        sa.Column("session_id", sa.Text(), nullable=False), sa.Column("words_json", sa.Text()),
        sa.Column("line", sa.Text()), sa.Column("hurry", sa.Text()),
        sa.Column("put_by", sa.Text(), nullable=False), sa.Column("put_at", sa.Text(), nullable=False),
        sa.Column("struck_at", sa.Text()), sa.Column("struck_by", sa.Text()), sa.Column("why", sa.Text()),
        sa.Column("ends_topic", sa.Integer(), nullable=False, server_default="0"), sa.Column("note", sa.Text()),
        sa.Column("answered_delivery_id", sa.Text()), sa.Column("earlier_answers_json", sa.Text()),
        if_not_exists=True,
    )
    op.create_index("ix_todos_answered", "message_todos", ["answered_delivery_id"], sqlite_where=sa.text("answered_delivery_id IS NOT NULL"), if_not_exists=True)
    op.create_index("ix_todos_endings", "message_todos", ["session_id", "struck_at"], sqlite_where=sa.text("ends_topic = 1"), if_not_exists=True)
    op.create_index("ix_todos_open", "message_todos", ["session_id"], sqlite_where=sa.text("struck_at IS NULL"), if_not_exists=True)
    op.create_index("ix_todos_struck", "message_todos", ["struck_at"], sqlite_where=sa.text("struck_at IS NOT NULL"), if_not_exists=True)
    op.create_table(
        "message_keeps",
        sa.Column("person", sa.Text(), primary_key=True), sa.Column("message_id", sa.Text(), primary_key=True),
        sa.Column("place", sa.Text(), primary_key=True), sa.Column("words_json", sa.Text()),
        sa.Column("kept_at", sa.Text(), nullable=False),
        if_not_exists=True,
    )
    op.create_index("ix_keeps_person", "message_keeps", ["person", "kept_at"], if_not_exists=True)
    op.create_index("ix_keeps_message", "message_keeps", ["message_id"], if_not_exists=True)


def downgrade() -> None:
    op.drop_table("message_keeps")
    op.drop_table("message_todos")
