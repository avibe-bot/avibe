"""Remember the devices that signed in, beyond their sessions, and the mails still owed about new ones.

Additive only: an older binary leaves both tables alone and keeps writing the activity log without its
new nullable column.
"""

from alembic import op
import sqlalchemy as sa

revision = "20261231_0165"
# 0164 was a journal of room changes that never shipped. Test homes may carry it: the number is not used again.
down_revision = "20261231_0163"
branch_labels = None
depends_on = None
MIGRATION_SAFETY = "additive"
MIGRATION_COMPATIBILITY = "additive"


def upgrade() -> None:
    # A pre-cut Session bootstrap can create current model tables before Alembic reaches this revision.
    op.create_table(
        "remote_known_devices",
        sa.Column("key", sa.String(), primary_key=True),
        sa.Column("binding", sa.String(), nullable=False),
        sa.Column("subject", sa.String(), nullable=False),
        sa.Column("email", sa.String(), nullable=False),
        sa.Column("browser", sa.String()),
        sa.Column("session_id", sa.String()),
        sa.Column("device_id", sa.String(), nullable=False),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("display_name", sa.String()),
        sa.Column("standing", sa.String(), nullable=False),
        sa.Column("recorded", sa.Integer(), nullable=False),
        sa.Column("first_at", sa.Integer(), nullable=False),
        sa.Column("last_seen", sa.Integer(), nullable=False),
        sa.Column("country", sa.String()),
        sa.Column("ip", sa.String()),
        sa.Column("via", sa.String()),
        sa.Column("link_hash", sa.String(), unique=True),
        sa.Column("link_until", sa.Integer()),
        sa.Column("link_used_at", sa.Integer()),
        sa.Column("waits_until", sa.Integer()),
        sa.Column("yes_by", sa.String()),
        sa.Column("yes_device", sa.String()),
        sa.Column("yes_at", sa.Integer()),
        if_not_exists=True,
    )
    op.create_index("ix_rkd_account_browser", "remote_known_devices", ["binding", "subject", "browser"], if_not_exists=True)
    op.create_index("ix_rkd_session", "remote_known_devices", ["session_id"], if_not_exists=True)
    op.create_index("ix_rkd_device", "remote_known_devices", ["binding", "device_id"], if_not_exists=True)
    op.create_index("ix_rkd_seen", "remote_known_devices", ["last_seen"], if_not_exists=True)
    op.create_index("ix_rkd_ended", "remote_known_devices", ["standing", "last_seen"], if_not_exists=True)
    op.create_index("ix_rkd_waits", "remote_known_devices", ["binding", "standing", "waits_until"], if_not_exists=True)
    op.create_index("ix_rkd_browser", "remote_known_devices", ["browser"], if_not_exists=True)
    op.create_table(
        "remote_new_device_mails",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("device_key", sa.String(), nullable=False),
        sa.Column("epoch", sa.String(), nullable=False),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("token", sa.String(), nullable=False),
        sa.Column("rung", sa.Integer(), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.Integer(), nullable=False),
        sa.Column("next_at", sa.Integer(), nullable=False),
        if_not_exists=True,
    )
    op.create_index("ix_remote_new_device_mails_device_key", "remote_new_device_mails", ["device_key"], if_not_exists=True)
    op.create_index("ix_remote_new_device_mails_next_at", "remote_new_device_mails", ["next_at"], if_not_exists=True)
    if "detail" not in {column["name"] for column in sa.inspect(op.get_bind()).get_columns("device_activity_events")}:
        op.add_column("device_activity_events", sa.Column("detail", sa.Text()))


def downgrade() -> None:
    op.drop_column("device_activity_events", "detail")
    op.drop_table("remote_new_device_mails")
    op.drop_table("remote_known_devices")
