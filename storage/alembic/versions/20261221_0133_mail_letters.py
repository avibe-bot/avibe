"""Store local letters separately from messages and transcript projections."""

from alembic import op
import sqlalchemy as sa

revision = "20261221_0133"
down_revision = "20261221_0131"
branch_labels = None
depends_on = None
MIGRATION_SAFETY = "additive"
MIGRATION_COMPATIBILITY = "additive"


def upgrade() -> None:
    op.create_table(
        "mail_letters",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("message_id", sa.String(), nullable=False, unique=True),
        sa.Column("in_reply_to", sa.String()),
        sa.Column("thread_id", sa.String(), nullable=False),
        sa.Column("from_addr", sa.String(), nullable=False),
        sa.Column("to_addr", sa.String(), nullable=False),
        sa.Column("from_bot", sa.String(), nullable=False),
        sa.Column("to_bot", sa.String(), nullable=False),
        sa.Column("subject", sa.Text(), nullable=False),
        sa.Column("date", sa.String(), nullable=False),
        sa.Column("hops", sa.Integer(), nullable=False),
        sa.Column("size_bytes", sa.Integer(), nullable=False),
        sa.Column("content_type", sa.String(), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("headers_json", sa.Text(), nullable=False),
        sa.Column("route", sa.String(), nullable=False),
        sa.Column("verified", sa.String(), nullable=False),
        sa.Column("read_at", sa.String()),
        sa.Column("read_by_session", sa.String()),
        sa.Column("created_at", sa.String(), nullable=False),
        if_not_exists=True,
    )
    op.create_index("ix_mail_letters_unread", "mail_letters", ["to_bot", "read_at", "date", "id"], if_not_exists=True)
    op.create_index("ix_mail_letters_inbox", "mail_letters", ["to_bot", "date", "id"], if_not_exists=True)
    op.create_index("ix_mail_letters_sent", "mail_letters", ["from_bot", "date", "id"], if_not_exists=True)
    op.create_index("ix_mail_letters_thread", "mail_letters", ["thread_id"], if_not_exists=True)
    op.create_index("ix_mail_letters_reads", "mail_letters", ["read_by_session", "read_at"], if_not_exists=True)
    op.create_index("ix_mail_letters_date", "mail_letters", ["date", "id"], if_not_exists=True)


def downgrade() -> None:
    op.drop_table("mail_letters", if_exists=True)
