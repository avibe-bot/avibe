"""Add additive covering index for interrupted Vibey turn recovery lookups."""

from alembic import op

revision = "20261213_0114"
down_revision = "20261213_0113"
branch_labels = None
depends_on = None
MIGRATION_SAFETY = "additive"
MIGRATION_COMPATIBILITY = "additive"


def upgrade() -> None:
    op.create_index(
        "ix_session_turns_vibey_interrupted",
        "session_turns",
        ["terminal_outcome", "backend", "state", "session_id"],
        unique=False,
        if_not_exists=True,
    )


def downgrade() -> None:
    op.drop_index(
        "ix_session_turns_vibey_interrupted",
        table_name="session_turns",
        if_exists=True,
    )
