"""Ordinary mail that goes out: a new, empty table. And an index by which an answer finds its letter."""
import sqlalchemy as sa
from alembic import op

revision = "20261228_0156"
down_revision = "20261228_0155"
branch_labels = None
depends_on = None
MIGRATION_SAFETY = "additive"
MIGRATION_COMPATIBILITY = "additive"


def upgrade() -> None:
    op.create_table(
        "mail_sending",
        sa.Column("row_id", sa.String(), primary_key=True),
        sa.Column("letter_id", sa.String(), nullable=False, unique=True),
        sa.Column("backend_origin", sa.String(), nullable=False),
        sa.Column("local_instance_id", sa.String(), nullable=False),
        sa.Column("pairing_epoch", sa.String(), nullable=False),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("label", sa.String(), nullable=False),
        sa.Column("display", sa.String(), nullable=False),
        sa.Column("refs_json", sa.Text(), nullable=False),
        sa.Column("files_json", sa.Text(), nullable=False),
        sa.Column("digest", sa.String(), nullable=False),
        sa.Column("signature", sa.Text()),
        sa.Column("signed", sa.Boolean()),
        sa.Column("state", sa.String(), nullable=False),
        sa.Column("reason", sa.String()),
        sa.Column("change", sa.Integer()),
        sa.Column("tries", sa.Integer(), nullable=False),
        sa.Column("due_at", sa.String(), nullable=False),
        sa.Column("until", sa.String(), nullable=False),
        sa.Column("approved_at", sa.String()),
        if_not_exists=True,
    )
    op.create_index("ix_mail_letters_wire", "mail_letters", ["peer_message_id"], sqlite_where=sa.text("peer_message_id IS NOT NULL"), if_not_exists=True)
    op.create_index("ix_mail_sending_until", "mail_sending", ["until"], if_not_exists=True)


def downgrade() -> None:
    op.drop_index("ix_mail_letters_wire", table_name="mail_letters", if_exists=True)
    op.drop_table("mail_sending", if_exists=True)
