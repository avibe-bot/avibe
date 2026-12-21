"""Dispatch-time timing information, separate from the optional Now header."""
import asyncio
from datetime import datetime, timezone
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy import event

from core.handlers.message_handler import MessageHandler
from core.session_turns import _segment_dispatch_text
from storage import harness_delivery, quota_continuations as quota
from storage.models import agent_runs, state_meta
from tests.test_quota_continuation import SID, _claim, _cut, _observe
from tests.test_quota_waits import _enable
from tests.test_session_delivery_fsm import (  # noqa: F401
    _activate, _context, _fsm_schema_template, _insert_queued_delivery_with_run, _row, managers,
)
from tests.test_turn_input_handoff import _end, _run, _run_delivery, _start_next
from tests.test_sqlite_admission_reads import _fire, _reads, store  # noqa: F401


@pytest.fixture
def clock(monkeypatch):
    clock = Mock(wraps=datetime)
    clock.now.return_value = datetime(2026, 11, 29, 12, 10, 15, tzinfo=timezone.utc)
    monkeypatch.setattr(harness_delivery, "datetime", clock)
    return clock


def _input(engine, key, trigger, source, at, facts=None):
    if trigger == "watch" and facts is None:
        facts = {"watch_hook_outcome": "event"}
    _insert_queued_delivery_with_run(engine, delivery_id=key, text="same event", now="2026-11-29T12:10:14Z",
                                     run_id=key, run_status="running", trigger=trigger)
    with engine.begin() as conn:
        conn.execute(agent_runs.update().where(agent_runs.c.id == key).values(
            run_type=trigger, source_kind=source, created_at=at, metadata_json=json.dumps(facts or {})))
    return _row(engine, key)


def _render(manager, rows, *, steer=False):
    text = _segment_dispatch_text(rows)
    if steer:
        manager.controller.message_handler = object.__new__(MessageHandler)
        meta = asyncio.run(manager._steer_input_metadata(rows))
    else:
        context = _context()
        manager._prepare_turn_dispatch(context, dict(id="turn", start_attempt_id="try", dispatch_text=text), rows)
        meta = asyncio.run(MessageHandler.prepare_input_metadata(None, context, human=False))
    return meta.render(text, SimpleNamespace(include_time_info=False))


@pytest.mark.parametrize("trigger,source", [("watch", "watch"), ("agent_run", "agent"), ("agent_run", "cli")])
def test_dispatch_timing_follows_each_body_not_run_sort_order_or_attempt_time(managers, clock, trigger, source):
    first, restarted, engine, other, _ = managers
    rows = [_input(engine, key, trigger, source, at) for key, at in (
        ("z", "2026-11-29T12:05:15Z"), ("b", "2026-11-29T12:05:14Z"),
        ("a", "2026-11-29T20:00:10+08:00"), ("c", "2026-11-29T20:00:10+08:00"),
    )]
    with _reads(engine) as off:
        original = _render(first, rows)
    assert "[Written " not in original
    assert not any("agent_runs.created_at" in sql.partition("FROM")[0] for sql, _ in off)
    with engine.begin() as conn:
        _enable(conn)
    with _reads(other) as reads:
        rendered = _render(restarted, rows)
    assert "[Now:" not in rendered and rendered.count("same event") == 4
    assert "delivered=" not in rendered and "input=" not in rendered
    lines = [line for line in rendered.splitlines() if line.startswith("[Written ")]
    assert lines == [
        "[Written 2026-11-29T12:05:14+00:00; delivered 5 minutes late: check that it still applies before acting.]",
        "[Written 2026-11-29T20:00:10+08:00; delivered 10 minutes late: check that it still applies before acting.]",
        "[Written 2026-11-29T20:00:10+08:00; delivered 10 minutes late: check that it still applies before acting.]",
    ]
    assert _render(first, rows, steer=True) == rendered
    (sql, args), = [q for q in reads if "agent_runs.created_at" in q[0].partition("FROM")[0]]
    with engine.connect() as conn:
        plan = "\n".join(r[3] for r in conn.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, args))
        assert "SEARCH agent_runs" in plan and "(id=?)" in plan, plan
    with engine.begin() as conn:
        conn.execute(state_meta.delete().where(state_meta.c.key == "experimental.quota_auto_continue"))
    assert _render(first, rows) == original


def test_quota_trial_does_not_relabel_transferred_work_as_a_late_input(managers, clock):
    manager, restarted, engine, other, _ = managers
    with engine.begin() as conn:
        _enable(conn)
    turn, _ = asyncio.run(_activate(manager))
    _cut(manager, turn)
    assert _claim(restarted, _observe(restarted))
    with engine.connect() as conn:
        row = quota.pending(conn, SID)
    _run(engine, "transfer", row["id"], source_kind="agent", created_at="2026-11-29T11:00:00Z")
    with _reads(other) as reads:
        trial = _render(restarted, [row])
    assert trial.startswith("[Harness: continuation after a quota stop]")
    assert "[Written " not in trial and "[Scheduled for " not in trial
    assert not any("agent_runs.created_at" in sql.partition("FROM")[0] for sql, _ in reads)


def test_late_watch_event_is_not_a_retry_or_failure_notice(managers, clock):
    manager, _, engine, _, _ = managers
    rows = [_input(engine, kind, "watch", "watch", "2026-11-29T11:45:15Z", {"watch_hook_outcome": kind})
            for kind in ("waiter_failure", "failure_retry", "event", "circuit_repair", "retrying")]
    with engine.begin() as conn:
        _enable(conn)
    assert _render(manager, rows).count("[Written ") == 1
    with engine.connect() as conn:
        assert len(harness_delivery.late_task_hints(conn, ["event", "event"], trigger="watch")) == 1


def test_optional_time_lookup_failure_does_not_drop_the_dispatch(managers, caplog):
    manager, _, engine, _, _ = managers
    row = _input(engine, "event", "watch", "watch", "2026-11-29T11:50:12Z")
    original = _render(manager, [row])
    with engine.begin() as conn:
        _enable(conn)

    def fail(conn, cursor, statement, *args):
        if "agent_runs.created_at" in statement.partition("FROM")[0]:
            raise RuntimeError("private content")

    event.listen(engine, "before_cursor_execute", fail)
    try:
        assert _render(manager, [row]) == original
    finally:
        event.remove(engine, "before_cursor_execute", fail)
    assert caplog.text.count("Late timing lookup failed for Run=event") == 1
    assert "private content" not in caplog.text


def test_rebound_watch_after_failure_uses_original_run_time_once(managers, clock):
    _, restarted, engine, _, _ = managers
    _input(engine, "event", "watch", "watch", "2026-11-29T11:50:12Z")
    with engine.begin() as conn:
        _enable(conn)
        first = _start_next(conn)
        _end(conn, first, kind="server")
        owner = _run_delivery(conn, "event")
    assert owner == "event~carry"
    rendered = _render(restarted, [_row(engine, owner)])
    assert rendered.count("same event") == rendered.count("[Written 2026-11-29T11:50:12+00:00;") == 1
    assert "delivered 20 minutes late:" in rendered


def test_one_shot_uses_due_time_and_does_not_lose_short_restart_warning(managers, clock):
    manager, _, engine, _, _ = managers
    generation = dict(run_at="2026-11-29T20:00:00", timezone="Asia/Shanghai", job_id="job", updated_at="x", retired_at="y")
    scheduled = _input(engine, "at", "scheduled", "scheduler", "2026-11-29T12:10:14Z",
                       {"task_schedule_consumed": generation})
    held = _input(engine, "held", "scheduled", "scheduler", "2026-11-29T12:10:01Z", {"held_for_restart": True})
    old = _render(manager, [scheduled])
    assert "[Scheduled for 2026-11-29T20:00:00+08:00; delivered 10 minutes late: check that it still applies before acting.]" in old
    warning = _render(manager, [held])
    assert "check that it still applies before acting" in warning
    with engine.begin() as conn:
        _enable(conn)
    assert _render(manager, [scheduled]) == old
    assert _render(manager, [held]) == warning


def test_cron_keeps_the_existing_enqueue_minute_with_either_switch_setting(store, clock):
    with store.engine.begin() as conn:
        _enable(conn)
    store.upsert_scheduled_task(dict(id="digest", schedule_type="cron", cron="* * * * *", created_at="2026-11-29T10:00:00Z"))
    assert _fire(store, "digest", "first", cron_due_at="2026-11-29T19:52:00+08:00")
    with store.engine.connect() as conn:
        hint, = harness_delivery.late_task_hints(conn, ["first"])
    assert hint == "Scheduled for 2026-11-29T11:55:00+00:00; delivered 15 minutes late: check that it still applies before acting."
    with store.engine.begin() as conn:
        conn.execute(state_meta.delete().where(state_meta.c.key == "experimental.quota_auto_continue"))
        assert harness_delivery.late_task_hints(conn, ["first"]) == [hint]


@pytest.mark.parametrize("trigger,source,at", [
    ("agent_run", "callback", "2026-11-29T11:00:00Z"), ("scheduled", "cli", "2026-11-29T11:00:00Z"),
    ("watch", "watch", "broken"), ("agent_run", "agent", "2026-11-29T12:30:16Z"),
])
def test_no_invented_lateness(managers, clock, trigger, source, at):
    manager, _, engine, _, _ = managers
    row = _input(engine, "run", trigger, source, at)
    with engine.begin() as conn:
        _enable(conn)
    assert "delivered" not in _render(manager, [row])
