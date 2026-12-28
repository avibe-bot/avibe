"""Add Surface links, invitation challenges and credential generations to the device registry."""

from alembic import op
import sqlalchemy as sa

revision = "20261229_0158"
down_revision = "20261228_0157"
branch_labels = None
depends_on = None
MIGRATION_SAFETY = "additive"
MIGRATION_COMPATIBILITY = "additive"


def upgrade() -> None:
    # A pre-cut Session bootstrap can create current model tables before Alembic reaches this revision.
    op.create_table(
        "device_surface_links",
        sa.Column("surface_id", sa.String(), primary_key=True),
        sa.Column("instance_id", sa.String(), nullable=False),
        sa.Column("pairing_epoch", sa.String(), nullable=False),
        sa.Column("owner_subject", sa.String(), nullable=False),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("display_name", sa.String(), nullable=False),
        sa.Column("manifest", sa.Text(), nullable=False),
        sa.Column("bot", sa.String(), nullable=False),
        sa.Column("bot_agent_id", sa.String(), nullable=False),
        sa.Column("generation", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.Integer(), nullable=False),
        sa.Column("last_seen", sa.Integer(), nullable=False),
        sa.Column("revoked_at", sa.Integer()),
        if_not_exists=True,
    )
    op.create_table(
        "device_surface_credentials",
        sa.Column("digest", sa.String(), primary_key=True),
        sa.Column("surface_id", sa.String(), nullable=False),
        sa.Column("generation", sa.Integer(), nullable=False),
        if_not_exists=True,
    )
    op.create_table(
        "device_surface_invitations",
        sa.Column("digest", sa.String(), primary_key=True),
        sa.Column("credential_digest", sa.String(), nullable=False, unique=True),
        sa.Column("instance_id", sa.String(), nullable=False),
        sa.Column("pairing_epoch", sa.String(), nullable=False),
        sa.Column("owner_subject", sa.String(), nullable=False),
        sa.Column("surface_id", sa.String(), nullable=False),
        sa.Column("generation", sa.Integer(), nullable=False),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("display_name", sa.String(), nullable=False),
        sa.Column("bot", sa.String(), nullable=False),
        sa.Column("bot_agent_id", sa.String(), nullable=False),
        sa.Column("expires_at", sa.Integer(), nullable=False),
        if_not_exists=True,
    )
    op.create_table(
        "device_surface_requests",
        sa.Column("surface_id", sa.String(), primary_key=True),
        sa.Column("request_id", sa.String(), primary_key=True),
        sa.Column("payload_digest", sa.String(), nullable=False),
        sa.Column("delivery_id", sa.String()),
        sa.Column("turn_id", sa.String()),
        sa.Column("created_at", sa.Integer(), nullable=False),
        if_not_exists=True,
    )


def downgrade() -> None:
    for name in ("requests", "invitations", "credentials", "links"):
        op.drop_table(f"device_surface_{name}")
    op.execute("DELETE FROM state_meta WHERE key IN ('device_surface.instance.v1', 'device_surface.local_epoch.v1')")
