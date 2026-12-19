"""Record trusted ingress issuance on the exact credential digest."""

from alembic import op
import sqlalchemy as sa

revision = "20261219_0124"
down_revision = "20261218_0123"
branch_labels = None
depends_on = None
MIGRATION_SAFETY = "additive"
MIGRATION_COMPATIBILITY = "additive"


def upgrade() -> None:
    if "secure_issued_at" not in {
        column["name"] for column in sa.inspect(op.get_bind()).get_columns("device_channel_digests")
    }:
        op.add_column("device_channel_digests", sa.Column("secure_issued_at", sa.Integer(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("device_channel_digests") as batch:
        batch.drop_column("secure_issued_at")
