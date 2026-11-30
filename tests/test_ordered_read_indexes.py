"""Ordered readers must use deployed indexes, not sorts that unit-sized results hide."""
from contextlib import closing
import sqlite3

from alembic import command

from storage.migrations import alembic_config


def test_ordered_read_indexes_survive_the_rollback_walk(tmp_path, sqlite_db_factory):
    path = sqlite_db_factory(tmp_path / "ordered.sqlite")
    cfg = alembic_config(path)
    pages = {
        "ix_agent_runs_created_id": "SELECT * FROM agent_runs ORDER BY created_at DESC, id DESC LIMIT 51",
        "ix_show_session_events_session_id_id": "SELECT * FROM show_session_events WHERE session_id='s' AND id>'p' ORDER BY id LIMIT 50",
        "ix_vault_audit_ts_id": "SELECT * FROM vault_audit WHERE (ts,id)<('t','p') ORDER BY ts DESC,id DESC LIMIT 50",
        "ix_vault_audit_secret_ts_id": "SELECT * FROM vault_audit WHERE secret_name='s' ORDER BY ts DESC,id DESC LIMIT 50",
        "ix_vault_audit_tombstone": "SELECT * FROM vault_audit WHERE secret_name='s' AND event='deleted' ORDER BY ts DESC,id DESC LIMIT 1",
    }
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("INSERT INTO vault_audit(id,ts,event) VALUES ('witness','t','deleted')")
    for revision, present in [("20261130_0103", False), ("20261130_0104", True)]:
        (command.upgrade if present else command.downgrade)(cfg, revision)
        with closing(sqlite3.connect(path)) as db:
            assert db.execute("SELECT event FROM vault_audit WHERE id='witness'").fetchone() == ("deleted",)
            names = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='index'")}
            added = {*pages, "ix_messages_unread_all_platforms"}
            assert added & names == (added if present else set())
            if present:
                for index, statement in pages.items():
                    steps = [r[-1] for r in db.execute("EXPLAIN QUERY PLAN " + statement)]
                    assert any(index in step for step in steps), steps
                    assert not any("TEMP B-TREE" in step for step in steps), steps
