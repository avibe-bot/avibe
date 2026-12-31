"""The additive tracking table preserves existing persisted rows in both directions."""

import sqlite3

from alembic import command
import pytest

from storage import migrations, web_push_service
from storage.db import create_sqlite_engine
from storage.models import live_activity_trackings, metadata
from tests.migration_helpers import migration_seed_data
from tests.test_turn_last_reply_store import _seed

pytestmark = pytest.mark.no_sqlite_template


@pytest.mark.usefixtures("the_old_way")
def test_tracking_migration_preserves_all_preexisting_rows(tmp_path, historical_parent_graph):
    path = tmp_path / "state.sqlite"
    migrations.run_migrations(path, revision="20261120_0092")
    engine = create_sqlite_engine(path)
    with engine.begin() as conn:
        _seed(conn)
        for enabled in [False, True]:
            endpoint = f"https://push.example.test/{enabled}"
            web_push_service.upsert_subscription(
                conn,
                user_key="local",
                payload={
                    "endpoint": endpoint,
                    "keys": {"p256dh": "test", "auth": "test"},
                },
            )
            if not enabled:
                web_push_service.disable_subscription(conn, endpoint=endpoint)
    engine.dispose()

    def data():
        with sqlite3.connect(path) as conn:
            return [row for row in migration_seed_data(conn) if not row.startswith('INSERT INTO "alembic_version"')]

    before = data()
    migrations.run_migrations(path)
    assert data() == before
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT count(*) FROM live_activity_trackings").fetchone() == (0,)
    command.downgrade(migrations.alembic_config(path), "20261120_0092")
    assert data() == before


def test_head_shaped_unversioned_database_preserves_pending_tracking(tmp_path):
    path = tmp_path / "state.sqlite"
    engine = create_sqlite_engine(path)
    metadata.create_all(engine)
    with engine.begin() as conn:
        conn.execute(live_activity_trackings.insert().values(
            activity_id="activity-1", owner_user_key="local", session_id="session-1", turn_id="turn-1",
            push_registration_id="r" * 43, activity_token="ab" * 32, status="tracking", last_phase="working",
            last_timestamp=100, confirmed_at=100, requested_at=100, created_at=100, updated_at=100,
            expires_at=28900, started_at=100, pending_state='{"phase":"needsYou"}', retry_count=3, retry_at=1000,
        ))
    engine.dispose()
    with sqlite3.connect(path) as conn:
        before = conn.execute("SELECT * FROM live_activity_trackings").fetchall()

    migrations.run_migrations(path)

    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT * FROM live_activity_trackings").fetchall() == before
        assert conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert {row[1] for row in conn.execute("PRAGMA index_list(live_activity_trackings)")} >= {
            "ix_live_activity_status", "ix_live_activity_registration",
        }


def test_scope_migration_0163_defaults_existing_rows_and_round_trips(tmp_path):
    from pathlib import Path
    import time
    from storage import migration_policy

    migration_path = (
        Path(__file__).resolve().parents[1]
        / "storage"
        / "alembic"
        / "versions"
        / "20261231_0163_live_activity_scope.py"
    )
    source = migration_path.read_text(encoding="utf-8")
    assert migration_policy.startup_migration_problem(source) is None
    assert migration_policy.classify_migration(migration_path).permitted == "additive"

    path = tmp_path / "state.sqlite"
    migrations.run_migrations(path, revision="20261230_0162")
    script = migrations._script_directory(migrations.alembic_config(path))
    epoch = migrations.declared_compatibility_epoch(script, {"20261230_0162"})
    assert migrations.is_proven_additive_successor({"20261230_0162"}, {"20261231_0163"}, epoch, script=script)
    with sqlite3.connect(path) as conn:
        indexes_before = {
            (r[1], r[2])
            for r in conn.execute("SELECT type, name, tbl_name FROM sqlite_master WHERE type = 'index'")
        }
        conn.execute(
            "INSERT INTO live_activity_trackings ("
            "activity_id, owner_user_key, session_id, turn_id, push_registration_id, activity_token, "
            "status, last_phase, last_timestamp, confirmed_at, requested_at, created_at, updated_at, "
            "expires_at, started_at, retry_count, retry_at"
            ") VALUES ('act-1', 'local', 'ses_main', 'turn-1', ?, ?, 'tracking', 'working', 1, 1, 1, 1, 1, 28801, 1, 0, 0)",
            ("r" * 43, "ab" * 32),
        )
    t0 = time.monotonic()
    migrations.run_migrations(path, revision="20261231_0163")
    elapsed = time.monotonic() - t0
    assert elapsed < 1.0
    with sqlite3.connect(path) as conn:
        indexes_after = {
            (r[1], r[2])
            for r in conn.execute("SELECT type, name, tbl_name FROM sqlite_master WHERE type = 'index'")
        }
        # Zero indexes added or touched on messages, agent_sessions, or any other table.
        assert indexes_after == indexes_before
        row = conn.execute(
            "SELECT scope, last_busy_at, last_turn_id FROM live_activity_trackings WHERE activity_id = 'act-1'"
        ).fetchone()
        assert row == ("turn", None, None)
        # 3.2.14 / 3.3.0 compatibility: an older binary omitting scope, last_busy_at, and last_turn_id still inserts cleanly.
        conn.execute(
            "INSERT INTO live_activity_trackings ("
            "activity_id, owner_user_key, session_id, turn_id, push_registration_id, activity_token, "
            "status, last_phase, last_timestamp, confirmed_at, requested_at, created_at, updated_at, "
            "expires_at, started_at, retry_count, retry_at"
            ") VALUES ('act-old-bin', 'local', 'ses_main', 'turn-2', ?, ?, 'tracking', 'working', 2, 2, 2, 2, 2, 28802, 2, 0, 0)",
            ("r" * 43, "cd" * 32),
        )
        assert conn.execute(
            "SELECT scope, last_busy_at, last_turn_id FROM live_activity_trackings WHERE activity_id = 'act-old-bin'"
        ).fetchone() == ("turn", None, None)
        conn.execute("DELETE FROM live_activity_trackings WHERE activity_id = 'act-old-bin'")
    command.downgrade(migrations.alembic_config(path), "20261230_0162")
    with sqlite3.connect(path) as conn:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(live_activity_trackings)")}
        assert "scope" not in cols and "last_busy_at" not in cols and "last_turn_id" not in cols
        assert conn.execute("SELECT activity_id FROM live_activity_trackings").fetchall() == [("act-1",)]
    migrations.run_migrations(path, revision="20261231_0163")
    with sqlite3.connect(path) as conn:
        assert conn.execute(
            "SELECT scope, last_busy_at, last_turn_id FROM live_activity_trackings WHERE activity_id = 'act-1'"
        ).fetchone() == ("turn", None, None)

