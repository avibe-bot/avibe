"""Name the topic a browser hand-over is shown in, when the partner named one. No row is filled in."""
from alembic import op
import sqlalchemy as sa

revision = "20261226_0149"
down_revision = "20261225_0148"
branch_labels = None
depends_on = None
MIGRATION_SAFETY = "additive"
MIGRATION_COMPATIBILITY = "additive"

_TABLES = ("browser_handover_requests", "browser_handover_grants")


def upgrade() -> None:
    for table in _TABLES:
        if "topic_id" not in {column["name"] for column in sa.inspect(op.get_bind()).get_columns(table)}:
            op.add_column(table, sa.Column("topic_id", sa.String()))


def downgrade() -> None:
    # An older version omits the column in its writes and never reads it.
    pass
