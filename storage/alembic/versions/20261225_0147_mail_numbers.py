"""Local numbers for new letters only. Do not scan or backfill history."""
from alembic import op
import sqlalchemy as sa

revision = "20261225_0147"
down_revision = "20261225_0146"
branch_labels = None
depends_on = None
MIGRATION_SAFETY = "additive"
MIGRATION_COMPATIBILITY = "additive"


def upgrade() -> None:
    op.create_table(
        "mail_numbers",
        sa.Column("number", sa.Integer(), primary_key=True),
        sa.Column("row_id", sa.Text(), nullable=False, unique=True),
        sa.Column("ended_at", sa.String()),
        if_not_exists=True,
    )
    op.create_index("ix_mail_numbers_ended", "mail_numbers", ["ended_at", "row_id"], if_not_exists=True)


def downgrade() -> None:
    pass
