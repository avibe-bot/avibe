"""Keep local friendship choices and exchange work across an interrupted delivery."""
from alembic import op
import sqlalchemy as sa

revision = "20261225_0142"
down_revision = "20261225_0141"
branch_labels = None
depends_on = None
MIGRATION_SAFETY = "additive"
MIGRATION_COMPATIBILITY = "additive"


def upgrade() -> None:
    if "entry_id" not in {column["name"] for column in sa.inspect(op.get_bind()).get_columns("mail_friends")}:
        op.add_column("mail_friends", sa.Column("entry_id", sa.String()))
    if "name" not in {column["name"] for column in sa.inspect(op.get_bind()).get_columns("mail_friends")}:
        op.add_column("mail_friends", sa.Column("name", sa.String()))
    if "since" not in {column["name"] for column in sa.inspect(op.get_bind()).get_columns("mail_friends")}:
        op.add_column("mail_friends", sa.Column("since", sa.String()))
    if "added_by" not in {column["name"] for column in sa.inspect(op.get_bind()).get_columns("mail_friends")}:
        op.add_column("mail_friends", sa.Column("added_by", sa.String()))
    if "note" not in {column["name"] for column in sa.inspect(op.get_bind()).get_columns("mail_friends")}:
        op.add_column("mail_friends", sa.Column("note", sa.Text()))
    if "key_changed" not in {column["name"] for column in sa.inspect(op.get_bind()).get_columns("mail_friends")}:
        op.add_column("mail_friends", sa.Column("key_changed", sa.String()))
    if "same_owner" not in {column["name"] for column in sa.inspect(op.get_bind()).get_columns("mail_friends")}:
        op.add_column("mail_friends", sa.Column("same_owner", sa.Boolean()))
    if "nickname" not in {column["name"] for column in sa.inspect(op.get_bind()).get_columns("mail_friends")}:
        op.add_column("mail_friends", sa.Column("nickname", sa.String()))
    if "display_name" not in {column["name"] for column in sa.inspect(op.get_bind()).get_columns("mail_friends")}:
        op.add_column("mail_friends", sa.Column("display_name", sa.String()))
    if "remark" not in {column["name"] for column in sa.inspect(op.get_bind()).get_columns("mail_friends")}:
        op.add_column("mail_friends", sa.Column("remark", sa.String()))
    if "asked_us" not in {column["name"] for column in sa.inspect(op.get_bind()).get_columns("mail_friends")}:
        op.add_column("mail_friends", sa.Column("asked_us", sa.Boolean()))
    if "proposal_bot" not in {column["name"] for column in sa.inspect(op.get_bind()).get_columns("mail_friends")}:
        op.add_column("mail_friends", sa.Column("proposal_bot", sa.String()))
    if "key_since" not in {column["name"] for column in sa.inspect(op.get_bind()).get_columns("mail_pins")}:
        op.add_column("mail_pins", sa.Column("key_since", sa.String()))
    op.create_index("ix_mail_friends_entry", "mail_friends", ["backend_origin", "local_instance_id", "entry_id"],
                    if_not_exists=True)
    op.create_index("ix_mail_friends_state", "mail_friends", ["backend_origin", "local_instance_id", "state", "since"],
                    if_not_exists=True)
    op.create_table(
        "mail_friend_work",
        sa.Column("id", sa.String(), nullable=False, unique=True),
        sa.Column("backend_origin", sa.String(), primary_key=True),
        sa.Column("local_instance_id", sa.String(), primary_key=True),
        sa.Column("kind", sa.String(), primary_key=True),
        sa.Column("slot", sa.String(), primary_key=True),
        sa.Column("created_at", sa.String(), nullable=False),
        sa.Column("due_at", sa.String()),
        sa.Column("payload_json", sa.Text(), nullable=False),
        if_not_exists=True,
    )
    op.create_index("ix_mail_friend_work_due", "mail_friend_work", ["backend_origin", "local_instance_id", "kind", "due_at"],
                    if_not_exists=True)


def downgrade() -> None:
    # A previous binary must not destroy the friendship or pending work.
    pass
