"""Name the topic a browser hand-over is shown in, when the partner named one. No row is filled in."""
from alembic import op
import sqlalchemy as sa

revision = "20261226_0149"
down_revision = "20261225_0148"
branch_labels = None
depends_on = None
MIGRATION_SAFETY = "additive"
MIGRATION_COMPATIBILITY = "additive"


def upgrade() -> None:
    if "topic_id" not in {column["name"] for column in sa.inspect(op.get_bind()).get_columns("browser_handover_requests")}:
        op.add_column("browser_handover_requests", sa.Column("topic_id", sa.String()))
    if "topic_id" not in {column["name"] for column in sa.inspect(op.get_bind()).get_columns("browser_handover_grants")}:
        op.add_column("browser_handover_grants", sa.Column("topic_id", sa.String()))


def downgrade() -> None:
    # An older version omits the column in its writes and never reads it.
    pass
