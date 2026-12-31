"""Dispatch-time timing information, separate from the optional Now header."""
import asyncio
from datetime import datetime, timezone
import json
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy import event

from core.agent_input import LATE_HOW
from core.handlers.message_handler import MessageHandler
from core.session_turns import _segment_dispatch_text
from storage import harness_delivery, message_deliveries as delivery, quota_continuations as quota
from storage.models import agent_events, agent_runs, agent_sessions, messages
from tests.test_quota_continuation import SID, _claim, _cut, _observe
from tests.test_session_delivery_fsm import (  # noqa: F401
    _activate, _context, _fsm_schema_template, _insert_queued_delivery_with_run, _row, managers,
)
from tests.test_turn_input_handoff import _complete, _end, _run, _run_delivery, _start_next
from tests.test_sqlite_admission_reads import _fire, _reads, store  # noqa: F401


@pytest.fixture
def clock(monkeypatch):
    clock = Mock(wraps=datetime)
    clock.now.return_value = datetime(2026, 11, 29, 12, 10, 15, tzinfo=timezone.utc)
    monkeypatch.setattr(harness_delivery, "datetime", clock)
    return clock


@pytest.fixture(autouse=True)
def local_time(monkeypatch):
    with monkeypatch.context() as local:
        local.setenv("TZ", "Asia/Kathmandu")
        time.tzset()
        yield
    time.tzset()


def _input(engine, key, trigger, source, at, facts=None):
    if trigger == "watch" and facts is None:
        facts = {"watch_hook_outcome": "event"}
    _insert_queued_delivery_with_run(engine, delivery_id=key, text="same event", now="2026-11-29T12:10:14Z",
                                     run_id=key, run_status="running", trigger=trigger)
    with engine.begin() as conn:
        conn.execute(agent_runs.update().where(agent_runs.c.id == key).values(
            run_type=trigger, source_kind=source, created_at=at, metadata_json=json.dumps(facts or {})))
    return _row(engine, key)


def _render(manager, rows, *, steer=False, with_time=False):
    text = _segment_dispatch_text(rows)
    if steer:
        manager.controller.message_handler = object.__new__(MessageHandler)
        meta = asyncio.run(manager._steer_input_metadata(rows))
    else:
        context = _context()
        manager._prepare_turn_dispatch(context, dict(id="turn", start_attempt_id="try", dispatch_text=text), rows)
        meta = asyncio.run(MessageHandler.prepare_input_metadata(None, context, human=False))
    return meta.render(text, SimpleNamespace(include_time_info=with_time))


@pytest.mark.parametrize("trigger,source", [("watch", "watch"), ("agent_run", "agent"), ("agent_run", "cli")])
def test_dispatch_timing_follows_each_body_not_run_sort_order_or_attempt_time(managers, clock, trigger, source):
    first, restarted, engine, other, _ = managers
    rows = [_input(engine, key, trigger, source, at) for key, at in (
        ("z", "2026-11-29T12:05:15Z"), ("b", "2026-11-29T12:05:14Z"),
        ("a", "2026-11-29T20:00:10+08:00"), ("c", "2026-11-29T20:00:10+08:00"),
    )]
    with _reads(other) as reads:
        rendered = _render(restarted, rows)
    assert "[Now:" not in rendered and rendered.count("same event") == 4
    assert "delivered=" not in rendered and "input=" not in rendered
    # Each stands with its own letter: the first of the four is not late.
    assert [piece.partition(", written ")[2].partition(" late")[0] for piece in rendered.splitlines()[0].split("; ")] == [
        "", "17:50, 5 minutes", "17:45, 10 minutes", "17:45, 10 minutes"]
    assert rendered.count(LATE_HOW) == 1
    assert _render(first, rows, steer=True) == rendered
    (sql, args), = [q for q in reads if "agent_runs.created_at" in q[0].partition("FROM")[0]]
    with engine.connect() as conn:
        plan = "\n".join(r[3] for r in conn.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, args))
        assert "SEARCH agent_runs" in plan and "(id=?)" in plan, plan


def _agent(engine, key, actor="sender", at="2026-11-29T12:10:00Z"):
    spec = dict(task_trigger_kind="agent_run", task_execution_id=key, source_kind="agent", source_actor=actor)
    with engine.begin() as conn:
        snapshot = delivery.message_snapshot(scope_id=None, session_id=SID, platform="avibe", author="harness",
            source="harness", message_type="harness", text=f"body {key}",
            metadata={"scheduled_provenance": {"platform_specific": spec}})
        delivery.insert_delivery(conn, delivery_id=key, session_id=SID, priority="p3", state="queued",
                                 snapshot=snapshot, dispatch_text=f"body {key}")
    _run(engine, key, key, source_kind="agent", source_actor=actor, created_at=at)
    return _row(engine, key)


def _accept(engine, rows):
    with engine.begin() as conn:
        turn = delivery.new_turn_id()
        delivery.claim_start_batch(conn, turn_id=turn, session_id=SID, backend="codex", deliveries=rows,
                                   dispatch_text=_segment_dispatch_text(rows))
        _complete(conn, turn)


ONE = "written 17:55, before 1 newer message from this sender that you already have"


@pytest.mark.parametrize("count", [1, 5])
def test_accepted_overtakes_win_even_when_clock_steps_back(managers, clock, count):
    manager, _, engine, _, _ = managers
    _accept(engine, [_agent(engine, "prior", at="2026-11-29T12:10:14Z")])
    first = _agent(engine, "A")
    newer = [_agent(engine, f"B{i}", at="2026-11-29T12:09:59Z") for i in range(count)]
    assert ", written " not in _render(manager, [first])  # still queued
    assert ", written " not in _render(manager, [first, *newer])
    _accept(engine, [*newer, _agent(engine, "other", "another"), _agent(engine, "canceled"), _agent(engine, "stopping")])
    with engine.begin() as conn:
        conn.execute(agent_runs.update().where(agent_runs.c.id == "canceled").values(status="canceled"))
        conn.execute(agent_runs.update().where(agent_runs.c.id == "stopping").values(cancel_requested=1))
    if count == 5:
        clock.now.return_value = datetime(2026, 11, 29, 13, 11, tzinfo=timezone.utc)
    with _reads(engine) as reads:
        rendered = _render(manager, [first])
    expected = ONE if count == 1 else (
        "written 17:55, before 5 newer messages from this sender that you already have"
    )
    assert rendered.splitlines()[0].endswith(f", {expected}, write back when done]") and LATE_HOW not in rendered
    assert _render(manager, [first], steer=True) == rendered
    with engine.connect() as conn:
        plan = "\n".join(r[3] for sql, args in reads if "ix_agent_runs_source_session" in sql or "context_compaction" in sql
                         for r in conn.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, args))
    assert "ix_agent_runs_source_session (source_kind=? AND session_id=? AND source_actor=? AND rowid>?)" in plan, plan
    for alias in ("d", "m", "t", "s"):
        assert any(f"SEARCH {alias} USING" in line and "(id=?)" in line for line in plan.splitlines()), plan
    assert plan.count("ix_agent_events_session_type_context_seq") == 2 and "TEMP B-TREE" not in plan, plan


def test_reset_not_ordinary_compaction_fences_prior_acceptance(managers, clock):
    manager, _, engine, _, _ = managers
    a = _agent(engine, "A")
    _accept(engine, [_agent(engine, "B")])
    with engine.begin() as conn:
        conn.execute(messages.update().where(messages.c.id == "B").values(context_seq=1))
    for seq, summary in [(2, "kept"), (3, ""), (4, "later")]:
        with engine.begin() as conn:
            conn.execute(agent_events.insert().values(id=f"cut{seq}", session_id=SID, platform="avibe",
                event_type="context_compaction", visibility="context", context_seq=seq, metadata_json="{}",
                content_json=json.dumps(dict(mode="dropped", first_kept_seq=seq, summary=summary)),
                created_at=a["submitted_at"], updated_at=a["submitted_at"]))
        assert (ONE in _render(manager, [a])) == (seq == 2)


def test_same_turn_replay_and_senderless_runs_have_no_overtakes(managers, clock):
    manager, _, engine, _, _ = managers
    a = _agent(engine, "A")
    cli = _input(engine, "cli", "agent_run", "cli", "2026-11-29T12:10:00Z")
    _accept(engine, [a, _agent(engine, "B")])
    assert ", written " not in _render(manager, [cli])
    with engine.connect() as conn:
        assert not harness_delivery.late_facts(conn, ["A", "B"], trigger="agent_run")


def test_steer_excludes_its_target_turn_but_counts_an_earlier_turn(managers, clock):
    manager, _, engine, _, _ = managers
    a = _agent(engine, "A")
    _accept(engine, [_agent(engine, "B")])
    c = _agent(engine, "C")
    with engine.begin() as conn:
        delivery.claim_start_batch(conn, turn_id="active", session_id=SID, backend="codex", deliveries=[c],
                                   dispatch_text=c["dispatch_text"])
        turn = delivery.get_turn(conn, "active")
        delivery.bind_native_start(conn, "active", expected_version=turn["version"], runtime_key="r",
                                   runtime_turn_id="r", native_turn_id="r")
        delivery.materialize_start_acceptance(conn, turn_id="active", evidence={})
        steer = delivery.open_steer_attempt(conn, a["id"], expected_version=a["version"], turn_id="active",
                                            attempt_id="try", expected_native_turn_id="r")
    assert ONE in _render(manager, [steer], steer=True)


@pytest.mark.parametrize("cut", ["switch", "return"])
def test_another_backend_or_discarded_context_is_not_evidence(managers, clock, cut):
    manager, _, engine, _, _ = managers
    a = _agent(engine, "A")
    _accept(engine, [_agent(engine, "B")])
    assert ONE in _render(manager, [a])
    with engine.begin() as conn:
        if cut == "switch":
            conn.execute(agent_sessions.update().where(agent_sessions.c.id == SID).values(agent_backend="claude"))
        else:
            conn.execute(messages.update().where(messages.c.id == "B").values(context_seq=1))
            conn.execute(agent_events.insert().values(id="return", session_id=SID, platform="avibe",
                event_type="context_return", visibility="context", context_seq=2, metadata_json="{}",
                content_json=json.dumps(dict(version=1, version_id="saved")),
                created_at=a["submitted_at"], updated_at=a["submitted_at"]))
    assert ", written " not in _render(manager, [a])
    if cut == "return":
        _accept(engine, [_agent(engine, "C")])
        with engine.begin() as conn:
            conn.execute(messages.update().where(messages.c.id == "C").values(context_seq=3))
        assert ONE in _render(manager, [a])


def test_merged_hints_use_the_header_addresses_only_for_different_senders(managers, clock):
    manager, _, engine, _, _ = managers
    a = _agent(engine, "A", "sesabc1234567")
    c = _agent(engine, "C", "ses_news")
    a2 = _agent(engine, "A2", "sesabc1234567")
    _accept(engine, [_agent(engine, "B", "sesabc1234567"), _agent(engine, "D", "ses_news")])
    rendered = _render(manager, [a, c], steer=True)
    assert rendered.splitlines()[0] == (
        f"[Harness: agent run A from #<sesabc1234567>, {ONE.replace('this sender', '#<sesabc1234567>')}, write back when done; "
        f"agent run C from @<bot:news>, {ONE.replace('this sender', '@<bot:news>')}, write back when done]")
    assert _render(manager, [a, a2]).count(ONE) == 2


def test_merged_overtakes_keep_the_sender_address_recorded_at_admission(managers, clock):
    _, _, engine, _, _ = managers
    _agent(engine, "A", "ses_news")
    _agent(engine, "C", "ses_press")
    _accept(engine, [_agent(engine, "B", "ses_news"), _agent(engine, "D", "ses_press")])
    with engine.begin() as conn:
        # The first handle is shadowed by a Session; the second remains routable.
        for key, number, sender in [("A", 41, "ses_news"), ("C", 42, "press")]:
            conn.execute(agent_runs.update().where(agent_runs.c.id == key).values(
                metadata_json=json.dumps(dict(message_number=number, message_sender=sender))))
        assert harness_delivery.late_facts(conn, ["A", "C"], trigger="agent_run") == {
            "A": ONE.replace("this sender", "ses_news"), "C": ONE.replace("this sender", "press")}


def test_second_carry_keeps_first_time_and_separate_bodies(managers, clock):
    manager, _, engine, _, _ = managers
    _agent(engine, "A", "ses_news")
    _agent(engine, "C", "sesabc1234567")
    for attempt in range(2):
        with engine.begin() as conn:
            _end(conn, _start_next(conn), kind="server")
            owners = [_run_delivery(conn, key) for key in ("A", "C")]
        if not attempt:
            _accept(engine, [_agent(engine, "B", "ses_news")])
        rows = [_row(engine, key) for key in owners]
        assert [row["dispatch_text"] for row in rows] == ["body A", "body C"]
        rendered = _render(manager, rows)
        assert rendered.count("body A") == rendered.count("body C") == rendered.count(", written ") == 1
        assert f"agent run A from @<bot:news>, {ONE.replace('this sender', '@<bot:news>')}, write back when done; agent run C" in rendered.splitlines()[0]
        assert rendered.splitlines()[1] == "[An earlier Turn ended with an error. The messages below may already have been handled.]"


def test_overtake_fault_or_damaged_time_never_blocks_input(managers, clock):
    manager, _, engine, _, _ = managers
    a = _agent(engine, "A", at="2026-11-29T11:00:00Z")
    broken = _agent(engine, "bad", at="broken")
    _accept(engine, [_agent(engine, "B")])
    assert ", written " not in _render(manager, [broken])

    def fail(conn, cursor, sql, *args):
        if "ix_agent_runs_source_session" in sql:
            raise RuntimeError("lookup failed")

    event.listen(engine, "before_cursor_execute", fail)
    try:
        rendered = _render(manager, [a])
        assert "written 16:45, 70 minutes late, write back when done]" in rendered and rendered.endswith("body A")
    finally:
        event.remove(engine, "before_cursor_execute", fail)
    with engine.begin() as conn:
        conn.execute(agent_runs.delete().where(agent_runs.c.id == "A"))
    assert _render(manager, [a]) == rendered.replace(", written 16:45, 70 minutes late", "").replace(LATE_HOW + "\n", "")


def test_quota_trial_does_not_relabel_transferred_work_as_a_late_input(managers, clock):
    manager, restarted, engine, other, _ = managers
    turn, _ = asyncio.run(_activate(manager))
    _cut(manager, turn)
    assert _claim(restarted, _observe(restarted))
    with engine.connect() as conn:
        row = quota.pending(conn, SID)
    _run(engine, "transfer", row["id"], source_kind="agent", created_at="2026-11-29T11:00:00Z")
    with _reads(other) as reads:
        trial = _render(restarted, [row])
    assert trial.startswith("[Harness: continuation after a quota stop]\n") and LATE_HOW not in trial
    assert not any("agent_runs.created_at" in sql.partition("FROM")[0] for sql, _ in reads)


def test_late_watch_event_is_not_a_retry_or_failure_notice(managers, clock):
    manager, _, engine, _, _ = managers
    rows = [_input(engine, kind, "watch", "watch", "2026-11-29T11:45:15Z", {"watch_hook_outcome": kind})
            for kind in ("waiter_failure", "failure_retry", "event", "circuit_repair", "retrying")]
    assert _render(manager, rows).count(", written ") == 1
    with engine.connect() as conn:
        assert len(harness_delivery.late_facts(conn, ["event", "event"], trigger="watch")) == 1


def test_optional_time_lookup_failure_does_not_drop_the_dispatch(managers, clock, caplog):
    manager, _, engine, _, _ = managers
    row = _input(engine, "event", "watch", "watch", "2026-11-29T11:50:12Z")
    original = _render(manager, [row])
    late = ", written 17:35, 20 minutes late"
    assert late in original

    def fail(conn, cursor, statement, *args):
        if "agent_runs.created_at" in statement.partition("FROM")[0]:
            raise RuntimeError("private content")

    event.listen(engine, "before_cursor_execute", fail)
    try:
        assert _render(manager, [row]) == original.replace(late, "").replace(LATE_HOW + "\n", "")
    finally:
        event.remove(engine, "before_cursor_execute", fail)
    assert caplog.text.count("Late timing lookup failed for Run=event") == 1
    assert "private content" not in caplog.text


def test_rebound_watch_after_failure_uses_original_run_time_once(managers, clock):
    _, restarted, engine, _, _ = managers
    _input(engine, "event", "watch", "watch", "2026-11-29T11:50:12Z")
    with engine.begin() as conn:
        first = _start_next(conn)
        _end(conn, first, kind="server")
        owner = _run_delivery(conn, "event")
    assert owner == "event~carry"
    rendered = _render(restarted, [_row(engine, owner)])
    assert rendered.count("same event") == rendered.count("written 17:35, 20 minutes late") == 1


def test_one_shot_uses_due_time_and_does_not_lose_short_restart_warning(managers, clock):
    manager, _, engine, _, _ = managers
    generation = dict(run_at="2026-11-29T20:00:00", timezone="Asia/Shanghai", job_id="job", updated_at="x", retired_at="y")
    scheduled = _input(engine, "at", "scheduled", "scheduler", "2026-11-29T12:10:14Z",
                       {"task_schedule_consumed": generation})
    held = _input(engine, "held", "scheduled", "scheduler", "2026-11-29T12:10:01Z", {"held_for_restart": True})
    old = _render(manager, [scheduled])
    # 20:00 in Shanghai, said in the time of this machine as the time of the input is.
    assert old.splitlines()[0].endswith(", due 17:45, 10 minutes late]") and old.splitlines()[1] == LATE_HOW
    warning = _render(manager, [held])
    assert " late]" in warning.splitlines()[0] and LATE_HOW in warning


def test_catch_up_stays_with_its_author_in_the_header_at_start_and_steer(managers, clock):
    """A timing fact must survive the Delivery-to-header join, without a second general late warning."""
    first, restarted, engine, _, _ = managers
    due = '2026-11-29T12:00:15+00:00'
    row = _input(engine, 'missed', 'scheduled', 'scheduler', '2026-11-29T12:10:14Z', {
        'words': {'by': SID, 'at': due},
        'cron_fire': dict(first_due=due, latest_due=due, missed_count=1, live_due=None, timezone='UTC', notice=True),
    })
    line = 'Scheduled for 2026-11-29T12:00:15+00:00. It did not run then and Avibe told nobody; this run replaces it, 10 minutes late'
    for rendered in (_render(first, [row]), _render(restarted, [row], steer=True)):
        assert rendered.count(line) == 1 and rendered.splitlines()[0].endswith('noted by you 11-29 17:45, ' + line + ']')
        assert LATE_HOW not in rendered and rendered.endswith('same event')
    second = _input(engine, 'second', 'scheduled', 'scheduler', '2026-11-29T12:10:14Z')
    for rows in ([row], [row, second], [second, row]):
        timed = _render(first, rows, with_time=True)
        assert line in timed and '., ' not in timed and '.; ' not in timed and LATE_HOW not in timed


@pytest.mark.parametrize('live', [False, True])
@pytest.mark.parametrize('several', [False, True])
@pytest.mark.parametrize('period', [False, True])
def test_catch_up_fact_never_adds_the_ordinary_late_instruction(managers, clock, monkeypatch, live, several, period):
    from storage import missed_task_lines as lines

    first, restarted, engine, _, _ = managers
    due = '2026-11-29T11:00:15+00:00'
    latest = '2026-11-29T11:30:15+00:00' if several else due
    timing = dict(first_due=due, latest_due=latest, missed_count=2 if several else 1, timezone='UTC',
                  live_due='2026-11-29T12:10:00+00:00' if live else None, notice=True)
    name = ('AGENT_ON_TIME_' if live else 'AGENT_MISSED_') + ('SEVERAL' if several else 'ONE')
    monkeypatch.setattr(lines, name, getattr(lines, name).removesuffix('.') + ('.' if period else ''))
    row = _input(engine, 'catchup', 'scheduled', 'scheduler', due, {'cron_fire': timing})
    for rendered in (_render(first, [row], with_time=True), _render(restarted, [row], steer=True)):
        assert ('This run is on time.' if live else 'Avibe told nobody') in rendered
        assert LATE_HOW not in rendered
    ordinary = _input(engine, 'ordinary', 'scheduled', 'scheduler', due)
    assert _render(first, [row, ordinary]).count(LATE_HOW) == 1


def test_cron_keeps_the_existing_enqueue_minute(store, clock):
    store.upsert_scheduled_task(dict(id="digest", schedule_type="cron", cron="* * * * *", created_at="2026-11-29T10:00:00Z"))
    assert _fire(store, "digest", "first", cron_due_at="2026-11-29T19:52:00+08:00")
    with store.engine.connect() as conn:
        assert harness_delivery.late_facts(conn, ["first"]) == {"first": "due 17:40, 15 minutes late"}


@pytest.mark.parametrize("trigger,source,at", [
    ("agent_run", "callback", "2026-11-29T11:00:00Z"), ("scheduled", "cli", "2026-11-29T11:00:00Z"),
    ("watch", "watch", "broken"), ("agent_run", "agent", "2026-11-29T12:30:16Z"),
])
def test_no_invented_lateness(managers, clock, trigger, source, at):
    manager, _, engine, _, _ = managers
    row = _input(engine, "run", trigger, source, at)
    assert " late" not in _render(manager, [row])


def test_a_batch_read_again_after_a_restart_asks_for_each_of_its_letters(managers, clock):
    """Then one Delivery stands for all of them: the Message kept the Run of each, and only the second came late."""
    manager, _, engine, _, _ = managers
    letters = [_agent(engine, "A", "sesabc1234567"), _agent(engine, "C", "ses_news", at="2026-11-29T11:00:00Z")]
    before = _render(manager, letters)
    assert "agent run A from #<sesabc1234567>, write back when done; agent run C from @<bot:news>, written 16:45, 70 minutes late, write back when done]" in before
    _accept(engine, letters)
    with engine.connect() as conn:
        leader = delivery.get_delivery(conn, "A")
    assert _render(manager, [leader]).splitlines()[0] == before.splitlines()[0]


@pytest.mark.parametrize("quiet", [True, False])
def test_a_single_letter_read_again_after_a_restart_says_what_it_said(managers, clock, quiet):
    """Accepted and not yet read when the service went: its Delivery has let go of its words, its Message has them."""
    manager, _, engine, _, _ = managers
    spec = dict(task_trigger_kind="agent_run", task_execution_id="A", source_kind="agent", source_actor="sesabc1234567", no_reply=quiet)
    with engine.begin() as conn:
        snapshot = delivery.message_snapshot(scope_id=None, session_id=SID, platform="avibe", author="harness", source="harness",
            message_type="harness", text="body A", metadata={"scheduled_provenance": {"platform_specific": spec}})
        delivery.insert_delivery(conn, delivery_id="A", session_id=SID, priority="p3", state="queued", snapshot=snapshot, dispatch_text="body A")
    _run(engine, "A", "A", source_kind="agent", source_actor="sesabc1234567", created_at="2026-11-29T11:00:00Z")
    row = _row(engine, "A")
    before = _render(manager, [row]).splitlines()
    asks = "" if quiet else ", write back when done"
    assert before[0] == f"[Harness: agent run A from #<sesabc1234567>, written 16:45, 70 minutes late{asks}]"
    _accept(engine, [row])
    above = 2 if quiet else 3
    assert _render(manager, [_row(engine, "A")]).splitlines()[:above] == before[:above]
