"""Letters from and to Avibes that are no friends. Additive, and nothing is filled in."""
from alembic import op
import sqlalchemy as sa

revision = "20261226_0150"
down_revision = "20261226_0149"
branch_labels = None
depends_on = None
MIGRATION_SAFETY = "additive"
MIGRATION_COMPATIBILITY = "additive"


def upgrade() -> None:
    if "stranger" not in {column["name"] for column in sa.inspect(op.get_bind()).get_columns("mail_letters")}:
        op.add_column("mail_letters", sa.Column("stranger", sa.String()))
    if "stranger" not in {column["name"] for column in sa.inspect(op.get_bind()).get_columns("mail_outbox")}:
        op.add_column("mail_outbox", sa.Column("stranger", sa.Boolean()))
    op.create_table(
        "mail_known",
        sa.Column("backend_origin", sa.String(), primary_key=True),
        sa.Column("local_instance_id", sa.String(), primary_key=True),
        sa.Column("bot", sa.String(), primary_key=True),
        sa.Column("who", sa.String(), primary_key=True),
        sa.Column("key_id", sa.String(), nullable=False),
        sa.Column("since", sa.String(), nullable=False),
        if_not_exists=True,
    )


def downgrade() -> None:
    # An older version never reads the new columns and ends a waiting letter to a stranger as withdrawn.
    pass
