"""Per-Bot mailboxes and binding-scoped friendship and delivery evidence."""
from alembic import op
import sqlalchemy as sa

revision = "20261224_0139"
down_revision = "20261223_0138"
branch_labels = None
depends_on = None
MIGRATION_SAFETY = "additive"
MIGRATION_COMPATIBILITY = "additive"


def upgrade() -> None:
    # A predecessor opening this database must not resume handle-based mail.
    # Change only an existing experimental opt-in; never create one.
    op.execute("UPDATE state_meta SET value_json = '{}' WHERE key = 'experimental.mailbox'")
    op.create_table(
        "mail_names",
        sa.Column("name", sa.String(), primary_key=True),
        sa.Column("bot", sa.String(), nullable=False),
        sa.Column("note", sa.Text(), nullable=False),
        sa.Column("writes_from", sa.Boolean(), nullable=False),
        sa.Column("since", sa.String(), nullable=False),
        sa.Column("closed_at", sa.String()),
        sa.Column("removed", sa.Boolean(), nullable=False),
        sa.Column("generation", sa.String(), nullable=False),
        if_not_exists=True,
    )
    op.create_index("ix_mail_names_open", "mail_names", ["closed_at", "generation"], if_not_exists=True)
    op.create_index("ix_mail_names_bot", "mail_names", ["bot", "closed_at", "writes_from"], if_not_exists=True)
    op.create_table(
        "mail_friends",
        sa.Column("backend_origin", sa.String(), primary_key=True),
        sa.Column("local_instance_id", sa.String(), primary_key=True),
        sa.Column("instance_id", sa.String(), primary_key=True),
        sa.Column("label", sa.String(), nullable=False),
        sa.Column("seal_key", sa.String(), nullable=False),
        sa.Column("sign_key", sa.String(), nullable=False),
        sa.Column("key_id", sa.String(), nullable=False),
        sa.Column("request", sa.String(), nullable=False),
        sa.Column("state", sa.String(), nullable=False),
        if_not_exists=True,
    )
    op.create_index("ix_mail_friends_label", "mail_friends", ["backend_origin", "local_instance_id", "label"],
                    if_not_exists=True)
    if "request" not in {column["name"] for column in sa.inspect(op.get_bind()).get_columns("mail_outbox")}:
        op.add_column("mail_outbox", sa.Column("request", sa.String()))
    if "receipt" not in {column["name"] for column in sa.inspect(op.get_bind()).get_columns("mail_outbox")}:
        op.add_column("mail_outbox", sa.Column("receipt", sa.String()))
    if "receipt" not in {column["name"] for column in sa.inspect(op.get_bind()).get_columns("mail_decisions")}:
        op.add_column("mail_decisions", sa.Column("receipt", sa.String()))
    if "head_time" not in {column["name"] for column in sa.inspect(op.get_bind()).get_columns("mail_decisions")}:
        op.add_column("mail_decisions", sa.Column("head_time", sa.Integer()))
    op.create_index("ix_mail_decisions_letter", "mail_decisions",
                    ["backend_origin", "local_instance_id", "kind", "sender_id", "letter_id"], if_not_exists=True)
    op.create_index("ix_mail_decisions_clock", "mail_decisions",
                    ["backend_origin", "local_instance_id", "head_time"], if_not_exists=True)


def downgrade() -> None:
    # Older versions ignore these tables and nullable columns. Preserve ownership
    # and replay history, and never restore an instance-wide opt-in.
    pass
