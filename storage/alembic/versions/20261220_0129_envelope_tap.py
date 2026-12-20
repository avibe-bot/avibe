"""Seek the latest linked tap without walking a Session's transcript."""
from alembic import op
import sqlalchemy as sa

revision = "20261220_0129"
down_revision = "20261220_0128"
branch_labels = None
depends_on = None
MIGRATION_SAFETY = "additive"
MIGRATION_COMPATIBILITY = "additive"


def upgrade() -> None:
    op.create_index(
        "ix_messages_envelope_tap", "messages",
        [sa.text("CASE WHEN json_valid(metadata_json) THEN json_extract(metadata_json,'$.quick_reply_for') END"),
         "session_id", sa.text("coalesce(delivered_at,created_at)")],
        unique=False, if_not_exists=True,
        sqlite_where=sa.text("author='user' AND CASE WHEN json_valid(metadata_json) THEN json_extract(metadata_json,'$.quick_reply_for') END IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("ix_messages_envelope_tap", table_name="messages", if_exists=True)
