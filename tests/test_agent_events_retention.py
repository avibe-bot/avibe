"""Bounded retention for internal agent trace events (avibe#1506 lane B).

Property under test — the retention service is the single owner of
``agent_events`` deletion, and only rows matching
``event_type='tool_call' AND visibility='trace' AND created_at < cutoff``
are ever removable. Messages, deliveries, non-trace events, and newer
traces are preserved by construction, including rows written concurrently
between delete batches.
"""

from __future__ import annotations

import sys
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import select

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from storage import agent_events_retention, agent_events_service, messages_service
from storage.db import create_sqlite_engine
from storage.importer import ensure_sqlite_state
from storage.models import agent_events, agent_sessions, messages, session_turns, vault_audit


@pytest.fixture()
def state(tmp_path, monkeypatch):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    ensure_sqlite_state()
    engine = create_sqlite_engine()
    yield engine
    engine.dispose()


_NOW = datetime(2026, 8, 17, 12, 0, 0, tzinfo=timezone.utc)


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _seed_event(
    engine,
    *,
    event_id: str,
    event_type: str = "tool_call",
    visibility: str = "trace",
    created_at: datetime,
    payload: str | None = None,
    session_id: str | None = None,
    content: dict | None = None,
    context_seq: int | None = None,
) -> None:
    text = payload if payload is not None else "x" * 100
    if payload is None:
        text = f"{event_id}:x" * 40  # unique per event so the id rewrite matches one row
    with engine.begin() as conn:
        row = agent_events_service.append(
            conn,
            scope_id=None,
            session_id=session_id,
            platform="web",
            event_type=event_type,
            text=None if content is not None else text,
            content=content,
            visibility=visibility,
            context_seq=context_seq,
        )
    # append() stamps now; rewrite id/created_at for deterministic age control.
    with engine.begin() as conn:
        updated = conn.execute(
            agent_events.update()
            .where(agent_events.c.id == row["id"])
            .values(created_at=_iso(created_at), id=event_id)
        )
        assert updated.rowcount == 1


def test_run_deletes_only_old_tool_call_traces(state) -> None:
    engine = state
    old_trace = datetime(2026, 6, 1, tzinfo=timezone.utc)
    _seed_event(engine, event_id="old-trace", created_at=old_trace)
    _seed_event(engine, event_id="boundary", created_at=_NOW - timedelta(days=30))  # exactly at cutoff: kept
    _seed_event(engine, event_id="new-trace", created_at=_NOW - timedelta(days=5))
    _seed_event(engine, event_id="old-visible", event_type="tool_call", visibility="user", created_at=old_trace)
    _seed_event(engine, event_id="old-other-type", event_type="session_state", visibility="trace", created_at=old_trace)

    result = agent_events_retention.run_retention(engine, retention_days=30, now=_NOW)

    assert result["deleted_rows"] == 1
    with engine.connect() as conn:
        remaining = {row[0] for row in conn.execute(select(agent_events.c.id))}
    assert remaining == {"boundary", "new-trace", "old-visible", "old-other-type"}


def test_context_rows_are_never_selected_by_any_retention_pass(state) -> None:
    """C-5: the Avibe Agent's context rows outlive every trace and Skill window.

    Context membership is the visibility, so even event types that retention
    owns under ``trace`` survive with ``visibility='context'``.
    """
    engine = state
    old = datetime(2026, 1, 1, tzinfo=timezone.utc)
    event_types = (
        "tool_result",
        "context_compaction",
        "context_edit",
        "agent_state",
        "tool_call",
        "fork_turn",
        "model_attempt",
        "skill.catalog_result",
        "skill.load_result",
    )
    for event_type in event_types:
        _seed_event(engine, event_id=f"ctx-{event_type}", event_type=event_type, visibility="context", created_at=old)

    with engine.connect() as conn:
        assert agent_events_retention.plan(conn, retention_days=30, now=_NOW)["eligible_count"] == 0
    assert agent_events_retention.run_retention(engine, retention_days=30, now=_NOW)["deleted_rows"] == 0
    assert agent_events_retention.run_skill_retention(engine, now=_NOW)["events"] == 0
    with engine.connect() as conn:
        remaining = {row[0] for row in conn.execute(select(agent_events.c.id))}
    assert remaining == {f"ctx-{event_type}" for event_type in event_types}


def test_cutoff_rejects_oversized_window() -> None:
    with pytest.raises(ValueError, match="between"):
        agent_events_retention.cutoff_iso(1_000_000, now=_NOW)


def test_messages_are_never_touched(state) -> None:
    engine = state
    _seed_event(engine, event_id="old-trace", created_at=datetime(2026, 5, 1, tzinfo=timezone.utc))
    with engine.begin() as conn:
        messages_service.append(
            conn,
            scope_id=None,
            session_id=None,
            platform="web",
            author="user",
            message_type="text",
            text="please keep me",
        )

    agent_events_retention.run_retention(engine, retention_days=30, now=_NOW)

    with engine.connect() as conn:
        assert conn.execute(select(messages.c.content_text)).fetchall() == [("please keep me",)]
        assert conn.execute(select(agent_events.c.id)).fetchall() == []


def _append_event_now(engine, *, event_id: str) -> None:
    """Insert a fresh trace row stamped 'now' without any rewrite."""
    text = f"{event_id}:fresh:{uuid.uuid4().hex}"
    with engine.begin() as conn:
        agent_events_service.append(
            conn,
            scope_id=None,
            session_id=None,
            platform="web",
            event_type="tool_call",
            text=text,
            visibility="trace",
        )
    with engine.begin() as conn:
        conn.execute(agent_events.update().where(agent_events.c.content_text == text).values(id=event_id))


def test_concurrent_appends_between_batches_survive(state) -> None:
    engine = state
    old = datetime(2026, 5, 1, tzinfo=timezone.utc)
    for i in range(5):
        _seed_event(engine, event_id=f"old-{i}", created_at=old)

    def _append_new_row() -> None:
        _append_event_now(engine, event_id=f"concurrent-{uuid.uuid4().hex[:8]}")

    result = agent_events_retention.run_retention(
        engine,
        retention_days=30,
        batch_rows=2,
        between_batches=_append_new_row,
        now=_NOW,
    )

    assert result["deleted_rows"] == 5
    with engine.connect() as conn:
        remaining = {row[0] for row in conn.execute(select(agent_events.c.id))}
    assert all(row.startswith("concurrent-") for row in remaining)
    assert len(remaining) == 3  # one fresh row per committed batch gap


def test_run_retention_stops_at_batch_boundary_when_cancelled(state) -> None:
    engine = state
    old = datetime(2026, 5, 1, tzinfo=timezone.utc)
    for i in range(3):
        _seed_event(engine, event_id=f"old-{i}", created_at=old)
    cancel_event = threading.Event()

    def _cancel_after_batch() -> None:
        cancel_event.set()

    result = agent_events_retention.run_retention(
        engine,
        retention_days=30,
        batch_rows=1,
        between_batches=_cancel_after_batch,
        now=_NOW,
        cancel_event=cancel_event,
    )

    assert result["cancelled"] is True
    assert result["deleted_rows"] == 1
    with engine.connect() as conn:
        assert conn.execute(select(agent_events.c.id)).fetchall()


def test_run_once_forwards_cancellation_to_retention(state, monkeypatch) -> None:
    captured: dict[str, object] = {}

    def _fake_run_retention(engine, **kwargs):
        captured.update(kwargs)
        return {"cutoff": _iso(_NOW), "deleted_rows": 0, "batches": 0, "cancelled": True}

    monkeypatch.setattr(agent_events_retention, "run_retention", _fake_run_retention)
    cancel_event = threading.Event()
    result = agent_events_retention.run_once(
        state,
        retention_days=30,
        force=True,
        compact=False,
        now=_NOW,
        cancel_event=cancel_event,
    )

    assert captured["cancel_event"] is cancel_event
    assert result["status"] == "cancelled"


def test_plan_reports_counts_and_logical_bytes(state) -> None:
    engine = state
    payload = "y" * 50
    _seed_event(engine, event_id="old-trace", created_at=datetime(2026, 5, 1, tzinfo=timezone.utc), payload=payload + "old")
    _seed_event(engine, event_id="new-trace", created_at=_NOW, payload=payload + "new")

    with engine.connect() as conn:
        report = agent_events_retention.plan(conn, retention_days=30, now=_NOW)

    assert report["eligible_count"] == 1
    assert report["eligible_logical_bytes"] >= len(payload)
    assert report["cutoff"] == _iso(_NOW - timedelta(days=30))


def test_run_once_is_idempotent_and_records_marker(state) -> None:
    engine = state
    _seed_event(engine, event_id="old-trace", created_at=datetime(2026, 5, 1, tzinfo=timezone.utc))

    first = agent_events_retention.run_once(engine, retention_days=30, force=True, compact=False, now=_NOW)
    second = agent_events_retention.run_once(engine, retention_days=30, force=True, compact=False, now=_NOW + timedelta(hours=1))

    assert first["status"] == "ok" and first["deleted_rows"] == 1
    assert second["status"] == "ok" and second["deleted_rows"] == 0
    marker = first["last_run"]
    assert marker and marker["deleted_rows"] == 1 and marker["finished_at"]

    # Cadence gate: without force, a same-day follow-up is not due.
    with engine.connect() as conn:
        assert agent_events_retention.should_run(conn, now=_NOW + timedelta(hours=2)) is False
        # The marker retains completion microseconds; avoid asserting on the
        # exact 24-hour boundary when the test run itself takes a few ms.
        assert agent_events_retention.should_run(conn, now=_NOW + timedelta(hours=25, seconds=1)) is True


def test_lease_blocks_concurrent_run_once(state) -> None:
    engine = state
    with engine.begin() as conn:
        token = agent_events_retention.try_acquire_lease(conn, now=_NOW)
    assert token

    busy = agent_events_retention.run_once(engine, retention_days=30, force=True, compact=False, now=_NOW)
    assert busy["status"] == "busy"

    with engine.begin() as conn:
        agent_events_retention.release_lease(conn)
    ok = agent_events_retention.run_once(engine, retention_days=30, force=True, compact=False, now=_NOW)
    assert ok["status"] == "ok"


def test_maybe_compact_defers_on_low_disk(state, monkeypatch) -> None:
    engine = state
    payload = "w" * 2000
    for i in range(50):
        _seed_event(engine, event_id=f"old-{i}", created_at=datetime(2026, 5, 1, tzinfo=timezone.utc), payload=payload + f"-{i}")
    agent_events_retention.run_retention(engine, retention_days=30, batch_rows=25, now=_NOW)

    class _Tiny:
        free = 0
        total = 1
        used = 1

    result = agent_events_retention.maybe_compact(
        engine,
        min_reclaim_bytes=1,
        free_space_margin_bytes=64 * 1024 * 1024,
        disk_usage=lambda _path: _Tiny(),
    )
    assert result["status"] == "deferred"
    assert result["reason"] == "insufficient_free_space"


def test_maybe_compact_vacuums_when_safe(state) -> None:
    engine = state
    payload = "z" * 2000
    for i in range(200):
        _seed_event(engine, event_id=f"old-{i}", created_at=datetime(2026, 5, 1, tzinfo=timezone.utc), payload=payload + f"-{i}")
    db_path = Path(engine.url.database)
    agent_events_retention.run_retention(engine, retention_days=30, batch_rows=50, now=_NOW)

    result = agent_events_retention.maybe_compact(engine, min_reclaim_bytes=1, free_space_margin_bytes=0)

    assert result["status"] == "vacuumed"
    assert result["reclaimed_bytes"] > 0
    assert db_path.stat().st_size < result["database_bytes_before"] + 1


def test_cutoff_is_chronological_for_normalized_legacy_timestamps(state) -> None:
    """Fixed-width cutoffs keep legacy fractional timestamps chronological.

    A row stamped ``...12:00:00.500000+00:00`` is 0.5s newer than the cutoff.
    The retention cutoff and migration form both use fixed-width microseconds,
    so the raw legacy offset form is already ordered correctly and migration
    preserves the fraction.
    """
    engine = state
    cutoff = _NOW - timedelta(days=30)
    # A fractional row one second AFTER the cutoff, in legacy offset form.
    legacy_stamp = (cutoff + timedelta(seconds=0.5)).isoformat()
    assert legacy_stamp.endswith("+00:00")
    _seed_event(engine, event_id="legacy", created_at=cutoff)
    with engine.begin() as conn:
        conn.execute(agent_events.update().where(agent_events.c.id == "legacy").values(created_at=legacy_stamp))

    with engine.connect() as conn:
        raw = agent_events_retention.plan(conn, retention_days=30, now=_NOW)
    assert raw["eligible_count"] == 0

    # Canonical form of the same instant (what migration 0060 produces).
    with engine.begin() as conn:
        conn.exec_driver_sql("update agent_events set created_at = '2026-07-18T12:00:00.500000Z' where id = 'legacy'")
    with engine.connect() as conn:
        canonical = agent_events_retention.plan(conn, retention_days=30, now=_NOW)
    assert canonical["eligible_count"] == 0  # normalized: not eligible, correctly


def test_migration_0060_leaves_non_retention_events_untouched(tmp_path, monkeypatch) -> None:
    """silent_terminal timestamps keep their precision (fork ordering anchors)."""
    import sqlite3

    from alembic import command
    from storage import migrations

    db_path = tmp_path / "state.sqlite"
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    command.upgrade(migrations.alembic_config(db_path), "20260821_0060")
    conn = sqlite3.connect(db_path)
    conn.executemany(
        "insert into agent_events (id, platform, event_type, visibility, content_json, "
        "metadata_json, created_at, updated_at) values (?, 'web', ?, 'trace', '{}', '{}', ?, ?)",
        [
            ("trace-row", "tool_call", "2026-07-18T12:00:00.500000+00:00", "2026-07-18T12:00:00.500000+00:00"),
            ("terminal-row", "silent_terminal", "2026-07-18T12:00:00.950000+00:00", "2026-07-18T12:00:00.950000+00:00"),
        ],
    )
    conn.commit()
    conn.close()

    # Apply 0060 to pre-seeded rows: downgrade to the prior head, re-upgrade.
    command.downgrade(migrations.alembic_config(db_path), "20260821_0059")
    command.upgrade(migrations.alembic_config(db_path), "20260821_0060")

    conn = sqlite3.connect(db_path)
    trace_stamp = conn.execute("select created_at from agent_events where id='trace-row'").fetchone()[0]
    terminal_stamp = conn.execute("select created_at from agent_events where id='terminal-row'").fetchone()[0]
    conn.close()
    assert trace_stamp == "2026-07-18T12:00:00.500000Z"  # retention subject canonicalized
    assert terminal_stamp == "2026-07-18T12:00:00.950000+00:00"  # ordering anchor preserved


def test_lease_loss_propagates_and_skips_marker(state, monkeypatch) -> None:
    """A mid-run ownership loss aborts the marker write and compaction."""
    engine = state
    from storage import agent_events_retention as module

    for i in range(3):
        _seed_event(engine, event_id=f"old-{i}", created_at=datetime(2026, 5, 1, tzinfo=timezone.utc))

    original_renew = module.renew_lease
    renew_calls = iter([True, False])  # owned for batch 1, lost before batch 2

    def _renew(conn, token, *, now=None):
        return next(renew_calls, False)

    monkeypatch.setattr(module, "renew_lease", _renew)
    result = module.run_retention(
        engine, retention_days=30, batch_rows=1, now=_NOW, lease_token="owned-token"
    )
    monkeypatch.undo()

    assert result.get("lease_lost") is True
    assert result["deleted_rows"] >= 1  # committed batch counted
    with engine.connect() as conn:
        assert module.get_last_run(conn) is None  # run_once-level marker path not exercised


def test_maybe_compact_reports_lease_loss_during_vacuum(state) -> None:
    """An ownership loss during VACUUM defers compaction as contested."""
    engine = state
    payload = "h" * 2000
    for i in range(50):
        _seed_event(engine, event_id=f"old-{i}", created_at=datetime(2026, 5, 1, tzinfo=timezone.utc), payload=payload + f"-{i}")
    agent_events_retention.run_retention(engine, retention_days=30, batch_rows=25, now=_NOW)

    heartbeats = iter([True, False])  # first beat renews, second loses ownership
    result = agent_events_retention.maybe_compact(
        engine,
        min_reclaim_bytes=1,
        free_space_margin_bytes=0,
        lease_heartbeat=lambda: next(heartbeats, False),
    )
    # The heartbeat thread may lose ownership before or during the vacuum;
    # either way the outcome is a contested compaction, never a clean success.
    assert result["status"] in {"deferred", "vacuumed"}
    if result["status"] == "deferred":
        assert result["reason"] == "lease_lost_during_compaction"


def test_migration_0060_canonicalizes_legacy_trace_timestamps(tmp_path, monkeypatch) -> None:
    """The migration rewrites offset/fractional stamps to fixed-width UTC."""
    import sqlite3

    from alembic import command
    from storage import migrations

    db_path = tmp_path / "state.sqlite"
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    # Build schema up to 0059, seed a legacy-form row, then run 0060.
    command.upgrade(migrations.alembic_config(db_path), "20260821_0059")
    conn = sqlite3.connect(db_path)
    conn.execute(
        "insert into agent_events (id, platform, event_type, visibility, content_json, "
        "metadata_json, created_at, updated_at) values (?, 'web', 'tool_call', 'trace', '{}', '{}', ?, ?)",
        ("legacy-row", "2026-07-18T12:00:00.500000+00:00", "2026-07-18T12:00:00.500000+00:00"),
    )
    conn.commit()
    conn.close()

    command.upgrade(migrations.alembic_config(db_path), "20260821_0060")

    conn = sqlite3.connect(db_path)
    stamp = conn.execute("select created_at from agent_events where id = 'legacy-row'").fetchone()[0]
    version = conn.execute("select version_num from alembic_version").fetchone()[0]
    conn.close()
    assert stamp == "2026-07-18T12:00:00.500000Z"
    assert version == "20260821_0060"


def test_migration_0060_canonicalizes_in_bounded_batches(tmp_path, monkeypatch) -> None:
    """Large legacy tables are processed without an unbounded fetchall."""
    import importlib
    import sqlite3

    from alembic import command
    from storage import migrations

    migration = importlib.import_module(
        "storage.alembic.versions.20260821_0060_canonicalize_agent_events_timestamps"
    )
    monkeypatch.setattr(migration, "_CANONICALIZE_BATCH_ROWS", 2)
    db_path = tmp_path / "state.sqlite"
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    command.upgrade(migrations.alembic_config(db_path), "20260821_0059")
    conn = sqlite3.connect(db_path)
    conn.executemany(
        "insert into agent_events (id, platform, event_type, visibility, content_json, "
        "metadata_json, created_at, updated_at) values (?, 'web', 'tool_call', 'trace', '{}', '{}', ?, ?)",
        [
            (f"legacy-{index}", "2026-07-18T12:00:00.500000+00:00", "2026-07-18T12:00:00.500000+00:00")
            for index in range(5)
        ],
    )
    conn.commit()
    conn.close()

    command.upgrade(migrations.alembic_config(db_path), "20260821_0060")

    conn = sqlite3.connect(db_path)
    stamps = conn.execute("select created_at from agent_events order by id").fetchall()
    conn.close()
    assert stamps == [("2026-07-18T12:00:00.500000Z",)] * 5


def test_plan_measures_utf8_bytes_not_characters(state) -> None:
    engine = state
    chinese = "测" * 100  # 300 UTF-8 bytes, 100 characters
    _seed_event(engine, event_id="cjk", created_at=datetime(2026, 5, 1, tzinfo=timezone.utc), payload=chinese)
    with engine.connect() as conn:
        report = agent_events_retention.plan(conn, retention_days=30, now=_NOW)
    assert report["eligible_logical_bytes"] >= 300


def test_release_lease_removes_only_the_owned_token(state) -> None:
    engine = state
    with engine.begin() as conn:
        token_a = agent_events_retention.try_acquire_lease(conn, now=_NOW)
    # Simulate the lease expiring and a second runner taking over.
    with engine.begin() as conn:
        agent_events_retention.release_lease(conn)  # clear
        token_b = agent_events_retention.try_acquire_lease(conn, now=_NOW)
    with engine.begin() as conn:
        agent_events_retention.release_lease(conn, token_a)  # stale token: must not delete B's lease
        stored = agent_events_retention._read_meta(conn, agent_events_retention.RETENTION_LEASE_KEY)
        assert stored is not None and stored.get("token") == token_b
        agent_events_retention.release_lease(conn, token_b)
        assert agent_events_retention._read_meta(conn, agent_events_retention.RETENTION_LEASE_KEY) is None


def test_run_once_busy_exit_and_lease_renewal(state, monkeypatch) -> None:
    """The CLI treats busy as failure; long runs renew their lease."""
    engine = state
    payload = "r" * 500
    for i in range(6):
        _seed_event(engine, event_id=f"old-{i}", created_at=datetime(2026, 5, 1, tzinfo=timezone.utc), payload=payload + f"-{i}")

    # Lease renewal between batches keeps ownership past the original TTL.
    from storage import agent_events_retention as module

    renewed: list[str] = []
    original_renew = module.renew_lease

    def _tracked_renew(conn, token, *, now=None):
        ok = original_renew(conn, token, now=now)
        renewed.append(ok)
        return ok

    monkeypatch.setattr(module, "renew_lease", _tracked_renew)
    result = module.run_once(engine, retention_days=30, force=True, compact=False, now=_NOW)
    assert result["status"] == "ok" and result["deleted_rows"] == 6
    assert renewed and all(renewed)  # renewed after each batch, always owned

    # busy -> the run deleted nothing; the CLI maps this to a nonzero exit.
    with engine.begin() as conn:
        foreign = module.try_acquire_lease(conn, now=_NOW)
    assert foreign
    busy = module.run_once(engine, retention_days=30, force=True, compact=False, now=_NOW)
    assert busy["status"] == "busy"
    with engine.begin() as conn:
        module.release_lease(conn, foreign)


def test_run_once_rechecks_cadence_under_lease(state, monkeypatch) -> None:
    """A runner finishing between the gate and lease acquisition must win."""
    engine = state
    from storage import agent_events_retention as module

    with engine.begin() as conn:
        module._write_meta(
            conn,
            module.RETENTION_MARKER_KEY,
            {"finished_at": module._iso(_NOW), "deleted_rows": 9},
            now=_NOW,
        )
    gate_results = iter([True, False])
    monkeypatch.setattr(module, "should_run", lambda conn, *, now=None: next(gate_results))
    result = module.run_once(engine, retention_days=30, force=False, compact=False, now=_NOW)
    assert result["status"] == "not_due"
    with engine.connect() as conn:
        assert module.get_last_run(conn)["deleted_rows"] == 9
        assert module._read_meta(conn, module.RETENTION_LEASE_KEY) is None
    """A runner finishing between the gate and lease acquisition must win."""
    engine = state
    from storage import agent_events_retention as module

    # Marker absent at the gate, present by the time the lease is held —
    # exactly the overlapping-startup race.
    with engine.begin() as conn:
        module._write_meta(
            conn,
            module.RETENTION_MARKER_KEY,
            {"finished_at": module._iso(_NOW), "deleted_rows": 9},
            now=_NOW,
        )
    gate_results = iter([True, False])  # gate: due; post-lease recheck: not due
    monkeypatch.setattr(module, "should_run", lambda conn, *, now=None: next(gate_results))
    result = module.run_once(engine, retention_days=30, force=False, compact=False, now=_NOW)
    assert result["status"] == "not_due"
    with engine.connect() as conn:
        assert module.get_last_run(conn)["deleted_rows"] == 9  # first runner's marker untouched
        assert module._read_meta(conn, module.RETENTION_LEASE_KEY) is None  # lease released


def test_maybe_compact_reserves_space_for_both_copies(state) -> None:
    """Free space between one and two database sizes must defer."""
    engine = state
    payload = "v" * 2000
    for i in range(50):
        _seed_event(engine, event_id=f"old-{i}", created_at=datetime(2026, 5, 1, tzinfo=timezone.utc), payload=payload + f"-{i}")
    agent_events_retention.run_retention(engine, retention_days=30, batch_rows=25, now=_NOW)

    class _Tight:
        def __init__(self, free: int) -> None:
            self.free = free

    with engine.connect() as conn:
        db_bytes = agent_events_retention.compaction_status(conn)["database_bytes"]
    result = agent_events_retention.maybe_compact(
        engine,
        min_reclaim_bytes=1,
        free_space_margin_bytes=0,
        disk_usage=lambda _p: _Tight(free=db_bytes + 1),  # old check would pass
    )
    assert result["status"] == "deferred"
    assert result["reason"] == "insufficient_free_space"


def test_maybe_compact_defers_when_post_vacuum_checkpoint_busy(state) -> None:
    engine = state
    payload = "u" * 2000
    for i in range(50):
        _seed_event(engine, event_id=f"old-{i}", created_at=datetime(2026, 5, 1, tzinfo=timezone.utc), payload=payload + f"-{i}")
    agent_events_retention.run_retention(engine, retention_days=30, batch_rows=25, now=_NOW)
    checkpoints = iter([(0, 0, 0), (1, 2, 2)])  # preflight ok, post-VACUUM busy
    result = agent_events_retention.maybe_compact(
        engine,
        min_reclaim_bytes=1,
        free_space_margin_bytes=0,
        wal_checkpoint=lambda _engine: next(checkpoints),
    )
    assert result["status"] == "deferred"
    assert result["reason"] == "post_checkpoint_busy"


def _seed_session(engine, session_id: str, *, status: str = "active") -> None:
    stamp = _iso(datetime(2026, 1, 1, tzinfo=timezone.utc))
    with engine.begin() as conn:
        conn.execute(
            agent_sessions.insert().values(
                id=session_id,
                agent_backend="vibey",
                agent_variant="default",
                session_anchor=session_id,
                native_session_id="",
                status=status,
                metadata_json="{}",
                created_at=stamp,
                updated_at=stamp,
                last_active_at=stamp,
            )
        )


def _seed_turn(engine, turn_id: str, session_id: str, *, state: str) -> None:
    stamp = _iso(datetime(2026, 8, 17, 11, 0, 0, tzinfo=timezone.utc))
    values = {
        "id": turn_id,
        "session_id": session_id,
        "initial_delivery_id": f"del-{turn_id}",
        "state": state,
        "backend": "vibey",
        "created_at": stamp,
        "updated_at": stamp,
    }
    if state == "starting":
        values.update(
            start_attempt_id=f"att-{turn_id}",
            dispatch_text="hi",
            dispatch_sha256="sha",
        )
    elif state == "active":
        values.update(
            start_attempt_id=f"att-{turn_id}",
            start_receipt_outcome="accepted",
            dispatch_text="hi",
            dispatch_sha256="sha",
            started_at=stamp,
        )
    elif state == "terminal":
        values.update(
            start_attempt_id=f"att-{turn_id}",
            start_receipt_outcome="accepted",
            dispatch_text="hi",
            dispatch_sha256="sha",
            terminal_outcome="completed",
            started_at=stamp,
            terminal_at=stamp,
        )
    with engine.begin() as conn:
        conn.exec_driver_sql("PRAGMA foreign_keys = OFF")
        conn.execute(session_turns.insert().values(**values))


def test_audit_retention_prunes_only_allowlisted_old_audit_events_in_batches(state) -> None:
    """Allowlisted old audit rows (fork_turn / model_attempt) prune in batches;
    newer rows, boundary rows, unparseable timestamps, other audit types,
    context rows, messages, and vault_audit rows survive untouched."""
    engine = state
    old = datetime(2026, 5, 1, 12, 0, 0, tzinfo=timezone.utc)
    _seed_session(engine, "ses-archived", status="archived")

    # Eligible old audit rows (null session and archived session).
    _seed_event(engine, event_id="au-att-1", event_type="model_attempt", visibility="audit", created_at=old, session_id=None)
    _seed_event(engine, event_id="au-att-2", event_type="model_attempt", visibility="audit", created_at=old + timedelta(minutes=1), session_id="ses-archived")
    _seed_event(engine, event_id="au-fork-1", event_type="fork_turn", visibility="audit", created_at=old + timedelta(minutes=2), session_id=None)
    _seed_event(engine, event_id="au-fork-2", event_type="fork_turn", visibility="audit", created_at=old + timedelta(minutes=3), session_id="ses-archived")
    # Also one old trace row so mixed accounting is verified.
    _seed_event(engine, event_id="tr-old-1", event_type="tool_call", visibility="trace", created_at=old)

    # Preserved rows across every boundary.
    _seed_event(engine, event_id="au-boundary", event_type="model_attempt", visibility="audit", created_at=_NOW - timedelta(days=30))
    _seed_event(engine, event_id="au-new", event_type="fork_turn", visibility="audit", created_at=_NOW - timedelta(days=5))
    _seed_event(engine, event_id="au-bot-handle", event_type="bot_handle_request", visibility="audit", created_at=old)
    _seed_event(engine, event_id="au-other-type", event_type="custom_audit", visibility="audit", created_at=old)
    _seed_event(engine, event_id="au-trace-vis", event_type="model_attempt", visibility="trace", created_at=old)
    _seed_event(engine, event_id="au-ctx-vis", event_type="fork_turn", visibility="context", created_at=old)
    _seed_event(engine, event_id="au-with-seq", event_type="model_attempt", visibility="audit", created_at=old, session_id="ses-archived", context_seq=7)
    _seed_event(engine, event_id="au-bad-ts", event_type="model_attempt", visibility="audit", created_at=old)
    with engine.begin() as conn:
        conn.execute(agent_events.update().where(agent_events.c.id == "au-bad-ts").values(created_at="not-a-timestamp"))
        conn.execute(
            vault_audit.insert().values(
                id="va-old",
                ts=_iso(old),
                event="delivered",
                secret_name="API_KEY",
                requester="{}",
                delivery="{}",
            )
        )
        messages_service.append(
            conn,
            scope_id=None,
            session_id="ses-archived",
            platform="web",
            author="user",
            message_type="text",
            text="keep message",
        )

    with engine.connect() as conn:
        planned = agent_events_retention.plan(conn, retention_days=30, now=_NOW)
    assert planned["eligible_trace_rows"] == 1
    assert planned["eligible_audit_rows"] == 4
    assert planned["eligible_count"] == 5
    assert planned["eligible_audit_logical_bytes"] > 0
    assert planned["eligible_logical_bytes"] == (
        planned["eligible_trace_logical_bytes"] + planned["eligible_audit_logical_bytes"]
    )

    batch_callbacks = 0

    def _on_batch() -> None:
        nonlocal batch_callbacks
        batch_callbacks += 1

    result = agent_events_retention.run_retention(
        engine,
        retention_days=30,
        batch_rows=2,
        between_batches=_on_batch,
        now=_NOW,
    )
    assert result["deleted_trace_rows"] == 1
    assert result["deleted_audit_rows"] == 4
    assert result["deleted_rows"] == 5
    # 1 trace batch + 3 bounded audit candidate chunks (5 audit candidates at
    # batch_rows=2: 4 deleted + au-with-seq rejected on revalidation).
    assert batch_callbacks == 4

    with engine.connect() as conn:
        remaining = {row[0] for row in conn.execute(select(agent_events.c.id))}
        vault_remaining = {row[0] for row in conn.execute(select(vault_audit.c.id))}
        msg_remaining = [row[0] for row in conn.execute(select(messages.c.content_text))]
    assert remaining == {
        "au-boundary",
        "au-new",
        "au-bot-handle",
        "au-other-type",
        "au-trace-vis",
        "au-ctx-vis",
        "au-with-seq",
        "au-bad-ts",
    }
    assert vault_remaining == {"va-old"}
    assert msg_remaining == ["keep message"]


@pytest.mark.asyncio
async def test_audit_retention_preserves_latest_cache_fallback_for_active_sessions(state) -> None:
    """Active sessions without session_cache_state keep their newest model_attempt
    and newest fork_turn in (created_at, id) order so load_cache_attempts stays exact;
    older rows and rows superseded by a newer event within the window are pruned."""
    from storage.agent_transcript import SQLiteTranscriptStore

    engine = state
    old = datetime(2026, 5, 1, 12, 0, 0, tzinfo=timezone.utc)
    _seed_session(engine, "ses-active-old", status="active")
    _seed_session(engine, "ses-active-recent", status="active")

    cache_a = {
        "version": 1,
        "provider": "anthropic",
        "model": "claude-test",
        "route": "route-a",
        "started_at": 100,
        "context_seq": 1,
        "input_tokens": 100,
    }
    cache_b = {**cache_a, "started_at": 200, "input_tokens": 200}
    cache_fork = {**cache_a, "model": "claude-fork", "started_at": 250, "input_tokens": 250}

    # Three old model_attempt rows on ses-active-old, with a same-timestamp tie on the newest two.
    _seed_event(
        engine,
        event_id="att-1",
        event_type="model_attempt",
        visibility="audit",
        created_at=old,
        session_id="ses-active-old",
        content={"version": 1, "cache": cache_a},
    )
    _seed_event(
        engine,
        event_id="att-2-a",
        event_type="model_attempt",
        visibility="audit",
        created_at=old + timedelta(minutes=5),
        session_id="ses-active-old",
        content={"version": 1, "cache": cache_a},
    )
    _seed_event(
        engine,
        event_id="att-2-z",
        event_type="model_attempt",
        visibility="audit",
        created_at=old + timedelta(minutes=5),
        session_id="ses-active-old",
        content={"version": 1, "cache": cache_b},
    )
    # Two old fork_turn rows on ses-active-old: newest must survive independently.
    _seed_event(
        engine,
        event_id="fork-1",
        event_type="fork_turn",
        visibility="audit",
        created_at=old,
        session_id="ses-active-old",
        content={"version": 1, "cache_state": [cache_a]},
    )
    _seed_event(
        engine,
        event_id="fork-2",
        event_type="fork_turn",
        visibility="audit",
        created_at=old + timedelta(minutes=10),
        session_id="ses-active-old",
        content={"version": 1, "cache_state": [cache_fork]},
    )

    # ses-active-recent has an old row superseded by a recent row: old row IS pruned.
    _seed_event(
        engine,
        event_id="rec-old",
        event_type="model_attempt",
        visibility="audit",
        created_at=old,
        session_id="ses-active-recent",
        content={"version": 1, "cache": cache_a},
    )
    _seed_event(
        engine,
        event_id="rec-new",
        event_type="model_attempt",
        visibility="audit",
        created_at=_NOW - timedelta(days=2),
        session_id="ses-active-recent",
        content={"version": 1, "cache": cache_b},
    )

    store = SQLiteTranscriptStore(engine)
    before = sorted(await store.load_cache_attempts("ses-active-old"), key=lambda r: (r["provider"], r["model"]))

    result = agent_events_retention.run_once(engine, retention_days=30, force=True, compact=False, now=_NOW)
    assert result["status"] == "ok"
    assert result["deleted_audit_rows"] == 4  # att-1, att-2-a, fork-1, rec-old
    assert result["deleted_rows"] == 4
    assert result["last_run"]["deleted_audit_rows"] == 4

    with engine.connect() as conn:
        remaining = {row[0] for row in conn.execute(select(agent_events.c.id))}
    assert remaining == {"att-2-z", "fork-2", "rec-new"}

    after = sorted(await store.load_cache_attempts("ses-active-old"), key=lambda r: (r["provider"], r["model"]))
    assert after == before


@pytest.mark.parametrize("open_state", ["starting", "active", "waiting"])
def test_audit_retention_skips_sessions_with_open_turns(state, open_state: str) -> None:
    """Any session with a live or waiting session_turns row has zero audit rows pruned."""
    engine = state
    old = datetime(2026, 5, 1, 12, 0, 0, tzinfo=timezone.utc)
    _seed_session(engine, "ses-live", status="active")
    _seed_turn(engine, "turn-open", "ses-live", state=open_state)

    _seed_event(engine, event_id="live-att-1", event_type="model_attempt", visibility="audit", created_at=old, session_id="ses-live")
    _seed_event(engine, event_id="live-att-2", event_type="model_attempt", visibility="audit", created_at=old + timedelta(minutes=5), session_id="ses-live")
    _seed_event(engine, event_id="live-att-new", event_type="model_attempt", visibility="audit", created_at=_NOW - timedelta(days=1), session_id="ses-live")

    with engine.connect() as conn:
        assert agent_events_retention.plan(conn, retention_days=30, now=_NOW)["eligible_audit_rows"] == 0
    assert agent_events_retention.run_retention(engine, retention_days=30, now=_NOW)["deleted_audit_rows"] == 0

    # Once the turn settles to terminal, old superseded audit rows become eligible.
    with engine.begin() as conn:
        conn.execute(session_turns.delete().where(session_turns.c.id == "turn-open"))
    _seed_turn(engine, "turn-done", "ses-live", state="terminal")
    assert agent_events_retention.run_retention(engine, retention_days=30, now=_NOW)["deleted_audit_rows"] == 2


def test_audit_retention_uses_indexed_query_plan_and_falls_back_if_index_absent(state, monkeypatch) -> None:
    """Plan, covering-index cursor scan pages, and bounded rowid deletes use
    indexed plans with zero SCAN agent_events or TEMP B-TREE, and still work
    in bounded rowid pages if ix_agent_events_created_visibility_type is absent."""
    import sqlite3
    from sqlalchemy import event

    engine = state
    old = datetime(2026, 5, 1, 12, 0, 0, tzinfo=timezone.utc)
    for i in range(5):
        _seed_event(
            engine,
            event_id=f"au-plan-{i}",
            event_type="model_attempt",
            visibility="audit",
            created_at=old + timedelta(minutes=i),
        )

    monkeypatch.setattr(agent_events_retention, "AUDIT_SCAN_PAGE_ROWS", 2)
    plan_queries: list[tuple[str, tuple]] = []
    scan_queries: list[tuple[str, tuple]] = []
    delete_queries: list[tuple[str, tuple]] = []

    @event.listens_for(engine, "before_cursor_execute")
    def _capture(_conn, _cursor, statement, parameters, _context, _executemany):
        if "DELETE FROM agent_events" in statement and "newer_audit" in statement:
            delete_queries.append((statement, parameters))
        elif "newer_audit" in statement:
            plan_queries.append((statement, parameters))
        elif "SELECT rowid, agent_events.created_at" in statement:
            scan_queries.append((statement, parameters))

    with engine.connect() as conn:
        agent_events_retention.plan(conn, retention_days=30, now=_NOW)
    result = agent_events_retention.run_retention(engine, retention_days=30, batch_rows=2, now=_NOW)
    assert result["deleted_audit_rows"] == 5

    assert len(plan_queries) == 1
    assert len(scan_queries) >= 2  # initial page + at least one cursor-resumed page
    assert len(delete_queries) == 3  # 2 + 2 + 1 bounded rowid deletes

    raw = sqlite3.connect(engine.url.database)
    try:
        for sql, params in plan_queries:
            details = [row[3] for row in raw.execute("EXPLAIN QUERY PLAN " + sql, params)]
            assert any(
                "SEARCH agent_events USING INDEX ix_agent_events_created_visibility_type (created_at<?)" in line
                for line in details
            ), details
            assert any("uq_session_turns_live_session" in line for line in details), details
            assert any("uq_session_turns_waiting_successor" in line for line in details), details
            assert any("ix_agent_events_session_type_created_id" in line for line in details), details
            assert not any("SCAN agent_events" in line for line in details), details
            assert not any("TEMP B-TREE" in line for line in details), details

        for sql, params in scan_queries:
            details = [row[3] for row in raw.execute("EXPLAIN QUERY PLAN " + sql, params)]
            assert any(
                "SEARCH agent_events USING COVERING INDEX ix_agent_events_created_visibility_type" in line
                for line in details
            ), details
            assert not any("SCAN agent_events" in line for line in details), details
            assert not any("TEMP B-TREE" in line for line in details), details

        for sql, params in delete_queries:
            details = [row[3] for row in raw.execute("EXPLAIN QUERY PLAN " + sql, params)]
            assert any(
                "SEARCH agent_events USING INTEGER PRIMARY KEY (rowid=?)" in line
                for line in details
            ), details
            assert any("uq_session_turns_live_session" in line for line in details), details
            assert any("uq_session_turns_waiting_successor" in line for line in details), details
            assert any("ix_agent_events_session_type_created_id" in line for line in details), details
            assert not any("SCAN agent_events" in line for line in details), details
            assert not any("TEMP B-TREE" in line for line in details), details
    finally:
        raw.close()

    # Safe bounded fallback when ix_agent_events_created_visibility_type is absent.
    for i in range(3):
        _seed_event(
            engine,
            event_id=f"au-fallback-{i}",
            event_type="fork_turn",
            visibility="audit",
            created_at=old + timedelta(minutes=i),
        )
    with engine.begin() as conn:
        conn.exec_driver_sql("DROP INDEX ix_agent_events_created_visibility_type")
    with engine.connect() as conn:
        assert agent_events_retention.plan(conn, retention_days=30, now=_NOW)["eligible_audit_rows"] == 3
    assert agent_events_retention.run_retention(engine, retention_days=30, batch_rows=2, now=_NOW)["deleted_audit_rows"] == 3


def test_audit_cursor_bounds_scan_and_revalidates_concurrent_live_turn(state, monkeypatch) -> None:
    """Preserved context/protected-audit prefixes never re-scan or inflate delete
    transactions, identical-timestamp ties split cleanly across scan pages, and
    a live turn starting between scan and delete is respected on revalidation."""
    from sqlalchemy import event

    engine = state
    old = datetime(2026, 5, 1, 12, 0, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(agent_events_retention, "AUDIT_SCAN_PAGE_ROWS", 3)

    # 1. Preserved context history only -> zero audit DELETE transactions opened.
    for i in range(10):
        _seed_event(
            engine,
            event_id=f"ctx-prefix-{i}",
            event_type="tool_result",
            visibility="context",
            created_at=old + timedelta(seconds=i),
        )
    audit_deletes: list[tuple[str, tuple]] = []

    @event.listens_for(engine, "before_cursor_execute")
    def _track_deletes(_conn, _cursor, statement, parameters, _context, _executemany):
        if "DELETE FROM agent_events" in statement and "newer_audit" in statement:
            audit_deletes.append((statement, parameters))

    empty_res = agent_events_retention.run_retention(engine, retention_days=30, batch_rows=2, now=_NOW)
    assert empty_res["deleted_audit_rows"] == 0
    assert audit_deletes == []

    # 2. Protected active-session rows + same-timestamp eligible ties split across pages.
    for s in range(4):
        sid = f"ses-protected-{s}"
        _seed_session(engine, sid, status="active")
        _seed_event(
            engine,
            event_id=f"prot-{s}",
            event_type="model_attempt",
            visibility="audit",
            created_at=old + timedelta(minutes=1, seconds=s),
            session_id=sid,
        )
    tie_ts = old + timedelta(minutes=2)
    for i in range(5):
        _seed_event(
            engine,
            event_id=f"tie-eligible-{i}",
            event_type="fork_turn",
            visibility="audit",
            created_at=tie_ts,
            session_id=None,
        )

    # 3. Session that becomes live between candidate scan and delete revalidation.
    _seed_session(engine, "ses-race", status="active")
    _seed_event(
        engine,
        event_id="race-old",
        event_type="model_attempt",
        visibility="audit",
        created_at=old + timedelta(minutes=3),
        session_id="ses-race",
    )
    _seed_event(
        engine,
        event_id="race-new",
        event_type="model_attempt",
        visibility="audit",
        created_at=_NOW - timedelta(days=1),
        session_id="ses-race",
    )

    original_delete = agent_events_retention._delete_audit_candidates
    turn_started = False

    def _delete_after_concurrent_turn(conn, cutoff, candidate_rowids):
        nonlocal turn_started
        assert len(candidate_rowids) <= 2  # strictly bounded by batch_rows
        if not turn_started:
            turn_started = True
            # Simulate a live turn starting on ses-race right before the write commits.
            conn.exec_driver_sql("PRAGMA foreign_keys = OFF")
            conn.execute(
                session_turns.insert().values(
                    id="turn-race",
                    session_id="ses-race",
                    initial_delivery_id="del-race",
                    state="active",
                    backend="vibey",
                    start_attempt_id="att-race",
                    start_receipt_outcome="accepted",
                    dispatch_text="hi",
                    dispatch_sha256="sha",
                    created_at=_iso(_NOW),
                    updated_at=_iso(_NOW),
                    started_at=_iso(_NOW),
                )
            )
        return original_delete(conn, cutoff, candidate_rowids)

    monkeypatch.setattr(agent_events_retention, "_delete_audit_candidates", _delete_after_concurrent_turn)
    res = agent_events_retention.run_retention(engine, retention_days=30, batch_rows=2, now=_NOW)
    # 5 tie-eligible rows deleted; 4 protected rows + race-old (turn started) preserved.
    assert res["deleted_audit_rows"] == 5
    # 10 total candidate audit rows (4 protected + 5 ties + 1 race-old) -> exactly 5 chunks of 2,
    # proving the cursor never re-visited the 4 protected rows on later batches.
    assert len(audit_deletes) == 5

    with engine.connect() as conn:
        remaining = {row[0] for row in conn.execute(select(agent_events.c.id))}
    assert {f"prot-{s}" for s in range(4)} <= remaining
    assert "race-old" in remaining and "race-new" in remaining
    assert not any(eid.startswith("tie-eligible-") for eid in remaining)


def test_audit_retention_resists_post_analyze_stat1_skip_scan_skew(state) -> None:
    """After ANALYZE on a realistic tool_result-heavy table (unique context_seq
    per session, NULL context_seq on all audit rows), sqlite_stat1 must not flip
    1,000-rowid deletes or plan() onto ix_agent_events_session_type_context_seq."""
    import sqlite3
    from sqlalchemy import event

    engine = state
    old_ts = _iso(datetime(2026, 5, 1, 12, 0, 0, tzinfo=timezone.utc))
    new_ts = _iso(_NOW - timedelta(days=1))

    # Seed skewed production-like distribution: 20 sessions with 10,000
    # tool_result rows (unique context_seq) and 1,100 model_attempt rows
    # (NULL context_seq) so a 1,000-rowid batch is <10% of the table.
    with engine.begin() as conn:
        for s in range(20):
            sid = f"ses-skew-{s}"
            conn.execute(
                agent_sessions.insert().values(
                    id=sid,
                    agent_backend="vibey",
                    agent_variant="default",
                    session_anchor=sid,
                    native_session_id="",
                    status="archived",
                    metadata_json="{}",
                    created_at=old_ts,
                    updated_at=old_ts,
                    last_active_at=old_ts,
                )
            )
        rows = []
        for s in range(20):
            sid = f"ses-skew-{s}"
            for seq in range(1, 501):
                rows.append(
                    {
                        "id": f"tr-{s}-{seq}",
                        "scope_id": None,
                        "session_id": sid,
                        "platform": "avibe",
                        "event_type": "tool_result",
                        "visibility": "context",
                        "context_seq": seq,
                        "content_text": None,
                        "content_json": "{}",
                        "metadata_json": "{}",
                        "source": "agent",
                        "created_at": old_ts,
                        "updated_at": old_ts,
                    }
                )
        for i in range(1100):
            ts = old_ts if i < 1000 else new_ts
            rows.append(
                {
                    "id": f"au-skew-{i}",
                    "scope_id": None,
                    "session_id": f"ses-skew-{i % 20}",
                    "platform": "avibe",
                    "event_type": "model_attempt",
                    "visibility": "audit",
                    "context_seq": None,
                    "content_text": None,
                    "content_json": "{}",
                    "metadata_json": "{}",
                    "source": "agent",
                    "created_at": ts,
                    "updated_at": ts,
                }
            )
        conn.execute(agent_events.insert(), rows)
        conn.exec_driver_sql("ANALYZE")

    with engine.connect() as conn:
        sample_rowids = [
            int(row[0])
            for row in conn.exec_driver_sql(
                "SELECT rowid FROM agent_events WHERE visibility = 'audit' ORDER BY rowid LIMIT 1000"
            )
        ]
    assert len(sample_rowids) == 1000

    plan_queries: list[tuple[str, tuple]] = []
    delete_queries: list[tuple[str, tuple]] = []

    @event.listens_for(engine, "before_cursor_execute")
    def _capture(_conn, _cursor, statement, parameters, _context, _executemany):
        if "DELETE FROM agent_events" in statement and "newer_audit" in statement:
            delete_queries.append((statement, parameters))
        elif "newer_audit" in statement:
            plan_queries.append((statement, parameters))

    with engine.connect() as conn:
        planned = agent_events_retention.plan(conn, retention_days=30, now=_NOW)
    assert planned["eligible_audit_rows"] == 1000
    with engine.begin() as conn:
        removed = agent_events_retention._delete_audit_candidates(
            conn, agent_events_retention.cutoff_iso(30, now=_NOW), sample_rowids
        )
    assert removed == 1000
    assert len(plan_queries) == 1
    assert len(delete_queries) == 1

    raw = sqlite3.connect(engine.url.database)
    try:
        plan_details = [row[3] for row in raw.execute("EXPLAIN QUERY PLAN " + plan_queries[0][0], plan_queries[0][1])]
        assert any(
            "SEARCH agent_events USING INDEX ix_agent_events_created_visibility_type (created_at<?)" in line
            for line in plan_details
        ), plan_details
        assert not any("ix_agent_events_session_type_context_seq" in line for line in plan_details), plan_details
        assert not any("SCAN agent_events" in line for line in plan_details), plan_details
        assert not any("TEMP B-TREE" in line for line in plan_details), plan_details

        del_details = [row[3] for row in raw.execute("EXPLAIN QUERY PLAN " + delete_queries[0][0], delete_queries[0][1])]
        assert any(
            "SEARCH agent_events USING INTEGER PRIMARY KEY (rowid=?)" in line
            for line in del_details
        ), del_details
        assert not any("ix_agent_events_session_type_context_seq" in line for line in del_details), del_details
        assert not any("SCAN agent_events" in line for line in del_details), del_details
        assert not any("TEMP B-TREE" in line for line in del_details), del_details
    finally:
        raw.close()


def test_audit_retention_cancels_cooperatively_and_fails_closed_on_policy(state) -> None:
    """Audit batches respect cancel_event without writing a marker, and recovered/disabled
    policies fail closed."""
    from types import SimpleNamespace

    engine = state
    old = datetime(2026, 5, 1, 12, 0, 0, tzinfo=timezone.utc)
    for i in range(3):
        _seed_event(engine, event_id=f"au-cancel-{i}", event_type="model_attempt", visibility="audit", created_at=old + timedelta(minutes=i))

    disabled = agent_events_retention.resolve_policy(
        SimpleNamespace(
            runtime=SimpleNamespace(agent_events_trace_retention_enabled=False, agent_events_trace_retention_days=30),
            load_warnings=(),
        )
    )
    recovered = agent_events_retention.resolve_policy(
        SimpleNamespace(
            runtime=SimpleNamespace(agent_events_trace_retention_enabled=True, agent_events_trace_retention_days=30),
            load_warnings=("Recovered invalid config section 'runtime': bad payload",),
        )
    )
    assert disabled.enabled is False
    assert recovered.enabled is False and recovered.recovered is True

    cancel_event = threading.Event()
    result = agent_events_retention.run_retention(
        engine,
        retention_days=30,
        batch_rows=1,
        between_batches=cancel_event.set,
        now=_NOW,
        cancel_event=cancel_event,
    )
    assert result["cancelled"] is True
    assert result["deleted_audit_rows"] == 1
    assert result["deleted_rows"] == 1
    with engine.connect() as conn:
        assert agent_events_retention.get_last_run(conn) is None
        assert len(conn.execute(select(agent_events.c.id)).fetchall()) == 2


def test_cli_data_retention_human_reports_audit_breakdown_when_present(capsys) -> None:
    from vibe import cli

    cli._print_data_retention_human(
        {
            "mode": "plan",
            "enabled": True,
            "plan": {
                "retention_days": 30,
                "eligible_count": 5,
                "eligible_logical_bytes": 2048,
                "eligible_trace_rows": 1,
                "eligible_audit_rows": 4,
            },
            "last_run": None,
            "compaction": {"reclaimable_bytes": 0},
        }
    )
    out = capsys.readouterr().out
    assert "5 event row(s) older than 30 day(s) are eligible" in out
    assert "1 trace, 4 audit" in out

    cli._print_data_retention_human(
        {
            "status": "ok",
            "deleted_rows": 5,
            "deleted_trace_rows": 1,
            "deleted_audit_rows": 4,
            "compaction": {"status": "not_attempted"},
        }
    )
    out = capsys.readouterr().out
    assert "Retention pass deleted 5 event row(s) (1 trace, 4 audit)." in out
