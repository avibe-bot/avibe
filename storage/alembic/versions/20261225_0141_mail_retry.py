"""Private, short-lived envelope for the retry of one outgoing letter."""
from alembic import op
import sqlalchemy as sa

revision = "20261225_0141"
down_revision = "20261225_0140"
branch_labels = None
depends_on = None
MIGRATION_SAFETY = "additive"
MIGRATION_COMPATIBILITY = "additive"


def upgrade() -> None:
    if "sealed" not in {column["name"] for column in sa.inspect(op.get_bind()).get_columns("mail_outbox")}:
        op.add_column("mail_outbox", sa.Column("sealed", sa.LargeBinary()))
    if "sealed_for" not in {column["name"] for column in sa.inspect(op.get_bind()).get_columns("mail_outbox")}:
        op.add_column("mail_outbox", sa.Column("sealed_for", sa.String()))
    if "sealed_at" not in {column["name"] for column in sa.inspect(op.get_bind()).get_columns("mail_outbox")}:
        op.add_column("mail_outbox", sa.Column("sealed_at", sa.String()))


def downgrade() -> None:
    # Old binaries ignore the nullable columns. Keep evidence across a rollback.
    pass
