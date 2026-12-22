"""Private peer-mail state. Do not scan or rewrite existing letters on upgrade."""
from alembic import op
import sqlalchemy as sa

revision = "20261223_0138"
down_revision = "20261222_0137"
branch_labels = None
depends_on = None
MIGRATION_SAFETY = "additive"
MIGRATION_COMPATIBILITY = "additive"


def upgrade() -> None:
    if "peer_instance_id" not in {column["name"] for column in sa.inspect(op.get_bind()).get_columns("mail_letters")}:
        op.add_column("mail_letters", sa.Column("peer_instance_id", sa.String(), nullable=True))
    if "peer_message_id" not in {column["name"] for column in sa.inspect(op.get_bind()).get_columns("mail_letters")}:
        op.add_column("mail_letters", sa.Column("peer_message_id", sa.String(), nullable=True))
    if "claimed_date" not in {column["name"] for column in sa.inspect(op.get_bind()).get_columns("mail_letters")}:
        op.add_column("mail_letters", sa.Column("claimed_date", sa.String(), nullable=True))
    op.create_table(
        "mail_pins",
        sa.Column("backend_origin", sa.String(), primary_key=True),
        sa.Column("local_instance_id", sa.String(), primary_key=True),
        sa.Column("instance_id", sa.String(), primary_key=True),
        sa.Column("label", sa.String(), nullable=False),
        sa.Column("seal_key", sa.String(), nullable=False),
        sa.Column("sign_key", sa.String(), nullable=False),
        sa.Column("key_id", sa.String(), nullable=False),
        if_not_exists=True,
    )
    op.create_table(
        "mail_addresses",
        sa.Column("backend_origin", sa.String(), primary_key=True),
        sa.Column("local_instance_id", sa.String(), primary_key=True),
        sa.Column("label", sa.String(), primary_key=True),
        sa.Column("instance_id", sa.String(), nullable=False),
        if_not_exists=True,
    )
    op.create_table(
        "mail_retired_keys",
        sa.Column("backend_origin", sa.String(), primary_key=True),
        sa.Column("local_instance_id", sa.String(), primary_key=True),
        sa.Column("instance_id", sa.String(), primary_key=True),
        sa.Column("half", sa.String(), primary_key=True),
        sa.Column("public_key", sa.String(), primary_key=True),
        if_not_exists=True,
    )
    op.create_table(
        "mail_peer_refs",
        sa.Column("row_id", sa.String(), primary_key=True),
        sa.Column("backend_origin", sa.String(), nullable=False),
        sa.Column("local_instance_id", sa.String(), nullable=False),
        sa.Column("peer_instance_id", sa.String(), nullable=False),
        sa.Column("wire_id", sa.String(), nullable=False),
        if_not_exists=True,
    )
    op.create_index("ix_mail_peer_refs_wire", "mail_peer_refs",
                    ["backend_origin", "local_instance_id", "peer_instance_id", "wire_id"], if_not_exists=True)
    op.create_table(
        "mail_changes",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("backend_origin", sa.String(), nullable=False),
        sa.Column("local_instance_id", sa.String(), nullable=False),
        sa.Column("instance_id", sa.String(), nullable=False),
        sa.Column("label", sa.String(), nullable=False),
        sa.Column("moved_label", sa.String()),
        sa.Column("state", sa.String(), nullable=False),
        sa.Column("change_json", sa.Text(), nullable=False),
        if_not_exists=True,
    )
    op.create_index("ix_mail_changes_instance", "mail_changes",
                    ["backend_origin", "local_instance_id", "state", "instance_id"], if_not_exists=True)
    op.create_index("ix_mail_changes_moved", "mail_changes",
                    ["backend_origin", "local_instance_id", "state", "moved_label"], if_not_exists=True)
    op.create_table(
        "mail_outbox",
        sa.Column("letter_id", sa.String(), primary_key=True),
        sa.Column("row_id", sa.String(), nullable=False, unique=True),
        sa.Column("queued_at", sa.String(), nullable=False),
        sa.Column("accepted_at", sa.String()),
        sa.Column("backend_origin", sa.String()),
        sa.Column("local_instance_id", sa.String()),
        sa.Column("peer_json", sa.Text()),
        sa.Column("target_id", sa.String()),
        sa.Column("target_label", sa.String()),
        sa.Column("wire_parent", sa.String()),
        sa.Column("wire_thread", sa.String()),
        sa.Column("state", sa.String(), nullable=False),
        sa.Column("reason", sa.String()),
        sa.Column("change_json", sa.Text()),
        if_not_exists=True,
    )
    op.create_index("ix_mail_outbox_state", "mail_outbox",
                    ["backend_origin", "local_instance_id", "state", "row_id"], if_not_exists=True)
    op.create_table(
        "mail_held",
        sa.Column("backend_origin", sa.String(), primary_key=True),
        sa.Column("local_instance_id", sa.String(), primary_key=True),
        sa.Column("recipient_key_id", sa.String(), primary_key=True),
        sa.Column("sender_id", sa.String(), primary_key=True),
        sa.Column("letter_id", sa.String(), primary_key=True),
        sa.Column("sealed", sa.LargeBinary(), nullable=False),
        sa.Column("change_json", sa.Text(), nullable=False),
        sa.Column("label", sa.String(), nullable=False),
        sa.Column("state", sa.String(), nullable=False),
        sa.Column("arrived_at", sa.String(), nullable=False),
        if_not_exists=True,
    )
    op.create_index("ix_mail_held_sender", "mail_held",
                    ["backend_origin", "local_instance_id", "sender_id"], if_not_exists=True)
    op.create_index("ix_mail_held_expiry", "mail_held",
                    ["backend_origin", "local_instance_id", "state", "arrived_at"], if_not_exists=True)
    op.create_table(
        "mail_open_limits",
        sa.Column("backend_origin", sa.String(), primary_key=True),
        sa.Column("local_instance_id", sa.String(), primary_key=True),
        sa.Column("kind", sa.String(), primary_key=True),
        sa.Column("entry_id", sa.String(), primary_key=True),
        sa.Column("expires_at", sa.String(), nullable=False),
        if_not_exists=True,
    )
    op.create_index("ix_mail_open_limits_expiry", "mail_open_limits",
                    ["backend_origin", "local_instance_id", "kind", "expires_at"], if_not_exists=True)
    op.create_table(
        "mail_decisions",
        sa.Column("backend_origin", sa.String(), primary_key=True),
        sa.Column("recipient_key_id", sa.String(), primary_key=True),
        sa.Column("kind", sa.Integer(), primary_key=True),
        sa.Column("sender_id", sa.String(), primary_key=True),
        sa.Column("letter_id", sa.String(), primary_key=True),
        sa.Column("local_instance_id", sa.String(), nullable=False),
        sa.Column("action", sa.String(), nullable=False),
        sa.Column("reason", sa.String()),
        sa.Column("row_id", sa.String()),
        sa.Column("sender_key_id", sa.String(), nullable=False),
        sa.Column("charged_at", sa.String()),
        if_not_exists=True,
    )
    op.create_index("ix_mail_decisions_arrivals", "mail_decisions",
                    ["backend_origin", "local_instance_id", "sender_id", "sender_key_id", "charged_at"], if_not_exists=True)
    op.create_index("ix_mail_decisions_drops", "mail_decisions",
                    ["backend_origin", "local_instance_id", "action", "sender_id"], if_not_exists=True)


def downgrade() -> None:
    op.drop_table("mail_decisions", if_exists=True)
    op.drop_table("mail_open_limits", if_exists=True)
    op.drop_table("mail_held", if_exists=True)
    op.drop_table("mail_outbox", if_exists=True)
    op.drop_table("mail_changes", if_exists=True)
    op.drop_table("mail_peer_refs", if_exists=True)
    op.drop_table("mail_retired_keys", if_exists=True)
    op.drop_table("mail_addresses", if_exists=True)
    op.drop_table("mail_pins", if_exists=True)
    with op.batch_alter_table("mail_letters") as batch:
        batch.drop_column("claimed_date")
        batch.drop_column("peer_message_id")
        batch.drop_column("peer_instance_id")
