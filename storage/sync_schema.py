"""Frozen SQL for the room journal, also installed on model-created homes.

The migration classifier accepts only this exact bundle with its two new
independent tables. No message body, JSON function, UDF, FK or uniqueness
constraint on the path of an existing writer.
"""

SEED = "INSERT OR IGNORE INTO sync_state VALUES (1, lower(hex(randomblob(16))), 0)"

MESSAGE_COLUMNS = (
    "id, session_id, scope_id, type, platform, author, author_id, author_name, source, "
    "native_message_id, parent_native_message_id, content_text, content_json, metadata_json, created_at, delivered_at"
)
SESSION_COLUMNS = (
    "id, scope_id, agent_id, agent_name, agent_backend, agent_variant, model, reasoning_effort, session_anchor, "
    "workdir, native_session_id, title, status, visibility, pinned, agent_status, metadata_json, "
    "created_at, updated_at, last_active_at"
)


def _record(kind: str, row: str) -> str:
    fields = f"{row}.session_id, {row}.id, {row}.type" if kind == "message" else f"{row}.id, NULL, NULL"
    return ("INSERT INTO sync_changes (kind, session_id, entity_id, message_type, changed_at) "
            f"VALUES ('{kind}', {fields}, CAST(strftime('%s','now') AS INTEGER));")


# A newer invalidation subsumes an earlier one. Keep *departures* separately:
# a change of type or room must still remove the former transcript row, even
# after many subsequent updates to a now invisible row. IS compares nulls too.
TRIGGERS = (
    "CREATE TRIGGER IF NOT EXISTS sync_latest AFTER INSERT ON sync_changes BEGIN "
    "DELETE FROM sync_changes WHERE session_id IS new.session_id AND entity_id IS new.entity_id "
    "AND kind = new.kind AND message_type IS new.message_type AND seq < new.seq; END",
    "CREATE TRIGGER IF NOT EXISTS sync_message_insert AFTER INSERT ON messages BEGIN "
    f"{_record('message', 'new')} END",
    f"CREATE TRIGGER IF NOT EXISTS sync_message_update AFTER UPDATE OF {MESSAGE_COLUMNS} ON messages BEGIN "
    f"{_record('message', 'new')} END",
    "CREATE TRIGGER IF NOT EXISTS sync_message_move AFTER UPDATE OF id, session_id, type ON messages "
    "WHEN old.session_id IS NOT new.session_id OR old.id IS NOT new.id OR old.type IS NOT new.type BEGIN "
    f"{_record('message', 'old')} END",
    "CREATE TRIGGER IF NOT EXISTS sync_message_delete AFTER DELETE ON messages BEGIN "
    f"{_record('message', 'old')} END",
    "CREATE TRIGGER IF NOT EXISTS sync_session_insert AFTER INSERT ON agent_sessions BEGIN "
    f"{_record('session', 'new')} END",
    f"CREATE TRIGGER IF NOT EXISTS sync_session_update AFTER UPDATE OF {SESSION_COLUMNS} ON agent_sessions BEGIN "
    f"{_record('session', 'new')} END",
    "CREATE TRIGGER IF NOT EXISTS sync_session_delete AFTER DELETE ON agent_sessions BEGIN "
    f"{_record('session', 'old')} END",
)
