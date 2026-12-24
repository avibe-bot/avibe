"""Forward-only cron coverage, separate from editable definitions."""
from alembic import op
import sqlalchemy as sa

revision = "20261225_0140"
down_revision = "20261224_0139"
branch_labels = None
depends_on = None
MIGRATION_SAFETY = "additive"
MIGRATION_COMPATIBILITY = "additive"


def upgrade() -> None:
    op.create_table(
        "task_clock",
        sa.Column("definition_id", sa.String(), primary_key=True),
        sa.Column("generation", sa.String(), nullable=False),
        sa.Column("cron", sa.Text(), nullable=False),
        sa.Column("timezone", sa.String(), nullable=False),
        sa.Column("through_utc", sa.String(), nullable=False),
        if_not_exists=True,
    )


def downgrade() -> None:
    op.drop_table("task_clock", if_exists=True)
