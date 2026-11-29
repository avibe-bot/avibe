"""Pin the authority of a Run before it acquires its first Delivery."""
from alembic import op
import sqlalchemy as sa

revision = "20261130_0104"
down_revision = "20261130_0103"
branch_labels = None
depends_on = None
MIGRATION_SAFETY = "additive"
MIGRATION_COMPATIBILITY = "additive"


def upgrade() -> None:
    # Omitted by released writers and visible on pre-upgrade rows without a
    # backfill. New admissions always supply a pin, even for a local caller;
    # SQL NULL is therefore damage, not a reason to apply legacy policy.
    op.add_column("agent_runs", sa.Column("admission_authority_json", sa.Text(), nullable=True,
                                        server_default="legacy_unpinned_v0"))


def downgrade() -> None:
    op.drop_column("agent_runs", "admission_authority_json")
