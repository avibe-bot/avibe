"""Name the room of an input beside the Session whose Turn takes it. No history is read or filled in."""
from alembic import op
import sqlalchemy as sa

revision = "20261225_0148"
down_revision = "20261225_0147"
branch_labels = None
depends_on = None
MIGRATION_SAFETY = "additive"
MIGRATION_COMPATIBILITY = "additive"


def upgrade() -> None:
    if "room_id" not in {column["name"] for column in sa.inspect(op.get_bind()).get_columns("message_deliveries")}:
        op.add_column("message_deliveries", sa.Column("room_id", sa.String()))


def downgrade() -> None:
    # An older version omits the column in its writes and never reads it.
    pass
