"""Keep answer display evidence on the envelope, without scanning messages."""
from alembic import op
import sqlalchemy as sa

revision = "20261220_0130"
down_revision = "20261220_0129"
branch_labels = None
depends_on = None
MIGRATION_SAFETY = "additive"
MIGRATION_COMPATIBILITY = "additive"


def upgrade() -> None:
    if "answered_at" not in {column["name"] for column in sa.inspect(op.get_bind()).get_columns("session_envelopes")}:
        op.add_column("session_envelopes", sa.Column("answered_at", sa.String(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("session_envelopes") as batch:
        batch.drop_column("answered_at")
