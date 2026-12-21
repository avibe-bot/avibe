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
