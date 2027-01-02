"""The transport key a known device's session counts on. No backfill: without one it counts on any road."""
from alembic import op
import sqlalchemy as sa

revision = "20270103_0172"
down_revision = "20270102_0171"
branch_labels = None
depends_on = None
MIGRATION_SAFETY = "additive"
MIGRATION_COMPATIBILITY = "additive"


def upgrade() -> None:
    if "road" not in {column["name"] for column in sa.inspect(op.get_bind()).get_columns("remote_known_devices")}:
        op.add_column("remote_known_devices", sa.Column("road", sa.String()))


def downgrade() -> None:
    # Older writers omit this nullable column; preserve it for a later upgrade.
    pass
