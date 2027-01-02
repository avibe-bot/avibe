"""Separate the start of a matter wait from the date of its latest words. No backfill."""
from alembic import op
import sqlalchemy as sa

revision = "20270102_0168"
down_revision = "20261231_0165"
branch_labels = None
depends_on = None
MIGRATION_SAFETY = "additive"
MIGRATION_COMPATIBILITY = "additive"


def upgrade() -> None:
    if "waiting_since" not in {column["name"] for column in sa.inspect(op.get_bind()).get_columns("session_waits")}:
        op.add_column("session_waits", sa.Column("waiting_since", sa.String()))


def downgrade() -> None:
    # Older writers omit this nullable column; preserve it for a later upgrade.
    pass
