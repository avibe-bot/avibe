"""Independent active-version references, including frozen fork prefixes."""
from alembic import op
import sqlalchemy as sa

revision = "20261213_0112"
down_revision = "20261213_0111"
branch_labels = None
depends_on = None
MIGRATION_SAFETY = "additive"
MIGRATION_COMPATIBILITY = "additive"


def upgrade() -> None:
    op.create_table(
        "context_roots",
        sa.Column("session_id", sa.String(), primary_key=True, nullable=False),
        sa.Column("version_id", sa.String(64), nullable=False),
        sa.Column("event_id", sa.String(), nullable=False),
        sa.Column("source_id", sa.String(), nullable=False),
        if_not_exists=True,
    )
    op.create_index("ix_context_roots_version", "context_roots", ["version_id"], if_not_exists=True)
    op.create_index("ix_context_roots_source", "context_roots", ["source_id"], if_not_exists=True)
    op.create_table(
        "context_display_heads",
        sa.Column("session_id", sa.String(), primary_key=True, nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        if_not_exists=True,
    )
    op.create_table(
        "context_message_epochs",
        sa.Column("message_id", sa.String(), primary_key=True, nullable=False),
        sa.Column("event_id", sa.String(), nullable=False),
        if_not_exists=True,
    )


def downgrade() -> None:
    op.drop_table("context_message_epochs", if_exists=True)
    op.drop_table("context_display_heads", if_exists=True)
    op.drop_table("context_roots", if_exists=True)
