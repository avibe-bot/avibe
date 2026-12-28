"""Add the compact copy of what messages say, for a search by any word.

Both tables are created empty; post-readiness maintenance fills the copy. The database itself keeps it in step, in the
transaction of the message, so no writer can forget it and an older binary keeps it right too. That binary's guarded
query closes every ``message_search_*`` table where a partner has returned to a save point; hence the name.
"""

from alembic import op
import sqlalchemy as sa

revision = "20261227_0152"
down_revision = "20261226_0151"
branch_labels = None
depends_on = None
MIGRATION_SAFETY = "additive"
MIGRATION_COMPATIBILITY = "additive"


def upgrade() -> None:
    op.create_table(
        "message_search_words",
        sa.Column("id", sa.Integer(), primary_key=True, nullable=False),
        sa.Column("message_id", sa.Text(), nullable=False, unique=True),
        sa.Column("text", sa.Text(), nullable=False),
        if_not_exists=True,
    )
    op.create_table(
        "message_search_words_state",
        sa.Column("id", sa.Integer(), primary_key=True, nullable=False),
        sa.Column("cursor", sa.Text(), nullable=True),
        sa.Column("ready", sa.Integer(), nullable=False, server_default="0"),
        if_not_exists=True,
    )
    op.execute("""CREATE TRIGGER IF NOT EXISTS message_search_words_insert AFTER INSERT ON messages BEGIN
        DELETE FROM message_search_words WHERE message_id = new.id;
        INSERT INTO message_search_words (message_id, text) SELECT new.id, new.content_text WHERE new.content_text != '';
    END""")
    op.execute("""CREATE TRIGGER IF NOT EXISTS message_search_words_update AFTER UPDATE OF id, content_text ON messages
        WHEN old.id IS NOT new.id OR old.content_text IS NOT new.content_text BEGIN
        DELETE FROM message_search_words WHERE message_id IN (old.id, new.id);
        INSERT INTO message_search_words (message_id, text) SELECT new.id, new.content_text WHERE new.content_text != '';
    END""")
    op.execute("""CREATE TRIGGER IF NOT EXISTS message_search_words_delete AFTER DELETE ON messages BEGIN
        DELETE FROM message_search_words WHERE message_id = old.id;
    END""")


def downgrade() -> None:
    # The copy is thrown away. Triggers first: they write to the table.
    op.execute("DROP TRIGGER message_search_words_insert")
    op.execute("DROP TRIGGER message_search_words_update")
    op.execute("DROP TRIGGER message_search_words_delete")
    op.drop_table("message_search_words_state")
    op.drop_table("message_search_words")
