"""Seek directly into each live envelope class without crossing answered history."""

from alembic import op
import sqlalchemy as sa

revision = "20261221_0135"
down_revision = "20261221_0134"
branch_labels = None
depends_on = None
MIGRATION_SAFETY = "additive"
MIGRATION_COMPATIBILITY = "additive"


def upgrade() -> None:
    op.create_index(
        "ix_session_envelopes_unanswered", "session_envelopes", ["expects", "created_at", "message_id"],
        sqlite_where=sa.text("closed_at IS NULL AND answered_at IS NULL"), if_not_exists=True,
    )
    op.create_index(
        "ix_session_envelopes_answered", "session_envelopes", ["closed_at", "created_at", "message_id"],
        sqlite_where=sa.text("closed_at IS NULL AND answered_at IS NOT NULL"), if_not_exists=True,
    )
    op.create_index(
        "ix_session_envelopes_asks", "session_envelopes", ["session_id", "created_at", "message_id"],
        sqlite_where=sa.text("closed_at IS NULL AND answered_at IS NULL AND expects='reply'"), if_not_exists=True,
    )


def downgrade() -> None:
    op.drop_index("ix_session_envelopes_asks", table_name="session_envelopes", if_exists=True)
    op.drop_index("ix_session_envelopes_answered", table_name="session_envelopes", if_exists=True)
    op.drop_index("ix_session_envelopes_unanswered", table_name="session_envelopes", if_exists=True)
