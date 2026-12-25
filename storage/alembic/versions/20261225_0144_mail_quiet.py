"""Local notification policy; expiry uses the existing sparse private work index."""
from alembic import op
import sqlalchemy as sa

revision = "20261225_0144"
down_revision = "20261225_0143"
branch_labels = None
depends_on = None
MIGRATION_SAFETY = "additive"
MIGRATION_COMPATIBILITY = "additive"


def upgrade() -> None:
    if "blocked_at" not in {column["name"] for column in sa.inspect(op.get_bind()).get_columns("mail_friends")}:
        op.add_column("mail_friends", sa.Column("blocked_at", sa.String()))
    if "quiet" not in {column["name"] for column in sa.inspect(op.get_bind()).get_columns("mail_letters")}:
        op.add_column("mail_letters", sa.Column("quiet", sa.String()))


def downgrade() -> None:
    pass
