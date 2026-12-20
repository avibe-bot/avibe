"""Persist the additive message-envelope index used by later open reads."""

from alembic import op
import sqlalchemy as sa

revision = "20261220_0128"
down_revision = "20261220_0127"
branch_labels = None
depends_on = None
MIGRATION_SAFETY = "additive"
MIGRATION_COMPATIBILITY = "additive"


def upgrade() -> None:
    op.create_table(
        "session_envelopes",
        sa.Column("message_id", sa.String(), primary_key=True),
        sa.Column("session_id", sa.String(), nullable=False),
        sa.Column("subject", sa.Text(), nullable=False),
        sa.Column("subject_key", sa.Text(), nullable=False),
        sa.Column("expects", sa.String(), nullable=False),
        sa.Column("when_", sa.String(), nullable=False),
        sa.Column("created_at", sa.String(), nullable=False),
        sa.Column("closed_at", sa.String(), nullable=True),
        sa.Column("closed_by", sa.String(), nullable=True),
        sa.Column("closed_by_message_id", sa.String(), nullable=True),
        if_not_exists=True,
    )
    op.create_index(
        "ix_session_envelopes_open_session",
        "session_envelopes",
        ["session_id", "closed_at", "created_at", "message_id"],
        if_not_exists=True,
    )
    op.create_index(
        "ix_session_envelopes_open_subject",
        "session_envelopes",
        ["session_id", "closed_at", "subject_key", "created_at"],
        if_not_exists=True,
    )
    op.create_index(
        "ix_session_envelopes_open",
        "session_envelopes",
        ["closed_at", "created_at", "message_id"],
        if_not_exists=True,
    )


def downgrade() -> None:
    op.drop_index("ix_session_envelopes_open", table_name="session_envelopes", if_exists=True)
    op.drop_index("ix_session_envelopes_open_subject", table_name="session_envelopes", if_exists=True)
    op.drop_index("ix_session_envelopes_open_session", table_name="session_envelopes", if_exists=True)
    op.drop_table("session_envelopes", if_exists=True)
