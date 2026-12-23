"""Persist the owner's card alongside the existing binding-scoped question."""
from alembic import op
import sqlalchemy as sa

revision = "20261223_0139"
down_revision = "20261223_0138"
branch_labels = None
depends_on = None
MIGRATION_SAFETY = "additive"
MIGRATION_COMPATIBILITY = "additive"


def upgrade() -> None:
    if "bot_handle" not in {column["name"] for column in sa.inspect(op.get_bind()).get_columns("mail_changes")}:
        op.add_column("mail_changes", sa.Column("bot_handle", sa.String(), nullable=True))
    if "placed_at" not in {column["name"] for column in sa.inspect(op.get_bind()).get_columns("mail_changes")}:
        op.add_column("mail_changes", sa.Column("placed_at", sa.String(), nullable=True))
    if "reminded_at" not in {column["name"] for column in sa.inspect(op.get_bind()).get_columns("mail_changes")}:
        op.add_column("mail_changes", sa.Column("reminded_at", sa.String(), nullable=True))
    if "answered_at" not in {column["name"] for column in sa.inspect(op.get_bind()).get_columns("mail_changes")}:
        op.add_column("mail_changes", sa.Column("answered_at", sa.String(), nullable=True))
    if "answer_json" not in {column["name"] for column in sa.inspect(op.get_bind()).get_columns("mail_changes")}:
        op.add_column("mail_changes", sa.Column("answer_json", sa.Text(), nullable=True))
    if "letters" not in {column["name"] for column in sa.inspect(op.get_bind()).get_columns("mail_changes")}:
        op.add_column("mail_changes", sa.Column("letters", sa.Integer(), nullable=True))
    op.create_index("ix_mail_peer_refs_recent", "mail_peer_refs",
                    ["backend_origin", "local_instance_id", "peer_instance_id", "row_id"], if_not_exists=True)
    op.create_index("ix_mail_outbox_recent", "mail_outbox",
                    ["backend_origin", "local_instance_id", "target_id", "state", "queued_at", "row_id"], if_not_exists=True)
    # Exact left prefix of the new index; the predecessor never uses INDEXED BY here.
    op.drop_index("ix_mail_outbox_target", table_name="mail_outbox", if_exists=True)


def downgrade() -> None:
    # Older binaries ignore the additional fields. Don't discard answers or rebuild tables.
    pass
