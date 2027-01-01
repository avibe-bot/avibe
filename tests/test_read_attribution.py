from __future__ import annotations

import asyncio
import sys

import pytest

from core import read_attribution as reads


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    monkeypatch.setattr(reads, "_stats", {})
    monkeypatch.setattr(reads, "_partition", reads._Partition())
    monkeypatch.setattr(reads, "_logical", {k: dict.fromkeys(v, 0) for k, v in reads._LOGICAL_FIELDS.items()})


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS process counter")
def test_rusage_v4_is_cumulative():
    first = reads._sample()
    assert first is not None and 0 <= first <= reads._sample()


def test_nested_deltas_and_unattributed_bytes(monkeypatch):
    monkeypatch.setattr(reads, "_reader", iter([10, 12, 17, 30, 32, 42, 50]).__next__)
    with reads.track_read_op("watch_cycle"):
        with reads.track_read_op("who_snapshot") as span:
            span.rows = 4
    with reads.track_read_op("watch_cycle"):
        pass
    result = reads.read_stats_snapshot()
    outer = result["operations"]["watch_cycle"]
    inner = result["operations"]["who_snapshot"]
    assert outer["calls"] == 2 and outer["overlap_calls"] == inner["overlap_calls"] == 1
    assert outer["read_bytes"] == 30 and outer["max_read_bytes"] == 20 and outer["exclusive_read_bytes"] == 10
    assert inner["read_bytes"] == 5 and inner["exclusive_read_bytes"] == 0 and inner["rows_returned"] == 4
    assert result["total_process_read_bytes"] == 50 and result["unattributed_read_bytes"] == 40


@pytest.mark.asyncio
async def test_cross_task_and_worker_overlap_survives_cancellation(monkeypatch):
    monkeypatch.setattr(reads, "_reader", iter(range(100)).__next__)
    entered = asyncio.Event()

    async def wait():
        with reads.track_read_op("watch_reconcile"):
            entered.set()
            await asyncio.Future()

    @reads.track_read_op("who_snapshot")
    def worker():
        assert reads.read_stats_snapshot()["active_count"] == 2

    task = asyncio.create_task(wait())
    await entered.wait()
    await asyncio.to_thread(worker)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    snapshot = reads.read_stats_snapshot()
    assert snapshot["active_count"] == 0
    for op in snapshot["operations"].values():
        assert op["overlap_calls"] == 1 and not op["exclusive_read_bytes"]


def test_no_dynamic_labels_or_payloads_and_missing_counter(monkeypatch):
    def unavailable():
        raise OSError("sensitive")

    monkeypatch.setattr(reads, "_reader", unavailable)
    for i in range(200):
        with reads.track_read_op(f"sensitive-{i}"):
            pass
    with reads.track_read_op("ui_logs_read") as span:
        span.rows = "sensitive"
    snapshot = reads.requested_read_stats()
    assert set(snapshot) == {"uptime_s", "active_count", "counter_available", "total_process_read_bytes",
                             "unattributed_read_bytes", "operations", "total_process_write_bytes", "startup_read_bytes",
                             "startup_write_bytes", "partition", "runtime_work", "watch_store", "logical"}
    assert "sensitive" not in repr(snapshot)
    assert snapshot["counter_available"] == snapshot["total_process_read_bytes"] == 0
    assert list(snapshot["operations"]) == ["ui_logs_read"]
    stats = snapshot["operations"]["ui_logs_read"]
    assert set(stats) == {"calls", "overlap_calls", "total_ms", "max_ms", "read_bytes", "exclusive_read_bytes",
                          "max_read_bytes", "rows_returned", "last_at_monotonic"}
    assert all(type(v) in (int, float) for v in stats.values())
    assert stats["calls"] == 1 and stats["read_bytes"] == stats["rows_returned"] == 0


def _conserved():
    snapshot = reads.read_stats_snapshot()
    part = snapshot["partition"]
    assert part["in_flight"] == snapshot["active_count"] == sum(part["active"].values())
    for key in ("read_bytes", "write_bytes"):
        buckets = [part["outside"], part["overlap_multi"], *part["single"].values(), *part["overlap_same"].values()]
        assert snapshot["startup_" + key] + sum(b[key] for b in buckets) == snapshot["total_process_" + key]
        assert sum(b[key] for b in part["outside_by_family"].values()) == part["outside"][key]
    return part


def test_outside_families_only_subdivide_uncovered_time(monkeypatch):
    clock = [0]
    monkeypatch.setattr(reads, "_reader", lambda: (clock[0], 2 * clock[0]))
    _conserved()
    clock[0] = 1
    with reads.outside_read_family("message_get"):
        clock[0] += 2
        with reads.outside_read_family("message_get"), reads.outside_read_family("private query"):
            clock[0] += 3
        with pytest.raises(LookupError), reads.outside_read_family("skill_scan"):
            clock[0] += 4
            raise LookupError
        with reads.track_read_op("ui_inbox_list"):
            with reads.outside_read_family("unread"):
                clock[0] += 5
                assert _conserved()["outside"]["read_bytes"] == 10
        clock[0] += 6
    part = _conserved()
    assert part["outside_by_family"] == {
        "other": {"read_bytes": 1, "write_bytes": 2},
        "message_get": {"read_bytes": 11, "write_bytes": 22},
        "mixed": {"read_bytes": 4, "write_bytes": 8},
    }
    assert part["single"]["ui_inbox_list"]["read_bytes"] == 5
    assert reads.read_stats_snapshot()["operations"]["ui_inbox_list"]["exclusive_read_bytes"] == 5
    part["outside_by_family"]["mixed"]["read_bytes"] = 999
    assert _conserved()["outside_by_family"]["mixed"]["read_bytes"] == 4


def test_checkout_windows_only_split_remaining_outside(monkeypatch, tmp_path):
    from storage.background import SQLiteBackgroundTaskStore
    from storage.db import create_sqlite_engine

    engine = create_sqlite_engine(tmp_path / "private.sqlite")
    clock = [0]
    monkeypatch.setattr(reads, "_reader", lambda: (clock[0], 2 * clock[0]))
    _conserved()
    try:
        with engine.connect() as conn:
            clock[0] += 3
            with reads.outside_read_family("message_get"):
                clock[0] += 5
            with reads.track_read_op("who_snapshot"):
                clock[0] += 7
            conn.invalidate()
            clock[0] += 11
        with engine.connect() as conn:
            clock[0] += 13
            conn.detach()
            clock[0] += 17

        # Exercise the real store owner, including its error exit and a
        # checkout which overlaps another family. No statement text escapes.
        from sqlalchemy import event
        from sqlalchemy.exc import OperationalError

        store = object.__new__(SQLiteBackgroundTaskStore)
        store.engine = engine

        @event.listens_for(engine, "before_cursor_execute")
        def advance(*_):
            clock[0] += 19

        with pytest.raises(OperationalError):
            store.active_run_ids({"private-run"})
        with engine.connect(), pytest.raises(OperationalError):
            store.active_run_ids({"private-run"})
        clock[0] += 23
        part = _conserved()
        assert {k: v["read_bytes"] for k, v in part["outside_by_family"].items()} == {
            "other": 51, "db_other": 16, "message_get": 5, "db_background": 19, "db_mixed": 19,
        }
        assert part["single"]["who_snapshot"]["read_bytes"] == 7
        assert "private" not in repr(part)

        # A finalizer can return a connection during a snapshot. Re-entering
        # the sample must not charge the same bytes twice or strand the owner.
        held = engine.connect()
        calls = []

        def returning():
            calls.append(1)
            if len(calls) == 1:
                held.close()
            return clock[0], 2 * clock[0]

        monkeypatch.setattr(reads, "_reader", returning)
        clock[0] += 29
        _conserved()
        assert len(calls) == 1
        outside = reads.read_stats_snapshot()["partition"]["outside_by_family"]["other"]["read_bytes"]
        clock[0] += 31
        assert _conserved()["outside_by_family"]["other"]["read_bytes"] == outside + 31
    finally:
        engine.dispose()


def test_lookup_entered_under_another_threads_operation_survives_it(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from storage.messages_service import get_message

    entered, release = Event(), Event()
    clock = [0]
    monkeypatch.setattr(reads, "_reader", lambda: clock[0])

    class BlockingConnection:
        def execute(self, *_args, **_kwargs):
            entered.set()
            assert release.wait(5)
            raise LookupError

    with ThreadPoolExecutor(max_workers=1) as pool:
        with reads.track_read_op("watch_cycle"):
            future = pool.submit(get_message, BlockingConnection(), "private-id")
            assert entered.wait(5)
            clock[0] += 3
        clock[0] += 7
        release.set()
        with pytest.raises(LookupError):
            future.result(timeout=5)
    clock[0] += 2
    part = _conserved()
    assert part["outside_by_family"]["message_get"]["read_bytes"] == 7
    assert part["outside_by_family"]["other"]["read_bytes"] == 2
    assert "private-id" not in str(reads.read_stats_snapshot())


@pytest.mark.parametrize("outer,load", [("watch_cycle", "watch_store_reload"),
                                        ("watch_reconcile", "watch_store_reload"),
                                        ("scheduler_tick", "task_store_reload")])
def test_reload_only_creates_an_independent_span_outside_its_owner(monkeypatch, outer, load):
    monkeypatch.setattr(reads, "_reader", iter((i, i * 2) for i in range(100)).__next__)
    with reads.track_read_op(outer), reads.track_read_op(load):
        assert _conserved()["active"] == {outer: 1}
    with reads.track_read_op(load):
        assert _conserved()["active"] == {load: 1}
    part = _conserved()
    assert set(part["single"]) == {outer, load}
    assert not any(part["overlap_multi"].values())


@pytest.mark.asyncio
async def test_suspended_reconcile_overlaps_unrelated_same_thread_worker(monkeypatch):
    # A different thread wouldn't see the suspended coroutine's thread-local owner.
    monkeypatch.setattr(reads, "_reader", iter((i, 5 * i) for i in range(100)).__next__)
    entered, release = asyncio.Event(), asyncio.Event()

    async def reconcile():
        with reads.track_read_op("watch_reconcile"):
            entered.set()
            await release.wait()

    task = asyncio.create_task(reconcile())
    await entered.wait()
    try:
        with reads.track_read_op("job_output"):
            part = _conserved()
            assert part["active"] == {"watch_reconcile": 1, "job_output": 1}
            assert part["overlap_multi"] == {"read_bytes": 1, "write_bytes": 5}
            assert "job_output" not in part["single"]
    finally:
        release.set()
        await task
    assert not _conserved()["active"]


@pytest.mark.asyncio
async def test_interleaved_reconciles_leave_no_thread_owner(monkeypatch):
    # FIFO exits expose stale owner restoration that normal nested spans cannot.
    monkeypatch.setattr(reads, "_reader", iter((i, 7 * i) for i in range(100)).__next__)
    ready = [asyncio.Event(), asyncio.Event()]
    release = [asyncio.Event(), asyncio.Event()]

    async def reconcile(i):
        with reads.track_read_op("watch_reconcile"):
            ready[i].set()
            await release[i].wait()

    tasks = []
    for i in range(2):
        tasks.append(asyncio.create_task(reconcile(i)))
        await ready[i].wait()
    both = _conserved()
    for i, task in enumerate(tasks):
        release[i].set()
        await task
    assert both["active"] == {"watch_reconcile": 2}
    assert getattr(reads._worker, "op", None) is None
    with reads.track_read_op("db_commit"):
        assert _conserved()["active"] == {"db_commit": 1}
    assert not _conserved()["active"]
    assert reads.read_stats_snapshot()["active_count"] == 0


def test_partitions_at_inflight_and_thread_boundaries(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    counter = iter((i, 3 * i) for i in range(10, 100))
    monkeypatch.setattr(reads, "_reader", counter.__next__)
    assert not _conserved()["active"]
    entered, release = Event(), Event()

    def worker():
        with reads.track_read_op("watch_cycle"):
            entered.set()
            assert release.wait(5)

    with ThreadPoolExecutor(1) as pool, reads.track_read_op("watch_cycle"):
        assert _conserved()["single"]["watch_cycle"] == {"read_bytes": 1, "write_bytes": 3}
        task = pool.submit(worker)
        try:
            assert entered.wait(3)
            same = _conserved()
            assert same["active"] == {"watch_cycle": 2}
            assert same["overlap_same"]["watch_cycle"] == {"read_bytes": 1, "write_bytes": 3}
            with reads.track_read_op("who_snapshot"):
                assert _conserved()["overlap_multi"] == {"read_bytes": 1, "write_bytes": 3}
        finally:
            release.set()
        task.result()
    end = _conserved()
    assert not end["active"] and end["outside"] == {"read_bytes": 2, "write_bytes": 6}
    assert end["overlap_multi"] == {"read_bytes": 2, "write_bytes": 6}
    assert same["active"] == {"watch_cycle": 2}  # snapshots are detached


def test_v4_sync_children_replace_only_their_parent(monkeypatch):
    monkeypatch.setattr(reads, "_reader", iter((i, 17 * i) for i in range(1000)).__next__)
    with reads.track_read_op("watch_cycle"):
        for child in sorted(reads._WORKERS):
            with reads.track_read_op(child):
                assert _conserved()["active"] == {child: 1}
                with reads.track_read_op("db_commit"):
                    assert _conserved()["active"] == {"db_commit": 1}
            assert _conserved()["active"] == {"watch_cycle": 1}
    with reads.track_read_op("transcript_mutate"), reads.track_read_op("transcript_tool_settle"):
        assert _conserved()["active"] == {"transcript_tool_settle": 1}
    assert not _conserved()["active"]
    reads.count_logical("private", secret=1)
    reads.count_logical("hub_state_io", secret=1, flushes=-1, read_bytes=True)
    snapshot = reads.read_stats_snapshot()
    assert "private" not in snapshot["logical"] and "secret" not in snapshot["logical"]["hub_state_io"]
    assert not any(snapshot["logical"]["hub_state_io"].values())


def test_artifact_and_hub_counters_measure_real_io(tmp_path):
    from datetime import datetime, timezone
    from types import SimpleNamespace
    from core.agent_core.ai.request_artifacts import RequestArtifactStore, _release
    from core.handlers.model_hub.events import BoundedEventLog

    store = RequestArtifactStore(tmp_path / "evidence")
    key = store.begin({}, b"evidence")
    _release(key)
    store.succeed(key)
    key = store.begin({"created_at": datetime.now(timezone.utc).isoformat()}, b"error")
    _release(key)
    store.fail(key, {"state": "failed"}, None)
    store.prune()
    assert store.path(key).exists()
    log = BoundedEventLog(tmp_path / "events.json")
    log.append(SimpleNamespace(to_payload=lambda: {"message": "hello"}))
    log.list()
    logical = reads.read_stats_snapshot()["logical"]
    artifact = logical["request_artifact_io"]
    assert (artifact["begins"], artifact["removed"], artifact["retained"]) == (2, 1, 1)
    assert artifact["written_bytes"] > 13
    size = log.path.stat().st_size
    assert logical["hub_state_io"] == dict(written_bytes=size, read_bytes=size, flushes=1, event_appends=1)
    _conserved()


def test_commit_stats_only_on_large_deltas(monkeypatch):
    import sqlite3
    from types import SimpleNamespace
    from storage.definition_invalidation import DefinitionWriter

    mib = 1024 * 1024
    samples = iter((0, n) for n in [0, 1, 1, mib+1, mib+1, 2*mib+1, 2*mib+1])
    monkeypatch.setattr(reads, "_reader", samples.__next__)
    times = []
    conn = sqlite3.connect(":memory:", factory=DefinitionWriter)
    conn.definition_path = SimpleNamespace(stat=lambda: times.append(1) or SimpleNamespace(st_mtime_ns=len(times)))
    try:
        for expected in range(3):
            conn.execute("BEGIN")
            conn.commit()
            assert len(times) == expected
        assert reads.read_stats_snapshot()["logical"]["db_commit"] == dict(commits=3, main_db_mtime_changes=1)
    finally:
        conn.close()


def test_logical_file_bytes_and_checkpoint_counts(tmp_path):
    from types import SimpleNamespace
    from core.agent_core.tools.read import _load
    from modules.agents.vibey.prompt_snapshot import SnapshotStore
    from storage.db import _checkpoint

    path = tmp_path / "sensitive-name"
    path.write_bytes(b"first\nsecond\n")
    list(_load(str(path), str(path), 1, 1, lambda: False))
    store = SnapshotStore(tmp_path)
    directory = store.directory("sensitive-session")
    directory.mkdir(parents=True)
    for name in ("snapshot.json", "pending.json"):
        (directory / name).write_bytes(b"{}")
    assert store.load("sensitive-session") is None
    _checkpoint(SimpleNamespace(exec_driver_sql=lambda _: SimpleNamespace(fetchone=lambda: (1, 9, 4))), "sensitive-sql")
    snapshot = reads.read_stats_snapshot()
    assert "sensitive" not in repr(snapshot)
    assert snapshot["logical"]["tool_read_file"] == {"consumed_bytes": 13, "eof_tail_bytes": 7}
    assert snapshot["logical"]["prompt_snapshot_load"]["consumed_bytes"] == 4
    assert snapshot["logical"]["wal_checkpoint"] == {"busy": 1, "log_frames": 9, "checkpointed_frames": 4}


def test_ui_read_stats_requires_direct_loopback_and_local_proof(monkeypatch, tmp_path):
    from tests.ui_server_test_helpers import csrf_headers, save_config
    from vibe import ui_server

    save_config(tmp_path)
    monkeypatch.setattr(ui_server, "show_cli_event_token", lambda: "test-proof")
    client = ui_server.app.test_client()
    url = "/api/internal/read-stats"
    assert client.post(url, json={}, headers=csrf_headers(client)).status_code == 403
    headers = {"X-Vibe-Show-Client": "cli", ui_server.SHOW_CLI_EVENT_TOKEN_HEADER: "test-proof"}
    with monkeypatch.context() as remote:
        remote.setattr(ui_server, "_is_direct_loopback_connection", lambda: False)
        denied = client.post(url, json={}, headers={**csrf_headers(client), **headers})
        assert denied.status_code == 403
    response = client.post(url, json={}, headers=headers)
    assert response.status_code == 200
    assert "operations" in response.get_json()
    assert "operations" not in client.get("/health").get_json()


def test_background_maintenance_and_folder_monitor_reads_are_attributed(monkeypatch, tmp_path):
    from itertools import count
    from threading import Event
    from types import SimpleNamespace
    from core import folder_monitor
    from storage import migrations, sqlite_slimming, tool_result_compaction
    from storage.db import create_sqlite_engine

    db_path = tmp_path / "maint.sqlite"
    migrations.run_migrations(db_path)
    engine = create_sqlite_engine(db_path)
    try:
        monkeypatch.setattr(folder_monitor, "get_cached_sqlite_engine", lambda: engine)
        monkeypatch.setattr(reads, "_reader", ((i * 1024, i * 512) for i in count(1)).__next__)
        folder_monitor._in_use()
        tool_result_compaction.run_pass(engine, active_session_ids=set, cancel_event=Event())
        sqlite_slimming.run_scheduled_online_slim(
            engine,
            policy=SimpleNamespace(enabled=True, recovered=False, days=30),
            cancel_event=Event(),
        )
        with reads.track_read_op("agent_events_retention"), reads.track_read_op("db_commit"):
            assert _conserved()["active"] == {"db_commit": 1}
        snapshot = reads.read_stats_snapshot()
        for op in ("folder_monitor_in_use", "tool_result_compaction", "sqlite_slimming", "agent_events_retention"):
            assert op in reads._WORKERS
            assert snapshot["operations"][op]["calls"] >= 1
        assert not any(snapshot["partition"]["overlap_multi"].values())
        _conserved()
    finally:
        engine.dispose()
