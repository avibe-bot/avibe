"""The owner's passkeys for letting in a new device, and the questions they are asked.

Additive only: an older binary leaves both tables alone, and the switch means nothing there.
"""

from alembic import op
import sqlalchemy as sa

revision = "20270101_0166"
down_revision = "20261231_0165"
branch_labels = None
depends_on = None
MIGRATION_SAFETY = "additive"
MIGRATION_COMPATIBILITY = "additive"


def upgrade() -> None:
    op.create_table(
        "remote_device_passkeys",
        sa.Column("key", sa.String(), primary_key=True),
        sa.Column("binding", sa.String(), nullable=False),
        sa.Column("subject", sa.String(), nullable=False),
        sa.Column("credential_id", sa.String(), nullable=False),
        sa.Column("public_key", sa.String(), nullable=False),
        sa.Column("alg", sa.Integer(), nullable=False),
        sa.Column("sign_count", sa.Integer(), nullable=False),
        sa.Column("user_handle", sa.String(), nullable=False),
        sa.Column("keeper", sa.String()),
        sa.Column("made_on", sa.String()),
        sa.Column("made_at", sa.Integer(), nullable=False),
        sa.Column("used_at", sa.Integer()),
        if_not_exists=True,
    )
    op.create_index("ix_remote_device_passkeys_binding", "remote_device_passkeys", ["binding"], if_not_exists=True)
    op.create_table(
        "remote_device_passkey_asks",
        sa.Column("about", sa.String(), primary_key=True),
        sa.Column("binding", sa.String(), nullable=False),
        sa.Column("challenge", sa.String()),
        sa.Column("spent", sa.String()),
        sa.Column("browser", sa.String()),
        sa.Column("user_handle", sa.String()),
        sa.Column("until", sa.Integer(), nullable=False),
        sa.Column("wrong", sa.Integer(), nullable=False),
        if_not_exists=True,
    )


def downgrade() -> None:
    op.drop_table("remote_device_passkey_asks")
    op.drop_table("remote_device_passkeys")
