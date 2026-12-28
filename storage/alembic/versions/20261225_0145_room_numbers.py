"""Share the existing local message counter with partner rooms."""
from alembic import op
import sqlalchemy as sa

revision = "20261225_0145"
down_revision = "20261225_0144"
branch_labels = None
depends_on = None
MIGRATION_SAFETY = "additive"
MIGRATION_COMPATIBILITY = "additive"


def upgrade() -> None:
    if "room_message_id" not in {column["name"] for column in sa.inspect(op.get_bind()).get_columns("agent_messages")}:
        op.add_column("agent_messages", sa.Column("room_message_id", sa.String()))
    if "sender_turn_id" not in {column["name"] for column in sa.inspect(op.get_bind()).get_columns("agent_messages")}:
        op.add_column("agent_messages", sa.Column("sender_turn_id", sa.String()))
    if "call_seq" not in {column["name"] for column in sa.inspect(op.get_bind()).get_columns("agent_messages")}:
        op.add_column("agent_messages", sa.Column("call_seq", sa.Integer()))
    if "operation_key" not in {column["name"] for column in sa.inspect(op.get_bind()).get_columns("agent_messages")}:
        op.add_column("agent_messages", sa.Column("operation_key", sa.String()))
    if "fingerprint" not in {column["name"] for column in sa.inspect(op.get_bind()).get_columns("agent_messages")}:
        op.add_column("agent_messages", sa.Column("fingerprint", sa.String()))
    op.create_index("ix_agent_messages_room", "agent_messages", ["room_message_id", "receiver_session_id"],
                    unique=True, sqlite_where=sa.text("room_message_id IS NOT NULL"), if_not_exists=True)
    op.create_index("ix_agent_messages_turn", "agent_messages", ["sender_turn_id", "number"],
                    sqlite_where=sa.text("sender_turn_id IS NOT NULL"), if_not_exists=True)
    op.create_index("ix_agent_messages_operation", "agent_messages", ["operation_key", "sender_session_id"],
                    sqlite_where=sa.text("operation_key IS NOT NULL"), if_not_exists=True)


def downgrade() -> None:
    # Keep references and the allocator's high-water mark. Old writers omit all five columns.
    pass
