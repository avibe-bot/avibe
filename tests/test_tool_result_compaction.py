"""Exercise the real idle writer, not a pre-compacted reader fixture."""
from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, event, select

from core.controller import Controller
from storage import compatibility, models, tool_result_compaction as compact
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


def _run(engine):
    return compact.run_pass(engine, idle=lambda: True, cancel_event=threading.Event())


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


@pytest.mark.parametrize("state", ["starting", "active", "waiting"])
def test_open_turn_fence_and_global_idle(engine, state):
    with engine.begin() as conn:
        _insert_session(conn, "other", last_active_at=COLD)
        _event(conn, 1)
        _event(conn, 1, "other")
        start = {} if state == "waiting" else dict(start_attempt_id="a", dispatch_text="text", dispatch_sha256="hash")
        conn.execute(models.session_turns.insert().values(
            id="turn", session_id="old", initial_delivery_id="delivery", backend="vibey", state=state,
            start_receipt_outcome="accepted" if state == "active" else None, created_at=STAMP, updated_at=STAMP, **start,
        ))
    _run(engine)
    rows = _rows(engine)
    assert rows["old-1"] == RAW
    assert has_blob_ref(rows["other-1"]) == (state == "waiting")


@pytest.mark.parametrize("stop", ["cancel", "busy"])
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
    assert compact.run_pass(engine, idle=lambda: stop != "busy" or len(updated) < 2,
                            cancel_event=cancel) == compact.DEFER_SECONDS
    assert updated == [1, 2]
    with engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT value_json FROM state_meta WHERE key=?", (compact.CURSOR_KEY,)).scalar() == "1"
        assert conn.exec_driver_sql("SELECT count(*) FROM payload_blobs").scalar() == 1
    assert _rows(engine)["old-2"] == RAW + " "
    assert _run(engine) == compact.RESCAN_SECONDS
    assert updated == [1, 2, 2]
    assert all(has_blob_ref(raw) for raw in _rows(engine).values())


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
            (compact._LIVE, (), "uq_session_turns_live_session"),
            (compact._SESSION, ("old",), "uq_session_turns_waiting_successor"),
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
    controller.session_turns = SimpleNamespace(in_flight={})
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


def test_controller_skips_startup_and_busy_then_runs_independent_of_retention(engine, controller):
    with engine.begin() as conn:
        _event(conn, 1)
    stop = threading.Event()
    assert controller._run_background_storage_pass(stop) == {"status": "disabled"}
    assert _rows(engine)["old-1"] == RAW
    controller.session_turns.in_flight["another"] = object()
    controller._next_tool_result_check = 0
    controller._run_background_storage_pass(stop)
    assert _rows(engine)["old-1"] == RAW
    controller.session_turns.in_flight.clear()
    controller._next_tool_result_check = 0
    assert controller._run_background_storage_pass(stop) == {"status": "not_due"}
    assert has_blob_ref(_rows(engine)["old-1"])
