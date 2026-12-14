"""Record non-iPhone device-channel link kinds without changing v1 tables."""

from alembic import op
import sqlalchemy as sa

revision = "20261214_0116"
down_revision = "20261213_0115"
branch_labels = None
depends_on = None
MIGRATION_SAFETY = "additive"
MIGRATION_COMPATIBILITY = "additive"


def upgrade() -> None:
    op.create_table(
        "device_channel_link_kinds",
        sa.Column("binding", sa.String(), primary_key=True),
        sa.Column("subject", sa.String(), primary_key=True),
        sa.Column("device_id", sa.String(), primary_key=True),
        sa.Column("link_epoch", sa.String(), nullable=False),
        sa.Column("device_kind", sa.String(), nullable=False),
        if_not_exists=True,
    )


def downgrade() -> None:
    op.drop_table("device_channel_link_kinds", if_exists=True)
