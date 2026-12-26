"""Ordinary mail: what its letters say about sender, proof and files. Additive, and nothing is filled in."""
from alembic import op
import sqlalchemy as sa

revision = "20261226_0151"
down_revision = "20261226_0150"
branch_labels = None
depends_on = None
MIGRATION_SAFETY = "additive"
MIGRATION_COMPATIBILITY = "additive"


def upgrade() -> None:
    if "outside" not in {column["name"] for column in sa.inspect(op.get_bind()).get_columns("mail_letters")}:
        op.add_column("mail_letters", sa.Column("outside", sa.Text()))


def downgrade() -> None:
    # An older version neither writes nor reads the column.
    pass
