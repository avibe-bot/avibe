"""The mirror must describe our committed row, not a later database snapshot."""
from __future__ import annotations

import sqlite3
from dataclasses import replace

import pytest
from sqlalchemy import event

from core.read_attribution import read_stats_snapshot
from core.scheduled_tasks_store import ScheduledTaskStore
from core.watches import ManagedWatchStore


@pytest.fixture
def watches(tmp_path, monkeypatch):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    store = ManagedWatchStore()
    for name in ("first", "second"):
        store.add_watch(name=name, session_key="slack::channel::C123", session_id="ses_example",
                        command=["wait"], shell_command=None, prefix="done", cwd=None, mode="forever",
                        timeout_seconds=600, lifetime_timeout_seconds=3600, retry_exit_codes=[75],
                        retry_delay_seconds=45, post_to="channel", deliver_key=None)
    store.maybe_reload()
    yield store
    store._sqlite.close()


def counters():
    return read_stats_snapshot()["logical"]["definition_compare"]


def test_closed_results_do_not_force_comparisons_but_open_readers_still_do(watches):
    store = watches._sqlite
    before = counters()["compares"]
    with store.engine.begin() as conn:
        result = conn.exec_driver_sql("UPDATE state_meta SET value_json=value_json WHERE 0")
        conn.exec_driver_sql("INSERT INTO state_meta VALUES ('unrelated','1','now')")
        result.close()
    assert not watches.maybe_reload()
    assert counters()["compares"] == before
    with store.engine.begin() as conn:
        rows = conn.exec_driver_sql("SELECT id FROM run_definitions")
        conn.exec_driver_sql("UPDATE state_meta SET value_json='2' WHERE key='unrelated'")
    rows.close()
    assert not watches.maybe_reload()
    assert counters()["compares"] == before + 1


def test_cycle_verifies_only_the_changed_key_until_an_unknown_commit(watches):
    store = watches._sqlite
    first, second = watches._watches.values()
    assert watches.mark_cycle_start(first.id)
    reads = []

    def capture(_conn, _cur, sql, params, *_):
        if "FROM run_definitions" in sql:
            reads.append((sql, params))

    event.listen(store.engine, "before_cursor_execute", capture)
    try:
        assert not watches.maybe_reload()
    finally:
        event.remove(store.engine, "before_cursor_execute", capture)
    [(sql, params)] = reads
    with store.engine.connect() as conn:
        assert len(conn.exec_driver_sql(sql, params).all()) == 1
        plan = conn.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, params).all()
        assert any("(id=?)" in row[3] for row in plan)
    assert watches.mark_cycle_result(first.id, exit_code=0, error=None)
    with sqlite3.connect(store.db_path) as db:
        db.execute("UPDATE run_definitions SET name='external' WHERE id=?", (second.id,))
    assert watches.maybe_reload() and watches.get_watch(second.id).name == "external"


def test_cycle_patches_in_order_and_still_compares(watches, monkeypatch):
    store = watches
    first, second = store._watches.values()
    before = counters()
    monkeypatch.setattr(store._sqlite, "list_watches", lambda **kw: pytest.fail("full reload"))
    assert store.mark_cycle_start(first.id)
    assert not store.maybe_reload()
    assert store.mark_cycle_result(first.id, exit_code=0, error=None)
    assert not store.maybe_reload()
    assert store._watches[first.id] is first and first.last_exit_code == 0
    # Several local commits before the next probe, including a changed sort key.
    for w, stamp in ((second, "2000"), (first, "2020"), (second, "2010")):
        assert store._write_watch(replace(w, created_at=stamp), store._read_state(w))
    assert not store.maybe_reload()
    after = counters()
    assert after["self_patched"] - before["self_patched"] == 5
    assert after["matches"] - before["matches"] == 3
    assert after["compares"] - before["compares"] == 3


@pytest.mark.parametrize("race", ["aba", "sibling", "external", "delete_recreate"])
def test_writer_after_commit_before_publication(watches, race, monkeypatch):
    store = watches
    a, other = store._watches.values()
    original_name = a.name
    sibling = ManagedWatchStore()
    write = store._sqlite.upsert_watch

    def race_after_commit(*args, **kwargs):
        assert write(*args, **kwargs)
        if race == "sibling":
            w = sibling._watches[other.id]
            assert sibling._write_watch(replace(w, name="external"), sibling._read_state(w))
        else:
            with sqlite3.connect(store._sqlite.db_path) as db:
                if race == "aba":
                    db.execute("UPDATE run_definitions SET name=? WHERE id=?", (original_name, a.id))
                elif race == "delete_recreate":
                    db.row_factory = sqlite3.Row
                    row = dict(db.execute("SELECT * FROM run_definitions WHERE id=?", (other.id,)).fetchone())
                    db.execute("DELETE FROM run_definitions WHERE id=?", (other.id,))
                    row["name"] = "external"
                    db.execute("INSERT INTO run_definitions VALUES (" + ",".join("?" for _ in row) + ")", tuple(row.values()))
                else:
                    db.execute("UPDATE run_definitions SET name='external' WHERE id=?", (other.id,))
        return True

    monkeypatch.setattr(store._sqlite, "upsert_watch", race_after_commit)
    try:
        assert store._write_watch(replace(a, name="B"), store._read_state(a))
        assert a.name == "B" and other.name == "second"
        assert store._resident_rows is not None
        assert store.maybe_reload()
        assert store._watches[a.id].name == (original_name if race == "aba" else "B")
        assert store._watches[other.id].name == ("second" if race == "aba" else "external")
    finally:
        sibling._sqlite.close()


def test_retirement_and_commit_failure(watches):
    store = watches
    a, b = store._watches.values()
    assert store._write_watch(replace(a, retired_at=a.created_at, enabled=False), store._read_state(a))
    assert a.id not in store._watches and len(store._resident_rows) == 1
    assert not store.maybe_reload()

    def fail(conn):
        raise RuntimeError("commit refused")

    event.listen(store._sqlite.engine, "commit", fail)
    try:
        with pytest.raises(RuntimeError, match="commit refused"):
            store._write_watch(replace(b, name="not committed"), store._read_state(b))
    finally:
        event.remove(store._sqlite.engine, "commit", fail)
    store.maybe_reload()
    assert store._watches[b.id].name == "second"


def test_task_generation_publishes_once_and_detects_aba(tmp_path, monkeypatch):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    store = ScheduledTaskStore()
    task = store.add_task(name="original", session_key="slack::channel::C123", session_id="ses_example",
                          prompt="hello", schedule_type="cron", cron="0 * * * *", timezone_name="UTC")
    store.maybe_reload()
    generation, old = store._published
    try:
        expect = store._read_state(task)
        assert store._write_task(replace(task, name="changed"), expect)
        current = store.get_task(task.id)
        assert store._published[0] == generation + 1
        assert old[task.id].name == "original" and current.name == "changed"
        assert store._resident_rows and not store.maybe_reload()
        assert store.get_task(task.id) is current
        with sqlite3.connect(store._sqlite.db_path) as conn:
            conn.execute("UPDATE run_definitions SET name='original' WHERE id=?", (task.id,))
        assert store.maybe_reload() and store.get_task(task.id).name == "original"
        assert store.mark_task_result(task.id, error=None)
        assert store._resident_rows and not store.maybe_reload()
    finally:
        store._sqlite.close()


def test_definition_revisions_skip_full_scans_across_external_commits_and_preserve_all_mutations(tmp_path, monkeypatch):
    """Trigger-maintained definition_revisions skips full resident scans on unrelated
    external commits and cross-type writes, while catching every external mutation,
    definition_type flip, and missing-trigger fallback."""
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    watches = ManagedWatchStore()
    tasks = ScheduledTaskStore()
    try:
        w = watches.add_watch(
            name="watch-one", session_key="slack::channel::C123", session_id="ses_example",
            command=["wait"], shell_command=None, prefix="done", cwd=None, mode="forever",
            timeout_seconds=600, lifetime_timeout_seconds=3600, retry_exit_codes=[75],
            retry_delay_seconds=45, post_to="channel", deliver_key=None,
        )
        t = tasks.add_task(
            name="task-one", session_key="slack::channel::C123", session_id="ses_example",
            prompt="hello", schedule_type="cron", cron="0 * * * *", timezone_name="UTC",
        )
        watches.maybe_reload()
        tasks.maybe_reload()

        reads: list[str] = []
        listener = lambda _c, _cu, sql, *_: reads.append(sql) if "FROM run_definitions" in sql else None
        event.listen(watches._sqlite.engine, "before_cursor_execute", listener)
        try:
            # 1) Self-patch watch, then unrelated external sqlite3 commit:
            #    neither WatchStore nor ScheduledTaskStore scans run_definitions!
            assert watches.mark_cycle_start(w.id)
            with sqlite3.connect(watches._sqlite.db_path) as raw:
                raw.execute("INSERT OR REPLACE INTO state_meta(key, value_json, updated_at) VALUES ('ext', '1', 'now')")
            raw.close()
            reads.clear()
            assert not watches.maybe_reload()
            assert not tasks.maybe_reload()
            assert reads == []

            # 2) External sqlite3 edit to a watch row bumps 'watch' only, NOT 'scheduled'.
            with sqlite3.connect(watches._sqlite.db_path) as raw:
                raw.execute("UPDATE run_definitions SET name = 'watch-ext' WHERE id = ?", (w.id,))
            raw.close()
            reads.clear()
            assert not tasks.maybe_reload()
            assert reads == []
            assert watches.maybe_reload() and watches.get_watch(w.id).name == "watch-ext"

            # 3) External definition_type change bumps BOTH old and new types.
            with sqlite3.connect(watches._sqlite.db_path) as raw:
                raw.execute("UPDATE run_definitions SET definition_type = 'scheduled' WHERE id = ?", (w.id,))
            raw.close()
            assert watches.maybe_reload() and watches.get_watch(w.id) is None
            assert tasks.maybe_reload() and tasks.get_task(w.id) is not None

            # Restore watch type for trigger-drop fallback check.
            with sqlite3.connect(watches._sqlite.db_path) as raw:
                raw.execute("UPDATE run_definitions SET definition_type = 'watch' WHERE id = ?", (w.id,))
            raw.close()
            assert watches.maybe_reload() and watches.get_watch(w.id) is not None
            assert tasks.maybe_reload() and tasks.get_task(w.id) is None

            # 4) Runtime DROP TRIGGER falls back cleanly to full row comparison.
            with sqlite3.connect(watches._sqlite.db_path) as raw:
                raw.execute("DROP TRIGGER definition_revisions_update")
                raw.execute("UPDATE run_definitions SET name = 'no-trigger-edit' WHERE id = ?", (w.id,))
            raw.close()
            assert watches.maybe_reload() and watches.get_watch(w.id).name == "no-trigger-edit"
            assert tasks.get_task(t.id) is not None
        finally:
            event.remove(watches._sqlite.engine, "before_cursor_execute", listener)
    finally:
        watches._sqlite.close()
        tasks._sqlite.close()


@pytest.mark.no_sqlite_template
def test_migration_0162_upgrade_downgrade_reupgrade_round_trip(tmp_path):
    from alembic import command
    from storage import migrations
    from storage.migration_policy import classify_migration, classify_migration_source

    mig = next((migrations.alembic_dir() / "versions").glob("*_definition_revisions.py"))
    assert classify_migration(mig).permitted == "additive"
    db_path = tmp_path / "roundtrip.sqlite"
    migrations.run_migrations(db_path, revision="20261230_0161")
    migrations.run_migrations(db_path, revision="20261230_0162")
    with sqlite3.connect(db_path) as con:
        trgs = {r[0] for r in con.execute("SELECT name FROM sqlite_schema WHERE type='trigger' AND name GLOB 'definition_revisions_*'")}
        assert trgs == {
            "definition_revisions_replace",
            "definition_revisions_replace_update",
            "definition_revisions_insert",
            "definition_revisions_update",
            "definition_revisions_delete",
        }
    command.downgrade(migrations.alembic_config(db_path), "20261230_0161")
    with sqlite3.connect(db_path) as con:
        assert con.execute("SELECT name FROM sqlite_schema WHERE name GLOB 'definition_revisions*'").fetchall() == []
    migrations.run_migrations(db_path, revision="20261230_0162")
    with sqlite3.connect(db_path) as con:
        trgs = {r[0] for r in con.execute("SELECT name FROM sqlite_schema WHERE type='trigger' AND name GLOB 'definition_revisions_*'")}
        assert trgs == {
            "definition_revisions_replace",
            "definition_revisions_replace_update",
            "definition_revisions_insert",
            "definition_revisions_update",
            "definition_revisions_delete",
        }

    # Mutating any trigger body or table shape must be rejected by migration_policy.
    source = mig.read_text()
    for old, new in (
        ("AFTER INSERT ON run_definitions", "BEFORE INSERT ON run_definitions"),
        ('sa.Column("revision", sa.Integer(), nullable=False, server_default="0")', 'sa.Column("revision", sa.Text(), nullable=False)'),
    ):
        assert old in source
        assert classify_migration_source(source.replace(old, new)).permitted == "breaking"


def test_read_definition_revision_caches_trigger_check_by_schema_version(tmp_path):
    """Steady-state checks skip main.sqlite_schema once verified for PRAGMA schema_version,
    and re-verify immediately whenever DDL (DROP TRIGGER, CREATE INDEX, etc.) bumps it."""
    from storage import migrations
    from storage.background_definitions import read_definition_revision
    from storage.db import create_sqlite_engine

    db_path = tmp_path / "schema_cache.sqlite"
    migrations.run_migrations(db_path)
    engine = create_sqlite_engine(db_path)
    seen_sql: list[str] = []

    def listener(_conn, _cursor, statement, _parameters, _context, _executemany):
        seen_sql.append(statement)

    try:
        event.listen(engine, "before_cursor_execute", listener)

        # 1) Cold read verifies sqlite_schema once and caches schema_version.
        with engine.connect() as conn:
            rev1 = read_definition_revision(conn, "watch")
        assert rev1 == 0
        assert sum("sqlite_schema" in s for s in seen_sql) == 1

        # 2) Warm reads skip sqlite_schema completely (only pragma_schema_version + definition_revisions).
        seen_sql.clear()
        for _ in range(5):
            with engine.connect() as conn:
                assert read_definition_revision(conn, "watch") == 0
        assert sum("sqlite_schema" in s for s in seen_sql) == 0
        assert len(seen_sql) == 5

        # 3) Unrelated DDL bumps schema_version -> re-verifies once, then resumes skipping sqlite_schema.
        with sqlite3.connect(db_path) as raw:
            raw.execute("CREATE INDEX IF NOT EXISTS ix_temp_sv_probe ON state_meta(updated_at)")
        raw.close()
        seen_sql.clear()
        with engine.connect() as conn:
            assert read_definition_revision(conn, "watch") == 0
        assert sum("sqlite_schema" in s for s in seen_sql) == 1
        seen_sql.clear()
        with engine.connect() as conn:
            assert read_definition_revision(conn, "watch") == 0
        assert sum("sqlite_schema" in s for s in seen_sql) == 0

        # 4) External DROP TRIGGER bumps schema_version -> invalidates cache immediately and returns None.
        with sqlite3.connect(db_path) as raw:
            trigger_sql = raw.execute(
                "SELECT sql FROM main.sqlite_schema WHERE type='trigger' AND name='definition_revisions_update'"
            ).fetchone()[0]
            raw.execute("DROP TRIGGER definition_revisions_update")
        raw.close()
        seen_sql.clear()
        with engine.connect() as conn:
            assert read_definition_revision(conn, "watch") is None
        assert sum("sqlite_schema" in s for s in seen_sql) == 1

        # 5) Restoring the trigger via DDL bumps schema_version -> re-verifies and re-enables fast path.
        with sqlite3.connect(db_path) as raw:
            raw.execute(trigger_sql)
        raw.close()
        seen_sql.clear()
        with engine.connect() as conn:
            assert read_definition_revision(conn, "watch") == 0
        assert sum("sqlite_schema" in s for s in seen_sql) == 1
        seen_sql.clear()
        with engine.connect() as conn:
            assert read_definition_revision(conn, "watch") == 0
        assert sum("sqlite_schema" in s for s in seen_sql) == 0

        # 6) cache_schema=False inside a write transaction must not poison the cache on ROLLBACK.
        with sqlite3.connect(db_path) as raw:
            raw.execute("DROP TRIGGER definition_revisions_update")
        raw.close()
        with engine.connect() as conn:
            assert read_definition_revision(conn, "watch") is None
        with engine.connect() as conn:
            # Explicit BEGIN so pysqlite does not auto-commit the DDL statement.
            conn.exec_driver_sql("BEGIN IMMEDIATE")
            conn.exec_driver_sql(trigger_sql)
            # Sees 5 triggers inside uncommitted txn, but cache_schema=False must NOT cache this sv.
            assert read_definition_revision(conn, "watch", cache_schema=False) == 0
            conn.exec_driver_sql("ROLLBACK")
        # Confirm the rollback really left only 4 triggers, then bump schema_version via unrelated DDL.
        with sqlite3.connect(db_path) as raw:
            raw.execute("DROP INDEX ix_temp_sv_probe")
        raw.close()
        with engine.connect() as conn:
            assert read_definition_revision(conn, "watch") is None
    finally:
        event.remove(engine, "before_cursor_execute", listener)
        engine.dispose()
