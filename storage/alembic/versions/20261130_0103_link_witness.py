"""Bound owner-proof witness selection to the current live pairing."""
from alembic import op

revision = '20261130_0103'
down_revision = '20261129_0102'
branch_labels = None
depends_on = None
MIGRATION_SAFETY = 'additive'
MIGRATION_COMPATIBILITY = 'additive'


def upgrade() -> None:
    op.create_index('ix_dcl_proof_witness', 'device_channel_links',
                    ['binding', 'instance_id', 'pairing_epoch', 'revoked_at', 'last_seen'], if_not_exists=True)


def downgrade() -> None:
    op.drop_index('ix_dcl_proof_witness', table_name='device_channel_links', if_exists=True)
