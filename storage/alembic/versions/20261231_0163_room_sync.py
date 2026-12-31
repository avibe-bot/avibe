"""Journal room invalidations, without reading or rewriting any existing history."""

from alembic import op
import sqlalchemy as sa

revision = "20261231_0163"
down_revision = "20261230_0162"
branch_labels = None
depends_on = None
MIGRATION_SAFETY = "additive"
MIGRATION_COMPATIBILITY = "additive"


def upgrade() -> None:
    op.create_table(
        "sync_state",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("incarnation", sa.Text(), nullable=False),
        sa.Column("floor_seq", sa.Integer(), nullable=False),
        if_not_exists=True,
    )
    op.create_table(
        "sync_changes",
        sa.Column("seq", sa.Integer(), primary_key=True),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("session_id", sa.Text()),
        sa.Column("entity_id", sa.Text()),
        sa.Column("message_type", sa.Text()),
        sa.Column("changed_at", sa.Integer(), nullable=False),
        sqlite_autoincrement=True,
        if_not_exists=True,
    )
    op.create_index("ix_sync_session_seq", "sync_changes", ["session_id", "seq"], if_not_exists=True)
    op.create_index("ix_sync_latest", "sync_changes", ["session_id", "entity_id", "kind", "message_type"], if_not_exists=True)
    op.execute("INSERT OR IGNORE INTO sync_state VALUES (1, lower(hex(randomblob(16))), 0)")
    op.execute("""CREATE TRIGGER IF NOT EXISTS sync_latest AFTER INSERT ON sync_changes BEGIN
        DELETE FROM sync_changes WHERE session_id IS new.session_id AND entity_id IS new.entity_id AND kind =
        new.kind AND message_type IS new.message_type AND seq < new.seq;
    END""")
    op.execute("""CREATE TRIGGER IF NOT EXISTS sync_message_insert AFTER INSERT ON messages BEGIN
        INSERT INTO sync_changes (kind, session_id, entity_id, message_type, changed_at) VALUES ('message',
        new.session_id, new.id, new.type, CAST(strftime('%s','now') AS INTEGER));
    END""")
    op.execute("""CREATE TRIGGER IF NOT EXISTS sync_message_update AFTER UPDATE OF id, session_id, scope_id, type,
        platform, author, author_id, author_name, source, native_message_id, parent_native_message_id,
        content_text, content_json, metadata_json, created_at, delivered_at ON messages BEGIN
        INSERT INTO sync_changes (kind, session_id, entity_id, message_type, changed_at) VALUES ('message',
        new.session_id, new.id, new.type, CAST(strftime('%s','now') AS INTEGER));
    END""")
    op.execute("""CREATE TRIGGER IF NOT EXISTS sync_message_move AFTER UPDATE OF id, session_id, type ON messages WHEN
        old.session_id IS NOT new.session_id OR old.id IS NOT new.id OR old.type IS NOT new.type BEGIN
        INSERT INTO sync_changes (kind, session_id, entity_id, message_type, changed_at) VALUES ('message',
        old.session_id, old.id, old.type, CAST(strftime('%s','now') AS INTEGER));
    END""")
    op.execute("""CREATE TRIGGER IF NOT EXISTS sync_message_delete AFTER DELETE ON messages BEGIN
        INSERT INTO sync_changes (kind, session_id, entity_id, message_type, changed_at) VALUES ('message',
        old.session_id, old.id, old.type, CAST(strftime('%s','now') AS INTEGER));
    END""")
    op.execute("""CREATE TRIGGER IF NOT EXISTS sync_session_insert AFTER INSERT ON agent_sessions BEGIN
        INSERT INTO sync_changes (kind, session_id, entity_id, message_type, changed_at) VALUES ('session',
        new.id, NULL, NULL, CAST(strftime('%s','now') AS INTEGER));
    END""")
    op.execute("""CREATE TRIGGER IF NOT EXISTS sync_session_update AFTER UPDATE OF id, scope_id, agent_id, agent_name,
        agent_backend, agent_variant, model, reasoning_effort, session_anchor, workdir,
        native_session_id, title, status, visibility, pinned, agent_status, metadata_json, created_at,
        updated_at, last_active_at ON agent_sessions BEGIN
        INSERT INTO sync_changes (kind, session_id, entity_id, message_type, changed_at) VALUES ('session',
        new.id, NULL, NULL, CAST(strftime('%s','now') AS INTEGER));
    END""")
    op.execute("""CREATE TRIGGER IF NOT EXISTS sync_session_delete AFTER DELETE ON agent_sessions BEGIN
        INSERT INTO sync_changes (kind, session_id, entity_id, message_type, changed_at) VALUES ('session',
        old.id, NULL, NULL, CAST(strftime('%s','now') AS INTEGER));
    END""")


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS sync_session_delete")
    op.execute("DROP TRIGGER IF EXISTS sync_session_update")
    op.execute("DROP TRIGGER IF EXISTS sync_session_insert")
    op.execute("DROP TRIGGER IF EXISTS sync_message_delete")
    op.execute("DROP TRIGGER IF EXISTS sync_message_move")
    op.execute("DROP TRIGGER IF EXISTS sync_message_update")
    op.execute("DROP TRIGGER IF EXISTS sync_message_insert")
    op.execute("DROP TRIGGER IF EXISTS sync_latest")
    op.drop_table("sync_changes", if_exists=True)
    op.drop_table("sync_state", if_exists=True)
