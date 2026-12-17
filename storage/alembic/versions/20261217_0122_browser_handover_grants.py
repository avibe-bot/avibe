"""Store browser consent and its execution owner independently of transport."""

from alembic import op
import sqlalchemy as sa

revision = "20261217_0122"
down_revision = "20261217_0121"
branch_labels = None
depends_on = None
MIGRATION_SAFETY = "additive"
MIGRATION_COMPATIBILITY = "additive"


def upgrade() -> None:
    op.create_table(
        "browser_handover_grants",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("request_id", sa.String(), nullable=False, unique=True),
        sa.Column("device_id", sa.String(), nullable=False),
        sa.Column("link_epoch", sa.String(), nullable=False),
        sa.Column("account_id", sa.String(), nullable=False),
        sa.Column("account_session_id", sa.String(), nullable=False),
        sa.Column("binding_id", sa.String(), nullable=False),
        sa.Column("instance_id", sa.String(), nullable=False),
        sa.Column("pairing_epoch", sa.String(), nullable=False),
        sa.Column("key_fingerprint", sa.String(), nullable=False),
        sa.Column("nonce_digest", sa.String(), nullable=False),
        sa.Column("session_id", sa.String(), nullable=False),
        sa.Column("root_turn_id", sa.String(), nullable=False),
        sa.Column("owner_turn_id", sa.String(), nullable=False),
        sa.Column("wait_started_at", sa.String(), nullable=True),
        sa.Column("revision", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("ended_reason", sa.String(), nullable=True),
        sa.Column("ended_at", sa.Integer(), nullable=True),
        if_not_exists=True,
    )
    op.create_index("ix_browser_handover_grants_device", "browser_handover_grants",
                    ["device_id", "ended_reason"], if_not_exists=True)
    op.create_index("ix_browser_handover_grants_session", "browser_handover_grants",
                    ["session_id", "ended_reason"], if_not_exists=True)
    op.create_index("ix_browser_handover_grants_link", "browser_handover_grants",
                    ["link_epoch", "ended_reason"], if_not_exists=True)
    op.create_index("ix_browser_handover_grants_owner", "browser_handover_grants",
                    ["owner_turn_id", "ended_reason"], if_not_exists=True)
    op.create_table(
        "browser_handover_successors",
        sa.Column("hold_id", sa.String(), primary_key=True),
        sa.Column("definition_id", sa.String(), primary_key=True),
        sa.Column("reference", sa.Text(), primary_key=True),
        if_not_exists=True,
    )
    op.create_index(
        "ix_browser_handover_successors_definition", "browser_handover_successors", ["definition_id", "hold_id"],
        if_not_exists=True,
    )


def downgrade() -> None:
    op.drop_table("browser_handover_successors")
    op.drop_table("browser_handover_grants")
