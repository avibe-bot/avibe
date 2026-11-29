"""Expand registry authority without enrolling a device or activating delivery."""
from alembic import op
import sqlalchemy as sa

revision = "20261129_0102"
down_revision = "20261127_0101"
branch_labels = None
depends_on = None
MIGRATION_SAFETY = "additive"
MIGRATION_COMPATIBILITY = "additive"


def upgrade() -> None:
    op.create_table(
        "device_channel_observations",
        sa.Column("binding", sa.String(), primary_key=True),
        sa.Column("instance_id", sa.String(), primary_key=True),
        sa.Column("issued", sa.Integer(), nullable=False),
        sa.Column("applied", sa.Integer(), nullable=False),
        sa.Column("subject", sa.String()),
        sa.Column("pairing_epoch", sa.String()),
        if_not_exists=True,
    )
    op.create_table(
        "device_channel_links",
        sa.Column("binding", sa.String(), primary_key=True),
        sa.Column("subject", sa.String(), primary_key=True),
        sa.Column("device_id", sa.String(), primary_key=True),
        sa.Column("instance_id", sa.String(), nullable=False),
        sa.Column("pairing_epoch", sa.String(), nullable=False),
        sa.Column("epoch", sa.String(), nullable=False, unique=True),
        sa.Column("credential_hash", sa.String(), unique=True),
        sa.Column("last_seen", sa.Integer(), nullable=False),
        sa.Column("revoked_at", sa.Integer()),
        sa.Column("manifest", sa.Text()),
        sa.Column("display_name", sa.String()),
        sa.Column("health_device_id", sa.String(), unique=True),
        sa.Column("grant_revision", sa.Integer(), nullable=False),
        sa.Column("grant_id", sa.String(), unique=True),
        sa.Column("poll_id", sa.String()),
        sa.Column("poll_until", sa.Integer()),
        if_not_exists=True,
    )
    op.create_index("ix_dcl_idle", "device_channel_links", ["revoked_at", "last_seen"], if_not_exists=True)
    op.create_table(
        "device_channel_digests",
        sa.Column("digest", sa.String(), primary_key=True),
        sa.Column("adoption_id", sa.String(), unique=True),
        sa.Column("admission_hash", sa.String(), unique=True),
        sa.Column("state", sa.String(), nullable=False),
        if_not_exists=True,
    )
    op.create_table(
        "device_channel_codes",
        sa.Column("issuer_sid", sa.String(), primary_key=True),
        sa.Column("kind", sa.String(), primary_key=True),
        sa.Column("digest", sa.String(), unique=True),
        sa.Column("challenge", sa.String()),
        sa.Column("binding", sa.String(), nullable=False),
        sa.Column("subject", sa.String(), nullable=False),
        sa.Column("device_id", sa.String(), nullable=False),
        sa.Column("instance_id", sa.String(), nullable=False),
        sa.Column("pairing_epoch", sa.String(), nullable=False),
        sa.Column("epoch", sa.String()),
        sa.Column("prior_digest", sa.String()),
        sa.Column("request_id", sa.String()),
        sa.Column("grant_revision", sa.Integer()),
        sa.Column("scope_digest", sa.String()),
        sa.Column("expires_at", sa.Integer(), nullable=False),
        sa.Column("window_start", sa.Integer(), nullable=False),
        sa.Column("issued", sa.Integer(), nullable=False),
        if_not_exists=True,
    )
    op.create_index("ix_dcc_device", "device_channel_codes", ["binding", "subject", "device_id"], if_not_exists=True)
    op.create_index("ix_dcc_expiry", "device_channel_codes", ["expires_at"], if_not_exists=True)


def downgrade() -> None:
    op.drop_table("device_channel_observations", if_exists=True)
    op.drop_table("device_channel_digests", if_exists=True)
    op.drop_table("device_channel_codes", if_exists=True)
    op.drop_table("device_channel_links", if_exists=True)
