"""Find the day's completed Sessions without reading historical Turns."""

from alembic import op

revision = "20261221_0131"
down_revision = "20261220_0130"
branch_labels = None
depends_on = None
MIGRATION_SAFETY = "additive"
MIGRATION_COMPATIBILITY = "additive"


def upgrade() -> None:
    op.create_index("ix_session_turns_terminal_session", "session_turns", ["terminal_at", "session_id"], if_not_exists=True)


def downgrade() -> None:
    op.drop_index("ix_session_turns_terminal_session", table_name="session_turns", if_exists=True)
