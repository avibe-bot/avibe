"""Bind local browser links to the current cloud registration and extension session."""

from alembic import op
import sqlalchemy as sa

revision = "20261215_0119"
down_revision = "20261215_0118"
branch_labels = None
depends_on = None
MIGRATION_SAFETY = "additive"
MIGRATION_COMPATIBILITY = "additive"


def upgrade() -> None:
    op.create_table(
        "browser_account_links",
        sa.Column("link_epoch", sa.String(), primary_key=True),
        sa.Column("binding_id", sa.String(), nullable=False),
        sa.Column("account_session_id", sa.String(), nullable=False),
        if_not_exists=True,
    )


def downgrade() -> None:
    op.drop_table("browser_account_links")
