"""The ordered Run page optimization is reversible without touching Run data."""
from contextlib import closing
import sqlite3

from alembic import command

from storage.migrations import alembic_config


def test_ordered_run_index_survives_rollback_walk(tmp_path, sqlite_db_factory, precut_registry):
    path = sqlite_db_factory(tmp_path / "ordered.sqlite")
    cfg = alembic_config(path)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("INSERT INTO agent_runs(id,run_type,status,created_at,updated_at,metadata_json) "
                   "VALUES ('witness','agent_run','succeeded','t','t','{}')")
    for revision, present in [("20261130_0103", False), ("20261130_0104", True)]:
        (command.upgrade if present else command.downgrade)(cfg, revision)
        with closing(sqlite3.connect(path)) as db:
            assert db.execute("SELECT status FROM agent_runs WHERE id='witness'").fetchone() == ("succeeded",)
            columns = [r[2] for r in db.execute("PRAGMA index_info(ix_agent_runs_created_id)")]
            assert columns == (["created_at", "id"] if present else [])
