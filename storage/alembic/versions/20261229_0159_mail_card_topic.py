"""The topic in which the card of a mail stands that waits for its user."""
from alembic import op
import sqlalchemy as sa

revision = "20261229_0159"
down_revision = "20261229_0158"
branch_labels = None
depends_on = None
MIGRATION_SAFETY = "additive"
MIGRATION_COMPATIBILITY = "additive"


def upgrade() -> None:
    # A database made from the models has it already.
    if "topic" not in {row[1] for row in op.get_bind().exec_driver_sql("PRAGMA table_info(mail_sending)")}:
        op.add_column("mail_sending", sa.Column("topic", sa.String()))


def downgrade() -> None:
    op.drop_column("mail_sending", "topic")
