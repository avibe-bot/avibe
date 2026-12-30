"""The files of a letter that came from another Avibe: which it names, until when they can be fetched, and whose they are. Additive, and nothing is filled in."""
from alembic import op
import sqlalchemy as sa

revision = "20261230_0161"
down_revision = "20261229_0160"
branch_labels = None
depends_on = None
MIGRATION_SAFETY = "additive"
MIGRATION_COMPATIBILITY = "additive"


def upgrade() -> None:
    if "enclosed" not in {column["name"] for column in sa.inspect(op.get_bind()).get_columns("mail_letters")}:
        op.add_column("mail_letters", sa.Column("enclosed", sa.Text()))


def downgrade() -> None:
    # An older version neither writes nor reads the column, and shows the end of such a letter as text.
    pass
