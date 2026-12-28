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
    if "topic" not in {column["name"] for column in sa.inspect(op.get_bind()).get_columns("mail_sending")}:
        op.add_column("mail_sending", sa.Column("topic", sa.String(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("mail_sending") as batch:
        batch.drop_column("topic")
