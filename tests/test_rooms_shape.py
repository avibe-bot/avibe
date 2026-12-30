"""What keeps the one road one: who may ask for a topic, and the column that names the room."""
import re
import sqlite3
from pathlib import Path

from alembic import command

from storage import migrations
from storage.migration_policy import classify_migration_source, startup_migration_problem

ROOT = Path(__file__).parents[1]

#: Files that tell a topic from a main chat today: doors that turn a room into its person, lists and readers of
#: rooms, and the few rules that do differ. Everything else is handed the right id by ``storage.rooms`` and never asks.
ASKS = {
    "core/handlers/room_revisions.py", "core/mention_resolution.py", "core/notification_categories.py",
    "core/scheduled_tasks_models.py", "core/send_address.py", "core/services/session_fork.py", "core/services/who.py",
    "core/session_turns.py", "core/show_pages.py", "core/speech_route.py", "core/tool_activity.py",
    "core/web_push_notifications.py",
    "storage/agent_session_rows.py", "storage/context_rewrite.py", "storage/message_revisions.py",
    "storage/messages_service.py", "storage/project_access_service.py", "storage/restore_points.py",
    # Resolve rooms and their readers in a batch rather than calling rooms.place once per room.
    "storage/message_todos.py",
    "storage/room_numbers.py", "storage/rooms.py",
    "storage/sessions_service.py", "storage/topic_list.py", "storage/turn_speech.py", "storage/workbench_sessions_service.py",
    "vibe/cli_send.py", "vibe/cli_session.py", "vibe/ui_server.py",
}


def test_no_new_file_asks_whether_a_chat_is_a_topic():
    """MESSAGE-DELIVERY-345: a topic is the main chat in another room. Let ``rooms.place`` resolve it at the door instead.

    A file that no longer asks leaves the list, so it cannot come back unseen.
    """
    asks = {
        str(path.relative_to(ROOT))
        for folder in ("core", "modules", "storage", "vibe") for path in (ROOT / folder).rglob("*.py")
        if re.search(r"is_partner_topic\(", path.read_text(encoding="utf-8"))
    }
    assert asks == ASKS


def test_the_room_of_a_delivery_is_added_without_touching_history(tmp_path):
    path = tmp_path / "rooms.db"
    parent, revision = "20261225_0147", "20261225_0148"
    source = (ROOT / f"storage/alembic/versions/{revision}_delivery_room.py").read_text()
    assert classify_migration_source(source).permitted == "additive" and startup_migration_problem(source) is None
    migrations.run_migrations(path, revision=parent)

    def add(db, did, **extra):
        required = {row[1]: "0" for row in db.execute("PRAGMA table_info(message_deliveries)") if row[3] and row[4] is None}
        values = {**required, "id": did, "session_id": "ses_main", "state": "queued", "priority": "p3", **extra}
        db.execute(f"INSERT INTO message_deliveries ({','.join(values)}) VALUES ({','.join('?' * len(values))})", list(values.values()))

    with sqlite3.connect(path) as db:
        add(db, "before")
    migrations.run_migrations(path, revision=revision)
    with sqlite3.connect(path) as db:
        add(db, "topic:after", room_id="topk7m2x9qf4c")
        add(db, "older-version")  # A version that does not know the column still writes.
    command.downgrade(migrations.alembic_config(path), parent)
    migrations.run_migrations(path, revision=revision)
    with sqlite3.connect(path) as db:
        assert dict(db.execute("SELECT id, room_id FROM message_deliveries")) == {
            "before": None, "topic:after": "topk7m2x9qf4c", "older-version": None}
