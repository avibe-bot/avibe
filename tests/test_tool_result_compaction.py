"""Exercise the real maintenance writer, not a pre-compacted reader fixture."""
from __future__ import annotations

import hashlib
import json
import sqlite3
import subprocess
import threading
import zlib
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, event, select

from core.controller import Controller
from core.session_turns import SessionTurnManager
from storage import compatibility, maintenance_power, models, tool_result_compaction as compact
from storage.agent_transcript import SQLiteTranscriptStore, _context_entries
from storage.payload_blobs import has_blob_ref, hydrate_tool_result
from tests.test_agent_transcript import COMPACTION
from tests.test_payload_blobs import _sample_tool_result_payload
from tests.test_sqlite_slimming import _insert_session

NOW = datetime(2026, 12, 24, 8, 0, 0, tzinfo=timezone.utc)
STAMP = NOW.isoformat()
COLD = NOW - timedelta(days=8)
RAW = json.dumps(_sample_tool_result_payload(content_text="ツール\n" * 500), indent=2)


@pytest.fixture
def engine(tmp_path, monkeypatch):
    # A real WAL and two independent connections for the read-to-write race.
    db = create_engine(f"sqlite:///{tmp_path / 'idle.sqlite'}")
    with db.begin() as conn:
        assert conn.exec_driver_sql("PRAGMA journal_mode=WAL").scalar() == "wal"
        models.metadata.create_all(conn, tables=[
            models.agent_sessions, models.agent_events, models.payload_blobs, models.state_meta,
            models.session_turns, models.message_deliveries, models.messages,
        ])
        conn.execute(models.state_meta.insert().values(
            key=compatibility.COMPATIBILITY_EPOCH_KEY, value_json="3", updated_at=STAMP,
        ))
        _insert_session(conn, "old", last_active_at=COLD)
    monkeypatch.setattr(compact, "utc_now", lambda: NOW)
    monkeypatch.setattr(compact, "is_on_battery", lambda: False)
    yield db
    db.dispose()


def _event(conn, seq, sid="old", raw=RAW, kind="tool_result", visibility="context"):
    conn.execute(models.agent_events.insert().values(
        id=f"{sid}-{seq}", session_id=sid, context_seq=seq, platform="avibe", event_type=kind,
        visibility=visibility, content_json=raw, metadata_json="{}", created_at=STAMP, updated_at=STAMP,
    ))


def _rows(engine):
    with engine.connect() as conn:
        return dict(conn.exec_driver_sql("SELECT id, content_json FROM agent_events").all())


def _run(engine, active_session_ids=set, **kwargs):
    return compact.run_pass(engine, active_session_ids=active_session_ids, cancel_event=threading.Event(), **kwargs)


def _meta(engine, key):
    with engine.connect() as conn:
        raw = conn.exec_driver_sql("SELECT value_json FROM state_meta WHERE key=?", (key,)).scalar()
        return json.loads(raw) if raw else None


def _turn(conn, state):
    start = {} if state == "waiting" else dict(start_attempt_id="a", dispatch_text="text", dispatch_sha256="hash")
    conn.execute(models.session_turns.insert().values(
        id="turn", session_id="old", initial_delivery_id="delivery", backend="vibey", state=state,
        start_receipt_outcome="accepted" if state == "active" else None, created_at=STAMP, updated_at=STAMP, **start,
    ))


def test_writer_gate_blocks_both_compaction_and_cursor_progress(engine):
    with engine.begin() as conn:
        _event(conn, 1)
        conn.execute(models.state_meta.update().values(value_json="2"))
    assert _run(engine) == compact.DEFER_SECONDS
    assert _rows(engine)["old-1"] == RAW
    with engine.begin() as conn:
        assert not conn.execute(select(models.payload_blobs)).first()
        assert not conn.execute(select(models.state_meta).where(models.state_meta.c.key == compact.CURSOR_KEY)).first()
        conn.execute(models.state_meta.update().values(value_json="3"))
    _run(engine)
    assert has_blob_ref(_rows(engine)["old-1"])


def test_invalid_utf8_text_does_not_strand_later_rows(engine):
    with engine.begin() as conn:
        _event(conn, 1)
        conn.exec_driver_sql("UPDATE agent_events SET content_json=CAST(x'ff' AS TEXT)")
        _event(conn, 2)
    assert _run(engine) == compact.RESCAN_SECONDS
    with engine.connect() as conn:
        rows = conn.exec_driver_sql("SELECT CAST(content_json AS BLOB) FROM agent_events ORDER BY rowid").scalars().all()
        assert rows[0] == b"\xff"
        assert has_blob_ref(rows[1].decode())


def test_latest_clean_checkpoint_and_strict_silence_cutoff(engine):
    with engine.begin() as conn:
        _insert_session(conn, "live", last_active_at=NOW)
        for seq in (1, 2, 3):
            _event(conn, seq, "live")
        _event(conn, 4, "live", json.dumps(COMPACTION), "context_compaction")
        # Neither a later dirty checkpoint nor an empty summary moves the line.
        for seq, change in [(5, {"carry_projection": "stale"}), (6, {"summary": " "})]:
            _event(conn, seq, "live", json.dumps({**COMPACTION, "first_kept_seq": 4, **change}), "context_compaction")
        _event(conn, 7, "live")
        for sid, delta in [("older", -1), ("exact", 0), ("newer", 1)]:
            activity = NOW - timedelta(days=7) + timedelta(microseconds=delta)
            _insert_session(conn, sid, last_active_at=activity)
            _event(conn, 1, sid)
        _event(conn, 1, visibility="trace")
        _event(conn, 2, kind="tool_call")
    before = _rows(engine)
    assert _run(engine) == compact.RESCAN_SECONDS
    after = _rows(engine)
    assert {key for key in before if before[key] != after[key]} == {"live-1", "live-2", "older-1"}
    assert all(has_blob_ref(after[key]) for key in ("live-1", "live-2", "older-1"))
    # Revisit an earlier skip even when no new event has been appended.
    with engine.begin() as conn:
        conn.exec_driver_sql("UPDATE agent_sessions SET last_active_at=? WHERE id='newer'", (COLD.isoformat(),))
    _run(engine)
    assert has_blob_ref(_rows(engine)["newer-1"])


def test_preserve_original_bytes_deduplicate_and_skip_unsuitable_rows(engine):
    # SQLite reads the first occurrence of a duplicate key, Python the last.
    ambiguous = RAW.replace('"tool_call_id":', '"tool_call_id": "earlier", "tool_call_id":')
    unsuitable = ["{", json.dumps(_sample_tool_result_payload(content_text="ok")), "[]", ambiguous,
                  json.dumps({**json.loads(RAW), "content_blob_ref": "bad"})]
    with engine.begin() as conn:
        for seq, raw in enumerate([RAW, RAW, *unsuitable], 1):
            _event(conn, seq, raw=raw)
    _run(engine)
    rows = _rows(engine)
    assert [rows[f"old-{seq}"] for seq in range(3, 3 + len(unsuitable))] == unsuitable
    assert rows["old-1"] == rows["old-2"]
    with engine.connect() as conn:
        blob = conn.execute(select(models.payload_blobs)).one()
        assert blob.sha256 == hashlib.sha256(RAW.encode()).hexdigest()
        assert len(rows["old-1"].encode()) + len(blob.data) < len(RAW.encode())
        assert hydrate_tool_result(conn, rows["old-1"]).encode() == RAW.encode()
    _run(engine)
    assert _rows(engine) == rows
    with engine.connect() as conn:
        assert conn.execute(select(models.payload_blobs)).one() == blob


@pytest.mark.parametrize("damage", ["mismatch", "truncated", "trailing", "oversize"])
def test_corrupt_compression_never_replaces_inline_row(engine, monkeypatch, damage):
    with engine.begin() as conn:
        _event(conn, 1)
    compress = zlib.compress

    def corrupt(data, level):
        if damage == "mismatch":  # A valid, equal-length stream is not enough.
            assert b"call_1" in data
            return compress(data.replace(b"call_1", b"call_2"), level)
        if damage == "oversize":
            return compress(data + b" ", level)
        stream = compress(data, level)
        return stream[:-1] if damage == "truncated" else stream + b"x"

    monkeypatch.setattr(zlib, "compress", corrupt)
    assert compact.prepare_tool_result(RAW) is None
    assert _run(engine) == compact.RESCAN_SECONDS
    assert _rows(engine) == {"old-1": RAW}
    assert _meta(engine, compact.BUDGET_KEY) is None
    with engine.connect() as conn:
        assert not conn.execute(select(models.payload_blobs)).first()


@pytest.mark.parametrize("state", ["starting", "active", "waiting"])
def test_turn_before_begin_protects_only_its_session(engine, state):
    with engine.begin() as conn:
        _insert_session(conn, "other", last_active_at=COLD)
        _event(conn, 1)
        _event(conn, 1, "other")
        _turn(conn, state)
    _run(engine)
    rows = _rows(engine)
    assert rows["old-1"] == RAW
    assert has_blob_ref(rows["other-1"])


@pytest.mark.parametrize("on_battery, sid", [(False, "old"), (True, "unrelated")])
def test_admission_during_prepare_defers_before_promotion(engine, monkeypatch, on_battery, sid):
    with engine.begin() as conn:
        _event(conn, 1)
    live = set()
    prepare = compact.prepare_tool_result

    def admit(raw, **kwargs):
        live.add(sid)
        return prepare(raw, **kwargs)

    monkeypatch.setattr(compact, "is_on_battery", lambda: on_battery)
    monkeypatch.setattr(compact, "prepare_tool_result", admit)
    monkeypatch.setattr(compact, "compact_tool_result", lambda *a, **kw: pytest.fail("promoted stale batch"))
    assert _run(engine, live.copy) == compact.DEFER_SECONDS
    assert live and _meta(engine, compact.CURSOR_KEY) is None
    assert _rows(engine)["old-1"] == RAW


@pytest.mark.parametrize("stop", ["cancel", "admission", "shutdown"])
def test_stop_in_second_transaction_rolls_back_and_resumes(engine, monkeypatch, stop):
    monkeypatch.setattr(compact, "BATCH_ROWS", 1)
    with engine.begin() as conn:
        _event(conn, 1)
        _event(conn, 2, raw=RAW + " ")
    cancel = threading.Event()
    updated = []

    def interrupt(conn, cursor, sql, args, *_):
        if sql.startswith("UPDATE agent_events"):
            updated.append(args[-1])
            if len(updated) == 2 and stop == "cancel":
                cancel.set()

    event.listen(engine, "after_cursor_execute", interrupt)
    assert compact.run_pass(
        engine, active_session_ids=lambda: {"old"} if stop == "admission" and len(updated) == 2 else set(),
        shutdown_requested=lambda: stop == "shutdown" and len(updated) == 2, cancel_event=cancel,
    ) == compact.DEFER_SECONDS
    assert _meta(engine, compact.BUDGET_KEY) == {"day": "2026-12-24", "bytes": len(RAW.encode())}
    assert updated == [1, 2]
    with engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT value_json FROM state_meta WHERE key=?", (compact.CURSOR_KEY,)).scalar() == "1"
        assert conn.exec_driver_sql("SELECT count(*) FROM payload_blobs").scalar() == 1
    assert _rows(engine)["old-2"] == RAW + " "
    assert _run(engine) == compact.RESCAN_SECONDS
    assert updated == [1, 2, 2]
    assert all(has_blob_ref(raw) for raw in _rows(engine).values())


def _race(engine, monkeypatch, write, target=RAW):
    """Commit through another connection after selection, then observe real WAL promotion."""
    prepare = compact.prepare_tool_result
    is_busy = compact._is_sqlite_busy
    conflicts = []

    def compete(raw, **kwargs):
        prepared = prepare(raw, **kwargs)
        if raw == target:
            assert prepared is not None
            write()
        return prepared

    def observe(exc):
        conflicts.append(getattr(exc, "orig", exc))
        return is_busy(exc)

    with monkeypatch.context() as patch:
        patch.setattr(compact, "prepare_tool_result", compete)
        patch.setattr(compact, "_is_sqlite_busy", observe)
        assert _run(engine) == compact.DEFER_SECONDS
    (conflict,) = conflicts
    if hasattr(sqlite3, "SQLITE_BUSY_SNAPSHOT"):
        assert conflict.sqlite_errorcode == sqlite3.SQLITE_BUSY_SNAPSHOT
    else:  # Python 3.10
        assert str(conflict) == "database is locked"
    assert target in _rows(engine).values()
    with engine.connect() as conn:
        assert not conn.execute(select(models.payload_blobs).where(
            models.payload_blobs.c.sha256 == hashlib.sha256(target.encode()).hexdigest()
        )).first()


@pytest.mark.parametrize("state", ["starting", "active"])
def test_turn_starts_during_prepare_keeps_earlier_commit(engine, monkeypatch, state):
    monkeypatch.setattr(compact, "BATCH_ROWS", 1)
    with engine.begin() as conn:
        _insert_session(conn, "first", last_active_at=COLD)
        _event(conn, 1, "first", RAW + " ")
        _event(conn, 1)

    def start():
        with engine.begin() as writer:
            _turn(writer, state)

    _race(engine, monkeypatch, start)
    assert has_blob_ref(_rows(engine)["first-1"])
    assert _meta(engine, compact.CURSOR_KEY) == 1
    assert _meta(engine, compact.BUDGET_KEY)["bytes"] == len(RAW.encode()) + 1
    assert _run(engine) == compact.RESCAN_SECONDS
    assert _rows(engine)["old-1"] == RAW


def test_fork_during_prepare_reads_same_ancestry_after_retry(engine, monkeypatch):
    with engine.begin() as conn:
        _event(conn, 1)

    def fork():
        with engine.begin() as writer:
            _insert_session(writer, "child", metadata={"fork_source_session_id": "old", "fork_source_context_seq": 1})
            _event(writer, None, "child", "{}", "fork_turn", "trace")

    _race(engine, monkeypatch, fork)
    with engine.connect() as conn:
        before = _context_entries(conn, "child")
        assert [row.row_id for row in before] == ["old-1"]
    _run(engine)
    raw = _rows(engine)["old-1"]
    with engine.connect() as conn:
        assert has_blob_ref(raw) and hydrate_tool_result(conn, raw) == RAW
        assert _context_entries(conn, "child") == before


@pytest.fixture
def transcript_engine(tmp_path, sqlite_schema_db_factory, monkeypatch):
    from storage.db import create_sqlite_engine

    db = create_sqlite_engine(sqlite_schema_db_factory(tmp_path / "transcript.sqlite"))
    monkeypatch.setattr(compact, "utc_now", lambda: NOW)
    monkeypatch.setattr(compact, "is_on_battery", lambda: False)
    with db.begin() as conn:
        assert conn.exec_driver_sql("PRAGMA journal_mode").scalar() == "wal"
        _insert_session(conn, "ses_authority", last_active_at=COLD)
    yield db
    db.dispose()


async def test_return_during_prepare_masks_abandoned_results_and_preserves_saved_bytes(transcript_engine, monkeypatch):
    from pathlib import Path

    from core.agent_core.messages import ToolCallBlock, ToolResultMessage, UserMessage, text
    from storage import context_return, messages_service, restore_points
    from storage.read_only_query import run_read_only_query
    from tests.agent_core.fakes import assistant
    from tests.test_restore_points import _save
    from vibe.authorization import instance_owner_context

    db = transcript_engine
    sid = "ses_authority"
    store = SQLiteTranscriptStore(db)

    async def append(label):
        with db.begin() as conn:
            msg = messages_service.append(conn, session_id=sid, scope_id=None, platform="avibe",
                                          author="user", message_type="user", text=label)
        await store.consume_input(sid, msg["id"], UserMessage((text(label),)))
        call = ToolCallBlock(label, "read", {})
        await store.append_response(sid, assistant("", calls=(call,)), final=False)
        result = await store.append_tool_result(sid, ToolResultMessage(label, "read", (text(label * 1000),)), details={})
        await store.append_response(sid, assistant("done"), final=True)
        return result.row_id

    def visible():
        rows = run_read_only_query(
            "SELECT id, content_json FROM tool_results ORDER BY context_seq", page_request=None,
            db_path=Path(db.url.database), user_context=instance_owner_context(),
        ).rows
        return {row["id"]: row["content_json"] for row in rows}

    with db.begin() as conn:
        restore_points.set_enabled(conn, True)
    kept = await append("retained")
    point = _save(db, sid)
    hidden = await append("abandoned")
    with db.begin() as conn:
        conn.exec_driver_sql("UPDATE agent_sessions SET last_active_at=? WHERE id=?", (COLD.isoformat(), sid))
    before = visible()
    assert set(before) == {kept, hidden}
    saved = []

    def switch():
        # Save the present into context_versions and return to the older point in one commit.
        saved.append(context_return.switch(db, sid, point, save_present=True)["saved_point_id"])

    async def restored():
        return {row.row_id: row.message.content[0].text for row in await store.load(sid) if row.kind == "tool_result"}

    _race(db, monkeypatch, switch, target=before[kept])
    # Physical recall exposes only the suffix. The runtime prefix comes
    # from the saved version, not from pre-return physical event bodies.
    assert visible() == {}
    assert await restored() == {kept: "retained" * 1000}
    suffix = await append("new")
    with db.begin() as conn:
        conn.exec_driver_sql("UPDATE agent_sessions SET last_active_at=? WHERE id=?", (COLD.isoformat(), sid))
    expected = {suffix: _rows(db)[suffix]}
    _run(db)
    rows = _rows(db)
    assert all(has_blob_ref(rows[rid]) for rid in (kept, hidden, suffix))
    assert visible() == expected
    assert await restored() == {kept: "retained" * 1000, suffix: "new" * 1000}
    context_return.switch(db, sid, saved[0], save_present=False)
    assert visible() == {}
    assert await restored() == {kept: "retained" * 1000, hidden: "abandoned" * 1000}


def test_carry_during_prepare_preserves_projected_tool_result(transcript_engine, monkeypatch):
    import asyncio

    from core.agent_core.messages import UserMessage, text
    from storage.carry_projection import read_projection
    from tests.test_carry_members import _batch, _fail_turn

    db = transcript_engine
    sid = "ses_authority"
    with db.begin() as conn:
        _event(conn, 1, sid)

    def carry():
        with db.begin() as writer:
            _batch(writer, ["one", "two"], [[], []])
        asyncio.run(SQLiteTranscriptStore(db).consume_input(sid, "left", UserMessage((text("one\n\n---\n\ntwo"),))))
        with db.begin() as writer:
            _fail_turn(writer)

    def projected():
        with db.connect() as conn:
            mask = read_projection(conn, [(sid, None)])
            assert mask.occurrences == {"left": (2, ("left", "right"))}
            return list(mask.apply(_context_entries(conn, sid)))

    _race(db, monkeypatch, carry)
    before = projected()
    assert [row.row_id for row in before] == [f"{sid}-1"]
    with db.begin() as conn:
        conn.exec_driver_sql("UPDATE agent_sessions SET last_active_at=? WHERE id=?", (COLD.isoformat(), sid))
    _run(db)
    raw = _rows(db)[f"{sid}-1"]
    with db.connect() as conn:
        assert has_blob_ref(raw) and hydrate_tool_result(conn, raw) == RAW
    assert projected() == before


def test_interactive_writer_wins_between_selection_and_insert(engine, monkeypatch):
    with engine.begin() as conn:
        _event(conn, 1)
    original = compact.prepare_tool_result

    def race(raw, **kwargs):
        with engine.begin() as writer:
            writer.exec_driver_sql("PRAGMA busy_timeout=0")
            writer.exec_driver_sql("UPDATE agent_sessions SET last_active_at=? WHERE id='old'", (STAMP,))
        return original(raw, **kwargs)

    monkeypatch.setattr(compact, "prepare_tool_result", race)
    assert _run(engine) == compact.DEFER_SECONDS
    assert _run(engine) == compact.RESCAN_SECONDS
    assert _rows(engine)["old-1"] == RAW
    with engine.connect() as conn:
        assert not conn.execute(select(models.payload_blobs)).first()


@pytest.mark.parametrize("source", ["local", "durable"])
def test_busy_pacing_stops_after_eight_batches_of_eight(engine, monkeypatch, source):
    # Remove timing variance without disabling either row limit.
    monkeypatch.setattr(compact, "time", SimpleNamespace(monotonic=lambda: 1.0))
    with engine.begin() as conn:
        _insert_session(conn, "other", last_active_at=COLD)
        for seq in range(1, 66):
            _event(conn, seq, "other")
        if source == "durable":
            _turn(conn, "active")
    batches = []

    @event.listens_for(engine, "before_cursor_execute")
    def record(conn, cursor, sql, *_):
        if sql == "BEGIN":
            batches.append(0)
        if sql.startswith("UPDATE agent_events"):
            batches[-1] += 1

    assert _run(engine, lambda: {"old"} if source == "local" else set()) == 15
    assert batches == [8] * 8
    assert _rows(engine)["other-65"] == RAW
    assert _meta(engine, compact.BUDGET_KEY)["bytes"] == 64 * len(RAW.encode())


def test_busy_bytes_strict_cap_retries_boundary_and_leaves_oversize_for_idle(engine, monkeypatch):
    monkeypatch.setattr(compact, "BUSY_PASS_BATCHES", 1)
    monkeypatch.setattr(compact, "time", SimpleNamespace(monotonic=lambda: 1.0))
    with engine.begin() as conn:
        for seq, size in enumerate([131073, 65000, 66072, 66000, 66000], 1):
            _event(conn, seq, raw=RAW.ljust(size))  # RAW is ASCII (JSON escapes).
    assert _run(engine, lambda: {"other"}) == 15
    assert _meta(engine, compact.BUDGET_KEY)["bytes"] == 128 * 1024
    assert _meta(engine, compact.CURSOR_KEY) == 3
    assert _run(engine, lambda: {"other"}) == 15
    assert _meta(engine, compact.CURSOR_KEY) == 4  # 2 x 66000 would overshoot.
    assert _meta(engine, compact.BUDGET_KEY)["bytes"] == 128 * 1024 + 66000
    assert not has_blob_ref(_rows(engine)["old-1"])
    assert _run(engine) == compact.RESCAN_SECONDS
    _run(engine)
    assert all(has_blob_ref(raw) for raw in _rows(engine).values())


def test_writer_lock_in_second_busy_batch_stops_pass_without_losing_first(engine, monkeypatch):
    monkeypatch.setattr(compact, "BUSY_BATCH_ROWS", 1)
    with engine.begin() as conn:
        _event(conn, 1)
        _event(conn, 2, raw=RAW + " ")
        _event(conn, 3)
    prepare = compact.prepare_tool_result
    with engine.connect() as writer, monkeypatch.context() as patch:
        def block_second(raw, **kwargs):
            if raw == RAW + " ":
                writer.exec_driver_sql("BEGIN IMMEDIATE")
            return prepare(raw, **kwargs)

        patch.setattr(compact, "prepare_tool_result", block_second)
        assert _run(engine, lambda: {"other"}) == compact.DEFER_SECONDS
    assert _meta(engine, compact.CURSOR_KEY) == 1
    assert _meta(engine, compact.BUDGET_KEY)["bytes"] == len(RAW.encode())
    rows = _rows(engine)
    assert has_blob_ref(rows["old-1"]) and rows["old-2"] == RAW + " " and rows["old-3"] == RAW
    assert _run(engine) == compact.RESCAN_SECONDS
    assert all(has_blob_ref(raw) for raw in _rows(engine).values())


def test_daily_budget_stops_before_scan_and_resumes_next_utc_day(engine, monkeypatch):
    raw = json.dumps(_sample_tool_result_payload(content_text="工具" * 3000), ensure_ascii=False)
    size = len(raw.encode())
    cap = 1 << 30
    with engine.begin() as conn:
        _event(conn, 1, raw=raw)
        _event(conn, 2, raw=raw)
        conn.execute(models.state_meta.insert().values(
            key=compact.BUDGET_KEY, value_json=json.dumps({"day": "2026-12-24", "bytes": cap - size}), updated_at=STAMP,
        ))
    assert _run(engine) == 3600
    assert _meta(engine, compact.BUDGET_KEY) == {"day": "2026-12-24", "bytes": cap}
    assert _meta(engine, compact.CURSOR_KEY) == 1
    assert has_blob_ref(_rows(engine)["old-1"]) and _rows(engine)["old-2"] == raw
    scans = []

    @event.listens_for(engine, "before_cursor_execute")
    def record(conn, cursor, sql, *_):
        if "FROM agent_events" in sql:
            scans.append(sql)

    assert _run(engine) == 3600
    assert not scans
    monkeypatch.setattr(compact, "utc_now", lambda: NOW.replace(day=25, hour=0))
    assert _run(engine, daily_limit=size) == 3600
    assert scans and has_blob_ref(_rows(engine)["old-2"])
    assert _meta(engine, compact.BUDGET_KEY) == {"day": "2026-12-25", "bytes": size}


def test_daily_budget_never_partially_charges_or_skips_a_result(engine):
    with engine.begin() as conn:
        _event(conn, 1)
        _event(conn, 2, raw=RAW + " ")
    size = len(RAW.encode())
    assert _run(engine, daily_limit=2 * size) == 3600
    assert _meta(engine, compact.CURSOR_KEY) == 1
    assert _meta(engine, compact.BUDGET_KEY)["bytes"] == size
    assert _rows(engine)["old-2"] == RAW + " "


def test_battery_requires_idle_in_memory_and_on_disk(engine, monkeypatch):
    monkeypatch.setattr(compact, "is_on_battery", lambda: True)
    with engine.begin() as conn:
        _insert_session(conn, "other", last_active_at=COLD)
        _event(conn, 1, "other")
    assert _run(engine, lambda: {"old"}) == compact.DEFER_SECONDS
    with engine.begin() as conn:
        _turn(conn, "starting")
    assert _run(engine) == compact.DEFER_SECONDS
    assert _meta(engine, compact.CURSOR_KEY) is None and _rows(engine)["other-1"] == RAW
    with engine.begin() as conn:
        conn.execute(models.session_turns.delete())
    assert _run(engine) == compact.RESCAN_SECONDS
    assert has_blob_ref(_rows(engine)["other-1"])


def test_pmset_is_cached_and_timeout_defaults_to_ac(monkeypatch):
    probes = []
    clock = [100]

    def probe(command, *, timeout, stderr):
        assert command == ["/usr/bin/pmset", "-g", "batt"] and timeout == 0.5
        probes.append(clock[0])
        if len(probes) > 1:
            raise subprocess.TimeoutExpired(command, timeout)
        return b"Now drawing from 'Battery Power'\n"

    monkeypatch.setattr(maintenance_power, "_cached", (0, False))
    monkeypatch.setattr(maintenance_power, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(maintenance_power, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(maintenance_power.subprocess, "check_output", probe)
    assert maintenance_power.is_on_battery()
    clock[0] += 59
    assert maintenance_power.is_on_battery()
    clock[0] += 1
    assert not maintenance_power.is_on_battery()
    assert not maintenance_power.is_on_battery()
    assert probes == [100, 160]


def test_busy_writer_does_not_wait_or_leak_timeout(engine):
    with engine.begin() as conn:
        _event(conn, 1)
    with engine.connect() as writer:
        writer.exec_driver_sql("BEGIN IMMEDIATE")
        with engine.connect() as worker:
            worker.exec_driver_sql("PRAGMA busy_timeout=1234")
        observed = []

        @event.listens_for(engine, "before_cursor_execute")
        def record(conn, cursor, sql, *_):
            if sql == "BEGIN":
                observed.append(conn.exec_driver_sql("PRAGMA busy_timeout").scalar())

        assert _run(engine) == compact.DEFER_SECONDS
        assert observed == [0]
        with engine.connect() as worker:
            assert worker.exec_driver_sql("PRAGMA busy_timeout").scalar() == 1234
            assert not worker.execute(select(models.state_meta).where(models.state_meta.c.key == compact.CURSOR_KEY)).first()
    assert _rows(engine)["old-1"] == RAW
    _run(engine)
    assert has_blob_ref(_rows(engine)["old-1"])


def test_damaged_existing_digest_does_not_replace_only_intact_copy_or_block_next_row(engine):
    large = json.dumps(_sample_tool_result_payload(content_text="large" * 30_000))
    with engine.begin() as conn:
        _event(conn, 1)
        _event(conn, 2, raw=large)
        conn.execute(models.payload_blobs.insert().values(
            sha256=hashlib.sha256(RAW.encode()).hexdigest(), raw_bytes=len(RAW.encode()),
            codec="zlib", data=b"damaged", created_at=STAMP,
        ))
    _run(engine)
    rows = _rows(engine)
    assert rows["old-1"] == RAW
    assert has_blob_ref(rows["old-2"])
    with engine.connect() as conn:
        assert hydrate_tool_result(conn, rows["old-2"]) == large


def test_bounded_page_crosses_non_candidates_and_uses_indexes(engine, monkeypatch):
    monkeypatch.setattr(compact, "SCAN_ROWS", 2)
    monkeypatch.setattr(compact, "PASS_BATCHES", 1)
    with engine.begin() as conn:
        for seq in (1, 2):
            _event(conn, seq, kind="tool_call")
        _event(conn, 3)
        for sql, params, expected in [
            (compact._PAGE, (compact.MAX_DECOMPRESSED_BYTES, 0, 2), "SEARCH agent_events USING INTEGER PRIMARY KEY"),
            (compact._BUSY, (), "uq_session_turns_live_session"),
            (compact._SESSION, ("old",), "uq_session_turns_live_session (session_id=?)"),
            (compact._SESSION, ("old",), "uq_session_turns_waiting_successor (session_id=?)"),
        ]:
            plan = " ".join(row[3] for row in conn.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, params))
            assert expected in plan and "TEMP B-TREE" not in plan, plan
    assert _run(engine) == compact.BACKLOG_SECONDS
    assert _rows(engine)["old-3"] == RAW
    _run(engine)
    assert has_blob_ref(_rows(engine)["old-3"])


@pytest.fixture
def controller(engine, monkeypatch):
    controller = Controller.__new__(Controller)
    controller._shutdown_requested = False
    controller.session_turns = SessionTurnManager(controller)
    controller._avault_orphans_reaped = True
    controller._next_credential_check = controller._next_sqlite_backup_check = float("inf")
    monkeypatch.setattr("storage.db.get_cached_sqlite_engine", lambda: engine)
    monkeypatch.setattr("storage.message_search_index.run_pass", lambda *a, **kw: "idle")
    monkeypatch.setattr(controller, "_run_agent_events_retention_pass", lambda _: {"status": "disabled"})
    return controller


def test_controller_unexpected_error_backs_off_without_payload_in_log(controller, monkeypatch, caplog):
    def fail(*args, **kwargs):
        error = sqlite3.DatabaseError("sensitive raw content")
        error.sqlite_errorcode = 11
        raise error

    monkeypatch.setattr(compact, "run_pass", fail)
    controller._next_tool_result_check = 0
    controller._run_background_storage_pass(threading.Event())
    assert controller._tool_result_retry_delay == compact.RESCAN_SECONDS
    assert "sqlite_code=11" in caplog.text and "sensitive raw content" not in caplog.text


def test_controller_skips_startup_then_protects_all_local_turn_owners(engine, controller):
    manager = controller.session_turns
    manager.in_flight["live"] = object()
    manager._inflight_admissions["admitting"] = object()
    manager._dispatching_starts["attempt1"] = "starting"
    manager._dispatching_steers["attempt2"] = "steering"
    manager._pending_native_starts["turn1"] = SimpleNamespace(session_id="native")
    manager._pending_terminals["turn2"] = SimpleNamespace(session_id="pending")
    manager._inflight_terminals["turn3"] = SimpleNamespace(session_id="ending")
    controller.agent_service = SimpleNamespace(agents={"vibey": SimpleNamespace(_runtimes={"runtime": object()})})
    owners = ("live", "admitting", "starting", "steering", "native", "pending", "ending", "runtime")
    with engine.begin() as conn:
        _event(conn, 1)
        for sid in owners:
            _insert_session(conn, sid, last_active_at=COLD)
            _event(conn, 1, sid)
    stop = threading.Event()
    assert controller._run_background_storage_pass(stop) == {"status": "disabled"}
    assert _rows(engine)["old-1"] == RAW
    controller._next_tool_result_check = 0
    assert controller._run_background_storage_pass(stop) == {"status": "not_due"}
    rows = _rows(engine)
    assert has_blob_ref(rows["old-1"])
    assert all(rows[f"{sid}-1"] == RAW for sid in owners)
