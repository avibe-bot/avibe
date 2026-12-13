"""Session-local prompt replacements. No transcript or snapshot backfill."""
from alembic import op
import sqlalchemy as sa

revision = "20261213_0113"
down_revision = "20261213_0112"
branch_labels = None
depends_on = None
MIGRATION_SAFETY = "additive"
MIGRATION_COMPATIBILITY = "additive"


def upgrade() -> None:
    op.create_table(
        "session_prompt_overrides",
        sa.Column("session_id", sa.String(), primary_key=True, nullable=False),
        sa.Column("block_id", sa.String(), primary_key=True, nullable=False),
        sa.Column("action", sa.String(), nullable=False),
        sa.Column("text", sa.Text(), nullable=True),
        sa.Column("created_at", sa.String(), nullable=False),
        if_not_exists=True,
    )


def downgrade() -> None:
    op.drop_table("session_prompt_overrides", if_exists=True)
