"""One correspondent's letters by date, and with which partner, for the owner's list of letters. An index only."""
from alembic import op

revision = "20261228_0154"
down_revision = "20261228_0153"
branch_labels = None
depends_on = None
MIGRATION_SAFETY = "additive"
MIGRATION_COMPATIBILITY = "additive"


def upgrade() -> None:
    op.create_index("ix_mail_letters_peer", "mail_letters", ["peer_instance_id", "date", "id", "to_bot", "from_bot"], if_not_exists=True)


def downgrade() -> None:
    op.drop_index("ix_mail_letters_peer", table_name="mail_letters", if_exists=True)
