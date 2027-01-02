"""A quota cut consumes its input. Only a new Harness fact may start its successor."""

import asyncio
import json

from unittest.mock import AsyncMock, Mock, patch

import pytest
from sqlalchemy import event

from core.agent_input import AgentInputMetadata, harness_label
from storage import message_deliveries as store
from storage import quota_continuations as quota
from storage.models import session_turns
from tests.backend_failure_retry_helpers import reserve_failure_retry, seed_failed_notice
from tests.test_session_delivery_fsm import _activate, _fsm_schema_template, _seed_session, managers  # noqa: F401

SID = "ses_fsm"
ROUTE = ("codex", "fixture-model")


def _evidence(**facts):
    return {"quota_cut": {
        "cause": "quota_exhausted", "backend": ROUTE[0], "requested_model": ROUTE[1],
        "source_id": "private", "source_label": "Fixture", "stream_started": False,
        "model_output_possible": False, **facts,
    }}


def _cut(manager, turn_id, **facts):
    return manager._terminalize_durable_turn(
        turn_id, "failed", settled_by="result", evidence_kind="terminal_result", evidence=_evidence(**facts),
    )


def test_only_winning_cut_reserves_one_inert_delivery(managers):
    gate, other, engine, _, starts = managers
    turn, _ = asyncio.run(_activate(gate, text="never repeat this"))
    _cut(gate, turn)
    _cut(other, turn, source_label="late")
    with engine.connect() as conn:
        pending = store.get_delivery_by_dedupe(conn, f"quota:{SID}")
        assert pending and pending["state"] == "queued" and pending["priority"] == "p3"
        assert store.outage_route(conn, pending) == ROUTE
        assert not pending["dispatch_text"] and not store.delivery_payload(pending)["text"]
        assert not store.is_vibey_resume_payload(store.delivery_payload(pending))
        assert "never repeat this" not in str(pending)
        assert len(store.outage_holds(conn, ROUTE)) == 1
        source = store.get_turn(conn, turn)
        ending = json.loads(source["terminal_evidence_json"])["ending"]
        assert ending["cause"] == "quota_cut" and ending["at"] == source["terminal_at"]
        assert ending["source_label"] == "Fixture"
    assert len(starts) == 1


def _observe(gate):
    observations, _ = gate.scan_runtime_delivery_recovery(limit=50, occupied=frozenset())
    return next(row for row in observations if row.session_id == SID)


def _claim(gate, observation):
    generation, _ = gate._outage_candidates(observation.outage_route)
    # These ownership tests start at an eligible instant. The route-clock
    # suite exercises the real gate, including its locked recheck.
    with patch.object(store, "quota_trial_deferred", return_value=False):
        return gate._claim_outage_head(observation, generation)


def test_claim_never_admits_a_transcript_resume_or_a_downgraded_empty_marker(managers):
    gate, _, engine, _, _ = managers
    with engine.begin() as conn:
        seed_failed_notice(conn, session_id=SID, evidence=_evidence())
        parked = quota.pending(conn, SID)
        assert not gate._has_resolvable_delivery_input(conn, parked)
        assert not store.has_substantive_content(parked, has_attachments=False)
        assert not store.can_start_carried_batch(conn, SID, [parked])
        legacy = store.message_snapshot(scope_id=None, session_id=SID, platform="avibe", author="harness",
                                        source="harness", message_type="agent_initiated", text="",
                                        metadata={store.VIBEY_RESUME_METADATA_KEY: True})
        altered = {**parked, "snapshot_json": json.dumps(legacy)}
        assert store.is_vibey_resume_payload(store.delivery_payload(altered))
        assert not gate._has_resolvable_delivery_input(conn, altered)


def test_unknown_native_write_is_not_a_second_trial_after_restart(managers):
    gate, restarted, engine, _, starts = managers
    with engine.begin() as conn:
        seed_failed_notice(conn, session_id=SID, evidence=_evidence())
    observed = _observe(gate)
    trial = _claim(gate, observed)
    with engine.connect() as conn:
        attempt = store.get_turn(conn, trial)["start_attempt_id"]
    assert gate._fence_outage_trial_native_start(trial, attempt)
    restarted._active_identity = lambda *_: None
    asyncio.run(restarted.recover_durable_delivery_state())
    with engine.connect() as conn:
        retired = store.get_delivery(conn, observed.delivery_id)
        assert retired["state"] == "retired" and not quota.pending(conn, SID)
        assert "outage_trial_acceptance_unknown" in retired["delivery_history_json"]
    assert not starts


def test_observed_tool_results_and_open_caller_are_facts_not_replayed_commands(managers):
    from datetime import datetime

    from storage import agent_events_service

    gate, _, engine, _, _ = managers
    source, _ = asyncio.run(_activate(gate))
    with engine.begin() as conn:
        for event_type in ("tool_call", "tool_result", "tool_call"):
            agent_events_service.append(conn, scope_id=None, session_id=SID, platform="avibe", turn_id=source,
                                        event_type=event_type, text="private arguments")
    _cut(gate, source)
    with engine.connect() as conn:
        cut = {**quota.current_cut(conn, quota.pending(conn, SID)), "backend": "vibey"}  # Nobody else records results.
        value = quota.fact(cut, datetime.fromisoformat(cut["at"].replace("Z", "+00:00")), ("ses_caller",))
        assert "had completed 1 tool call and started 1 more whose result is not known." in value.model_text
        assert value.model_text.endswith("#<ses_caller> is still waiting for the result of this work.")
        assert "private arguments" not in value.model_text


@pytest.mark.parametrize("reply,calls,results,possible,activity", [
    (True, 2, 2, True, "had written output and completed 2 tool calls"),
    (True, 0, 0, True, "had written output"),
    (False, 1, 1, True, "had completed 1 tool call"),
    (False, 0, 0, True, "may have begun to write"),
    (False, 0, 0, False, "had written nothing"),
    (True, 2, 1, True, "had written output, completed 1 tool call and started 1 more whose result is not known"),
    (False, 1, 0, False, "had started 1 tool call whose result is not known"),
    (True, 2, 0, False, "had written output and started 2 tool calls whose results are not known"),
])
def test_cut_note_reports_only_recorded_work(reply, calls, results, possible, activity):
    from datetime import datetime, timezone

    cut = {"at": "2026-12-25T00:00:00Z", "source_label": "Fixture", "reply": reply,
           "tool_calls": calls, "tool_results": results, "model_output_possible": possible}
    first, second = quota.fact(cut, datetime.now(timezone.utc)).model_text.splitlines()
    assert first.endswith(f"Before the cut it {activity}. If that work is done by now, output only `<silent>reason</silent>`.")
    assert second.startswith("The route is available again since ")


@pytest.mark.parametrize("backend", ["claude", "codex", "opencode"])
@pytest.mark.parametrize("reply,calls,activity", [
    (False, 1, "had made 1 tool call; a result missing from your history is unknown"),
    (True, 3, "had written output and made 3 tool calls; a result missing from your history is unknown"),
    (False, 0, "had written nothing"),
])
def test_cut_note_calls_no_finished_command_of_another_program_unknown(managers, backend, reply, calls, activity):
    """Only its calls are recorded here. Said to be unknown, a finished command may be run again.

    Nor is a history promised: after a change of the program the wait goes on in one that has none of these calls.
    """
    from datetime import datetime

    from storage import agent_events_service

    gate, _, engine, _, _ = managers
    turn, _ = asyncio.run(_activate(gate))
    with engine.begin() as conn:
        for _ in range(calls):  # As the program's adapter leaves them: no result.
            agent_events_service.append(conn, scope_id=None, session_id=SID, platform="avibe", turn_id=turn,
                                        event_type="tool_call", text="a step")
    _cut(gate, turn)
    with engine.connect() as conn:
        cut = quota.current_cut(conn, quota.pending(conn, SID))
    assert (cut["backend"], cut["tool_calls"], cut["tool_results"]) == ("codex", calls, 0)
    gate._unpark_switched_outage_holds(SID, ROUTE, ("claude", "another-model"))
    with engine.connect() as conn:
        assert quota.current_cut(conn, quota.pending(conn, SID)) == cut  # The note still speaks of the program that was cut.
    text = quota.fact({**cut, "backend": backend, "reply": reply}, datetime.fromisoformat(cut["at"].replace("Z", "+00:00"))).model_text
    assert f"Before the cut it {activity}. " in text and "not known" not in text


def test_quota_cut_hints_at_a_fresh_delivery_scan(managers):
    from core.runtime_work import RuntimeWorkLane

    gate, _, _, _, _ = managers
    turn, _ = asyncio.run(_activate(gate))
    supervisor = gate.controller.runtime_work_supervisor = Mock()
    _cut(gate, turn)
    # The regular delivery scan still finds the wait if this hint is missed.
    supervisor.notify.assert_called_once_with(RuntimeWorkLane.SESSION_DELIVERIES, reset_cursor=True)


def test_failed_wake_preserves_all_terminal_effects_and_stop(managers, monkeypatch, caplog):
    from core.inbox_events import bus

    gate, _, engine, _, _ = managers
    turn, _ = asyncio.run(_activate(gate))
    broken = Mock(side_effect=RuntimeError("private fault"))
    monkeypatch.setattr(quota, "wake", broken)
    effects = Mock()
    monkeypatch.setattr(gate, "_publish_terminal_inbox_update", effects.inbox)
    monkeypatch.setattr(gate, "_publish_queue_update", effects.queue)
    monkeypatch.setattr(bus, "publish", effects.publish)
    gate._restart_recovery_wakes[SID] = (effects.loop, effects.event)
    _cut(gate, turn)
    effects.inbox.assert_called_once_with(SID)
    effects.loop.call_soon_threadsafe.assert_called_once_with(effects.event.set)
    assert [r.message for r in caplog.records if r.message.startswith("Quota wake")] == [f"Quota wake failed for Turn={turn}"]
    assert "private fault" not in caplog.text

    def published(owner):
        effects.reset_mock()
        gate._publish_terminalize_effects(turn_id=turn, owner_session_id=SID, result={"changed": True, "quota_owner": owner},
                                         materialized_id=None, requeued_input=True, status_changed=True, projected_status="idle")
        return list(effects.mock_calls)

    assert published(None) == published(_observe(gate).delivery_id)
    assert asyncio.run(gate.cancel(SID))["ok"]
    assert broken.call_count == 3


def test_closure_failure_rolls_back_only_the_optional_history(managers, monkeypatch):
    from storage import harness_delivery

    _, _, engine, _, _ = managers
    with engine.begin() as conn:
        _, _, inputs = seed_failed_notice(conn, session_id=SID, not_written=True)
        row = store.get_delivery(conn, inputs[0]["id"])
        seed_failed_notice(conn, session_id=SID, evidence=_evidence())
        before = quota.pending(conn, SID)
        record = quota.record_closed

        def fail_after_write(*args):
            record(*args)
            raise RuntimeError("private fault")

        broken = Mock(side_effect=fail_after_write)
        monkeypatch.setattr(quota, "record_closed", broken)
        harness_delivery._retire(conn, row, [], "scheduled_input_expired")
        broken.assert_called_once()
    with engine.connect() as conn:
        assert store.get_delivery(conn, row["id"])["state"] == "retired"
        assert quota.pending(conn, SID) == before


def test_selection_hint_and_internal_dispatch_are_optional(managers, monkeypatch, caplog):
    from core import inbox_events, internal_server
    from tests.test_internal_server import _dispatch_round_trip
    from vibe import internal_client, ui_server

    _, _, engine, _, _ = managers
    with engine.begin() as conn:
        seed_failed_notice(conn, session_id=SID, evidence=_evidence())
        owner = quota.pending(conn, SID)["id"]
    monkeypatch.setattr(ui_server, "_projects_engine", lambda: engine)
    dispatch = AsyncMock(side_effect=RuntimeError("private fault"))
    monkeypatch.setattr(internal_client, "dispatch_async", dispatch)
    asyncio.run(ui_server._wake_quota_after_selection(SID))
    payload = {"session_id": SID, "user_message_id": owner}
    dispatch.assert_awaited_once_with(payload, timeout=1)
    assert "Quota wake after selection failed" in caplog.text and "private fault" not in caplog.text
    monkeypatch.setattr(internal_server, "get_cached_sqlite_engine", lambda: engine)
    monkeypatch.setattr(inbox_events, "_CONTROLLER_PROCESS", False)
    wake = Mock(side_effect=RuntimeError("private fault"))
    monkeypatch.setattr(quota, "wake", wake)
    assert asyncio.run(_dispatch_round_trip(payload)).status_code == 202
    wake.assert_called_once()


async def test_im_stop_reaches_the_same_idle_owner(managers):
    gate, _, engine, _, _ = managers
    with engine.begin() as conn:
        seed_failed_notice(conn, session_id=SID, evidence=_evidence())
        wait = quota.pending(conn, SID)["id"]
    interrupt = AsyncMock(return_value=True)
    handler, incoming, send = _im_stop(gate, interrupt)
    failed = _fail_first_wait_probe(engine)
    assert await handler.handle_im_stop(incoming)
    assert failed and not interrupt.await_count
    assert send.await_count == 1 and send.await_args.args[1] == "command.stop.waitCanceled"
    with engine.connect() as conn:
        assert not quota.pending(conn, SID)
        assert store.get_delivery(conn, wait)["state"] == "retired"


def _fail_first_wait_probe(engine):
    failed = []

    @event.listens_for(engine, "before_cursor_execute")
    def fail(conn, cursor, sql, params, *rest):
        if not failed and sql.startswith("SELECT") and f"quota:{SID}" in params:
            failed.append(True)
            raise RuntimeError("wait lookup failed")

    return failed


def _im_stop(gate, interrupt):
    from types import SimpleNamespace
    from core.handlers.command_handlers import CommandHandlers
    from tests.test_session_delivery_fsm import _context

    incoming = _context()
    incoming.platform = "telegram"
    handler = CommandHandlers.__new__(CommandHandlers)
    controller = handler.controller = gate.controller
    controller.command_handler = handler
    controller.session_turns = gate
    controller.session_handler = SimpleNamespace(get_base_session_id=lambda _: SID)
    controller.resolve_agent_run_target = lambda _ctx, **kw: SimpleNamespace(workdir="/")
    controller.agent_service.handle_stop = interrupt
    handler._skip_bot_room = AsyncMock(return_value=False)
    handler._get_session_key = Mock(return_value="telegram::room")
    handler._t = lambda key, **kwargs: key
    send = AsyncMock()
    handler._get_im_client = lambda _: SimpleNamespace(send_message=send)
    return handler, incoming, send


@pytest.mark.parametrize("fault", ["claim", "lookup_claim", "busy", "refused", "unknown", "receipt", "both", "exception", "cancelled"])
async def test_im_stop_reaches_the_backend_once_or_reports_failure(managers, fault):
    gate, _, engine, _, _ = managers
    turn, _ = await _activate(gate)
    attempts, accepted = [], []

    async def interrupt(backend, request):
        attempts.append(request.context)
        assert backend == "codex"
        if fault == "cancelled":
            raise asyncio.CancelledError
        if fault in {"refused", "unknown"} and request.context is not incoming:
            request.stop_failure_reason = fault
            return False
        if fault == "exception":
            raise RuntimeError("private fault")
        if fault == "both":
            return False
        accepted.append(request.context)
        return True

    handler, incoming, send = _im_stop(gate, interrupt)
    if fault == "lookup_claim":
        failed = _fail_first_wait_probe(engine)
    if fault in {"claim", "receipt", "both", "lookup_claim"}:
        state = "waiting_terminal" if fault == "receipt" else "interrupting"

        @event.listens_for(engine, "before_cursor_execute")
        def fail(conn, cursor, sql, params, *rest):
            if sql.startswith("UPDATE session_turns") and state in params:
                raise RuntimeError("private fault")

    with engine.connect() as lock:
        if fault == "busy":
            event.listen(engine, "checkout", lambda db, *_: db.execute("PRAGMA busy_timeout=10"))
            lock.exec_driver_sql("BEGIN IMMEDIATE")
        if fault == "cancelled":
            with pytest.raises(asyncio.CancelledError):
                await handler.handle_im_stop(incoming)
            assert not accepted and not send.await_count
            return
        ok = await handler.handle_im_stop(incoming)
    if fault == "lookup_claim":
        assert failed and accepted == [incoming] and not ok and send.await_count == 1
    elif fault in {"both", "exception", "unknown"}:
        # An unknown outcome (also a fault inside the backend) never gets a second interrupt.
        assert attempts[-1] is incoming if fault == "both" else len(attempts) == 1
        assert not ok and not accepted and send.await_count == 1
        assert "error.stopFailed" in send.await_args.args[1] and "private fault" not in send.await_args.args[1]
    else:
        assert ok and len(accepted) == 1 and not send.await_count
        if fault == "receipt":
            with engine.connect() as conn:
                assert store.get_turn(conn, turn)["control_state"] == "interrupting"
        elif fault == "busy":
            assert accepted[0] is not incoming  # early call on the restored runtime, no room fallback
            if note := gate._early_stops.get(turn):
                await note.task
        else:
            assert accepted[0] is incoming


@pytest.mark.parametrize("active", [False, True])
@pytest.mark.parametrize("entry", ["session", "im"])
async def test_failed_wait_stop_is_retryable_even_if_a_turn_stopped(managers, active, entry):
    from core.internal_server import cancel_status_code

    gate, _, engine, _, _ = managers
    with engine.begin() as conn:
        seed_failed_notice(conn, session_id=SID, evidence=_evidence())
        wait = quota.pending(conn, SID)["id"]
    if active:
        turn, _ = await _activate(gate)
    interrupt = AsyncMock(return_value=True)
    handler, incoming, send = _im_stop(gate, interrupt)
    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE TRIGGER fail_retire AFTER UPDATE ON message_deliveries "
                             "WHEN NEW.state='retired' BEGIN SELECT RAISE(ABORT, 'retirement fault'); END")
    if entry == "session":
        result = await gate.cancel(SID, person_stop=True)
        assert not result["ok"] and result["code"] == "stop_failed" and cancel_status_code(result) == 409
    else:
        assert not await handler.handle_im_stop(incoming)
        assert send.await_count == 1 and "error.stopFailed" in send.await_args.args[1]
    with engine.begin() as conn:
        assert quota.pending(conn, SID)["id"] == wait
        conn.exec_driver_sql("DROP TRIGGER fail_retire")
        if active:
            assert store.get_turn(conn, turn)["control_receipt_outcome"] == "accepted"
    assert (await gate.cancel(SID, person_stop=True))["ok"]
    assert interrupt.await_count == int(active)
    with engine.connect() as conn:
        assert quota.pending(conn, SID) is None and store.get_delivery(conn, wait)["state"] == "retired"


@pytest.mark.parametrize("failed_wait", [False, True])
async def test_accepted_interrupt_survives_lost_control_receipt_once(managers, failed_wait):
    gate, _, engine, _, _ = managers
    if failed_wait:
        with engine.begin() as conn:
            seed_failed_notice(conn, session_id=SID, evidence=_evidence())
    turn, _ = await _activate(gate)
    pointers = []

    @event.listens_for(engine, "before_cursor_execute")
    def observe(conn, cursor, sql, params, *rest):
        if sql.startswith("INSERT INTO state_meta") and f"pending_stop:{SID}" in params:
            pointers.append(turn)

    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE TRIGGER lose_receipt AFTER UPDATE ON session_turns "
                             "WHEN NEW.control_state='waiting_terminal' BEGIN SELECT RAISE(ABORT, 'receipt'); END")
        if failed_wait:
            conn.exec_driver_sql("CREATE TRIGGER fail_retire AFTER UPDATE ON message_deliveries "
                                 "WHEN NEW.state='retired' BEGIN SELECT RAISE(ABORT, 'retirement'); END")
    result = await gate.cancel(SID, person_stop=True)
    if failed_wait:
        assert not result["ok"] and result["reason"] == "quota_wait_not_canceled"
        with engine.begin() as conn:
            assert quota.pending(conn, SID)
            conn.exec_driver_sql("DROP TRIGGER fail_retire")
    else:
        assert result["ok"] and result["interrupt_accepted"]
    assert (await gate.cancel(SID, person_stop=True))["ok"]
    gate.controller.command_handler.handle_stop.assert_awaited_once()
    with engine.begin() as conn:
        assert not quota.pending(conn, SID)
        assert store.get_turn(conn, turn)["control_state"] == "interrupting"
        for expected in (True, False):
            assert store.terminalize_turn(conn, turn, outcome="canceled", settled_by="stopped",
                                          evidence_kind="terminal_result")["changed"] is expected
        assert json.loads(store.get_turn(conn, turn)["terminal_evidence_json"])["ending"]["cause"] == "person_stop"
    assert pointers == [turn]


@pytest.mark.parametrize("persistent", [False, True])
async def test_wait_stop_retries_one_real_writer_timeout(managers, persistent):
    gate, _, engine, _, _ = managers
    with engine.begin() as conn:
        seed_failed_notice(conn, session_id=SID, evidence=_evidence())
    busy = []
    with engine.connect() as lock:
        lock.exec_driver_sql("BEGIN IMMEDIATE")
        event.listen(engine, "checkout", lambda db, *_: db.execute("PRAGMA busy_timeout=10"))

        @event.listens_for(engine, "handle_error")
        def release(error):
            if error.statement == "BEGIN IMMEDIATE" and "locked" in str(error.original_exception):
                # The zero-timeout Stop probe isn't a retirement attempt.
                if error.connection.connection.driver_connection.execute("PRAGMA busy_timeout").fetchone()[0] == 0:
                    return
                busy.append(error.statement)
                if not persistent:
                    lock.rollback()

        result = await gate.cancel(SID, person_stop=True)
    assert len(busy) == (2 if persistent else 1)
    assert result["ok"] is not persistent
    if persistent:
        assert result["code"] == "stop_failed"
        assert (await gate.cancel(SID, person_stop=True))["ok"]
    with engine.connect() as conn:
        assert quota.pending(conn, SID) is None


@pytest.mark.parametrize("phase", ["exact", "pinned_session", "after_write", "after_commit"])
def test_stop_retries_only_a_rolled_back_session_retirement(managers, phase):
    import sqlite3

    _, _, engine, _, _ = managers
    with engine.begin() as conn:
        seed_failed_notice(conn, session_id=SID, evidence=_evidence())
        wait = quota.pending(conn, SID)["id"]
    writes = []

    @event.listens_for(engine, "after_cursor_execute")
    def after_write(conn, cursor, sql, params, *rest):
        if sql.startswith("UPDATE message_deliveries") and "retired" in params:
            writes.append(wait)
            if phase != "after_commit" and len(writes) == 1:
                raise sqlite3.OperationalError("database is locked")

    @event.listens_for(engine, "before_cursor_execute")
    def after_commit(conn, cursor, sql, params, *rest):
        if phase == "after_commit" and writes and sql.startswith("SELECT") and f"quota:{SID}" in params:
            pytest.fail("a post-commit fault retried the wait lookup")

    if phase in {"after_write", "pinned_session"}:
        if phase == "pinned_session":
            assert quota.cancel_queued(engine, SID, matches=lambda row: row["id"] == wait)
        else:
            assert quota.cancel_queued(engine, SID)
        assert len(writes) == 2
    elif phase == "exact":
        from sqlalchemy.exc import OperationalError
        with pytest.raises(OperationalError, match="locked"):
            quota.cancel_queued(engine, SID, wait)
        assert len(writes) == 1
    else:
        from storage import quota_notices
        from unittest.mock import patch
        with patch.object(quota_notices, "publish", side_effect=sqlite3.OperationalError("database is locked")):
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                quota.cancel_queued(engine, SID)
        assert len(writes) == 1
    with engine.connect() as conn:
        assert store.get_delivery(conn, wait)["state"] == ("queued" if phase == "exact" else "retired")


@pytest.mark.parametrize("fault", ["commit_busy", "non_busy"])
async def test_wait_stop_does_not_retry_commit_or_non_busy_errors(managers, monkeypatch, fault):
    import sqlite3
    from storage import quota_notices

    gate, _, engine, _, _ = managers
    with engine.begin() as conn:
        seed_failed_notice(conn, session_id=SID, evidence=_evidence())
        wait = quota.pending(conn, SID)["id"]
    retire = Mock(wraps=store.retire_not_written)
    publish = Mock(wraps=quota_notices.publish)
    monkeypatch.setattr(store, "retire_not_written", retire)
    monkeypatch.setattr(quota_notices, "publish", publish)

    # Fail once so an unintended retry would actually retire the wait.
    @event.listens_for(engine, "commit")
    def fail_commit(conn):
        if fault == "commit_busy" and retire.call_count == 1:
            raise sqlite3.OperationalError("database is locked")

    @event.listens_for(engine, "after_cursor_execute")
    def fail_statement(conn, cursor, sql, params, *rest):
        if fault == "non_busy" and retire.call_count == 1 and sql.startswith("UPDATE message_deliveries"):
            raise sqlite3.OperationalError("disk I/O error")

    result = await gate.cancel(SID, person_stop=True)
    assert not result["ok"] and result["code"] == "stop_failed"
    retire.assert_called_once()
    publish.assert_not_called()
    with engine.connect() as conn:
        assert quota.pending(conn, SID)["id"] == wait
        assert store.get_delivery(conn, wait)["state"] == "queued"


def _web_stop(gate, engine, monkeypatch):
    from types import SimpleNamespace
    import httpx
    from core import internal_server
    from tests.test_session_delivery_fsm import _context
    from vibe import internal_client, ui_server

    gate.controller.session_turns = gate
    app = internal_server.create_app(gate.controller)
    gate.bind_context(_context)
    endpoint = SimpleNamespace(base_url="http://testserver", headers={}, descriptor=None)
    monkeypatch.setattr(internal_client, "_resolve_endpoint_async", AsyncMock(return_value=endpoint))
    monkeypatch.setattr(internal_client, "_async_transport", lambda _: httpx.ASGITransport(app=app, raise_app_exceptions=False))
    monkeypatch.setattr(ui_server, "_projects_engine", lambda: engine)
    return ui_server.sessions_cancel


@pytest.mark.parametrize("entry", ["web", "slash", "inline"])
@pytest.mark.parametrize("active", [False, True])
async def test_stop_cannot_skip_a_wait_on_failed_switch_read(managers, monkeypatch, entry, active):
    from tests.test_im_stop_response import invoke_im_stop

    gate, _, engine, _, _ = managers
    with engine.begin() as conn:
        seed_failed_notice(conn, session_id=SID, evidence=_evidence())
        wait = quota.pending(conn, SID)["id"]
    if active:
        turn, _ = await _activate(gate)
    gate.controller.agent_service.handle_stop = AsyncMock(return_value=True)
    reads = []

    @event.listens_for(engine, "before_cursor_execute")
    def fail_switch_read(conn, cursor, sql, params, *rest):
        if sql.startswith("SELECT") and "FROM state_meta" in sql and any(
            isinstance(key, str) and key.startswith("experimental.") for key in params
        ):
            reads.append(sql)
            raise RuntimeError("switch lookup failed")

    if entry == "web":
        cancel = _web_stop(gate, engine, monkeypatch)
        response, status = await cancel(SID)
    else:
        await invoke_im_stop(gate, SID, inline=entry == "inline")
    with engine.connect() as conn:
        # Inspect the exact Delivery, not a lookup that could hide it on error.
        assert store.get_delivery(conn, wait)["state"] == "retired"
        if active:
            assert store.get_turn(conn, turn)["control_receipt_outcome"] == "accepted"
    if entry == "web":
        assert status == 200 and json.loads(response.body)["ok"]
    assert not reads


async def test_web_stop_preserves_failed_wait_when_active_owner_writer_also_fails(managers, monkeypatch):
    gate, _, engine, _, _ = managers
    with engine.begin() as conn:
        seed_failed_notice(conn, session_id=SID, evidence=_evidence())
        wait = quota.pending(conn, SID)["id"]
    turn, _ = await _activate(gate)
    cancel = _web_stop(gate, engine, monkeypatch)
    attempts = []

    @event.listens_for(engine, "before_cursor_execute")
    def fail_writers(conn, cursor, sql, params, *rest):
        if sql == "BEGIN IMMEDIATE" and cursor.connection.execute("PRAGMA busy_timeout").fetchone()[0] != 0:
            attempts.append(sql)
            raise RuntimeError("writer fault")

    response, status = await cancel(SID)
    assert len(attempts) == 2  # wait retirement, then the live Turn's Stop control
    assert status == 409
    body = json.loads(response.body)
    assert not body["ok"] and body["code"] == "stop_failed" and body["reason"] == "quota_wait_not_canceled"
    with engine.connect() as conn:
        assert quota.pending(conn, SID)["id"] == wait
        assert store.get_turn(conn, turn)["state"] == "active"


@pytest.mark.parametrize("case", ["room", "thread", "missing"])
def test_fresh_slash_stop_uses_only_the_existing_room_anchor(managers, monkeypatch, case):
    import core.services.agent_run_target as target_mod
    from core.handlers.command_handlers import CommandHandlers
    from core.handlers.session_handler import SessionHandler
    from modules.im import MessageContext
    from storage.models import agent_sessions
    from storage.settings_service import upsert_scope

    gate, _, engine, _, _ = managers
    with engine.begin() as conn:
        seed_failed_notice(conn, session_id=SID, evidence=_evidence())
        scope_id = upsert_scope(conn, "slack", "channel", "C1", now=store.turn_now_iso())
        if case != "missing":
            conn.execute(
                agent_sessions.update()
                .where(agent_sessions.c.id == SID)
                .values(scope_id=scope_id, session_anchor="slack_T1" if case == "thread" else "slack_C1")
            )
    context = MessageContext(user_id="U1", channel_id="C1", platform="slack", message_id="trigger",
                             thread_id="T1" if case == "thread" else None,
                             platform_specific={"command": "/stop", "trigger_id": "trigger", "is_dm": False})
    from types import SimpleNamespace

    find_spy = Mock(wraps=target_mod.find_existing_session_for_context)
    monkeypatch.setattr(target_mod, "find_existing_session_for_context", find_spy)
    handler = CommandHandlers.__new__(CommandHandlers)
    handler.controller = gate.controller
    handler.config = gate.controller.config
    handler.controller.session_turns = gate
    handler.controller.session_handler = SessionHandler.__new__(SessionHandler)
    handler.controller.session_handler.controller = gate.controller
    handler._skip_bot_room = AsyncMock(return_value=False)
    handler._get_session_key = Mock(return_value="slack::C1")
    send = AsyncMock()
    handler._get_im_client = lambda _ctx: SimpleNamespace(send_message=send)
    handler.handle_stop = AsyncMock(return_value=False)
    canceled = case in {"room", "thread"}
    assert asyncio.run(handler.handle_im_stop(context)) is canceled
    assert send.await_count == int(canceled)
    if canceled:
        assert send.await_args.args[1] == "Stopped. It won't go on by itself."
    find_spy.assert_called_once()
    assert find_spy.call_args.args[0].message_id is None
    assert find_spy.call_args.kwargs["base_session_id"] == ("slack_T1" if case == "thread" else "slack_C1")
    assert context.message_id == "trigger" and "agent_session_id" not in context.platform_specific
    assert handler.handle_stop.await_count == int(not canceled)
    with engine.connect() as conn:
        assert bool(store.get_delivery_by_dedupe(conn, f"quota:{SID}")) is not canceled


def test_restart_claim_refreshes_one_input_and_acceptance_consumes_it(managers, monkeypatch):
    gate, other, engine, _, _ = managers
    turn, _ = asyncio.run(_activate(gate))
    _cut(gate, turn, model_output_possible=True, reset_at="2099-01-01T00:00:00Z")
    observed = _observe(other)
    assert observed.outage_route == ROUTE
    trial = _claim(other, observed)
    assert trial and _claim(gate, observed) is None
    with engine.connect() as conn:
        row = quota.pending(conn, SID)
        assert row["state"] == "claimed"
        payload = store.delivery_payload(row)
        assert payload["source"] == payload["author"] == payload["type"] == "harness"
        assert payload["text"] == "Continued by itself"
        spec = store.scheduled_delivery_provenance(payload)["platform_specific"]
        label = harness_label(spec)
        rendered = AgentInputMetadata(harness_source=label).render(row["dispatch_text"], None)
        assert rendered.startswith("[Harness: continuation after a cut, 20")
        assert "may have begun to write." in row["dispatch_text"]
        assert "2099" not in str(row["dispatch_text"]) and "private" not in row["dispatch_text"]
    other._terminalize_durable_turn(trial, "not_written", settled_by="pre_write_failure", evidence_kind="fixture")
    with engine.connect() as conn:
        row = quota.pending(conn, SID)
        assert row["state"] == "queued" and not row["dispatch_text"]
        assert not store.delivery_payload(row)["text"]
    assert not _claim(gate, observed)
    monkeypatch.setattr(gate, "_controller_language", lambda: "zh")
    trial = _claim(gate, _observe(gate))
    with engine.begin() as conn:
        assert store.bind_native_start(conn, trial, expected_version=store.get_turn(conn, trial)["version"],
                                       runtime_key="runtime", runtime_turn_id="active", native_turn_id="native")
        accepted, = store.materialize_start_acceptance(conn, turn_id=trial, evidence={"kind": "fixture"})
        assert not quota.pending(conn, SID)
        assert store.execution_delivery_payload(conn, accepted)["text"] == "已自动继续"
    gate._terminalize_durable_turn(trial, "failed", settled_by="result", evidence_kind="fixture",
                                   evidence={"output_provenance": {"unprocessed_model_route_failure": True}})
    with engine.connect() as conn:
        assert not store.list_queued(conn, SID)


@pytest.mark.parametrize("claim_first", [True, False])
def test_session_stop_beats_stale_recovery_before_native_write(managers, claim_first):
    gate, other, engine, _, _ = managers
    turn, _ = asyncio.run(_activate(gate))
    _cut(gate, turn)
    observed = _observe(other)
    if claim_first:
        assert _claim(other, observed)
    assert asyncio.run(other.cancel(SID))["ok"]
    assert not _claim(gate, observed)
    with engine.connect() as conn:
        assert not quota.pending(conn, SID)
        assert store.get_delivery(conn, observed.delivery_id)["state"] == "retired"
        assert not store.active_turn(conn, SID)


@pytest.mark.parametrize("change", ["served", "reclassified", "later_stop"])
def test_claim_rechecks_actual_ending_before_render(managers, change):
    gate, other, engine, _, starts = managers
    source, _ = asyncio.run(_activate(gate))
    _cut(gate, source)
    observation = _observe(other)
    if change == "later_stop":
        later, _ = asyncio.run(_activate(other, text="separate work"))
        other._terminalize_durable_turn(later, "canceled", settled_by="stopped", evidence_kind="runtime_gone",
                                        evidence={"origin": "person_stop"})
    else:
        with engine.begin() as conn:
            values = {"terminal_outcome": "completed"} if change == "served" else {"terminal_evidence_json": "{}"}
            conn.execute(session_turns.update().where(session_turns.c.id == source).values(**values))
    before = list(starts)
    assert _claim(other, observation) is None
    with engine.connect() as conn:
        retired = store.get_delivery(conn, observation.delivery_id)
        assert retired["state"] == "retired" and "quota_ending_superseded" in retired["delivery_history_json"]
        assert not retired["dispatch_text"] and not retired["message_id"]
        assert not quota.pending(conn, SID) and not store.active_turn(conn, SID)
    assert starts == before


@pytest.mark.parametrize("consume", [False, True])
def test_late_steer_uses_the_cut_turn_owner_even_after_consumption(managers, consume):
    from core.services.agent_steering import SteerOutcome, result as steer_result
    from core.session_turns import DeliveryRequest
    from tests.test_session_delivery_fsm import _context
    from tests.test_turn_input_handoff import _complete

    gate, other, engine, _, starts = managers

    async def exercise():
        turn, _ = await _activate(gate)
        entered, release = asyncio.Event(), asyncio.Event()

        async def accept(*_):
            entered.set()
            await release.wait()
            return steer_result(SteerOutcome.ACCEPTED)

        gate._steer = accept
        receipt = asyncio.create_task(gate.deliver(DeliveryRequest(
            session_id=SID, priority="p1", content="late report", source="harness", author="harness", message_type="harness",
        ), context=_context()))
        await asyncio.wait_for(entered.wait(), 2)
        _cut(other, turn)
        if consume:
            # Exercise receipt storage after consumption even when the live
            # scheduler would fence the trial behind the unresolved steer.
            with engine.begin() as conn:
                owner = quota.pending(conn, SID)
                rendered = quota.render(conn, owner, "en")
                trial = store.new_turn_id()
                store.claim_start_batch(conn, turn_id=trial, session_id=SID, backend="codex",
                                        deliveries=[{**owner, **rendered}], dispatch_text=rendered["dispatch_text"])
                _complete(conn, trial)
        release.set()
        assert (await receipt).state == "accepted"

    asyncio.run(exercise())
    with engine.connect() as conn:
        assert bool(quota.pending(conn, SID)) is not consume
        assert not store.list_queued(conn, SID)
        assert not store.active_turn(conn, SID)
    assert not any(text == "late report" for _, text in starts)


@pytest.mark.parametrize("case", [
    "same", "claimed", "consumed", "other", "consumed_other", "role", "no_authority", "wrong_session", "wrong_turn",
    "stopped", "superseded", "run_owned", "late_run", "batch_run", "claimed_run", "consumed_run",
])
def test_late_steer_only_skips_carry_for_a_live_same_authority_owner(managers, case):
    from tests.test_turn_input_handoff import _complete, _run, _run_delivery

    _, _, engine, _, _ = managers
    sender = {"sub": "B" if case.endswith("other") else "A", "role": "viewer" if case == "role" else "member"}
    if case == "no_authority":
        sender = None
    if case == "wrong_session":
        _seed_session(engine, "ses_other")

    def insert(conn, key, source, authority):
        snapshot = store.message_snapshot(scope_id=None, session_id=SID, platform="avibe", author=source,
                                          source=source, message_type=source, text=key,
                                          metadata={"resource_user_context": authority} if authority else {})
        return store.insert_delivery(conn, delivery_id=key, session_id=SID, priority="p3", state="queued",
                                     snapshot=snapshot, dispatch_text=key)

    with engine.begin() as conn:
        initial = insert(conn, "start", "user", {"sub": "A", "role": "member"})
        store.claim_start_batch(conn, turn_id="cut", session_id=SID, backend="codex", deliveries=[initial], dispatch_text="start")
        assert store.bind_native_start(conn, "cut", expected_version=store.get_turn(conn, "cut")["version"],
                                       runtime_key="test", runtime_turn_id="cut", native_turn_id="native")
        store.materialize_start_acceptance(conn, turn_id="cut", evidence={})
        steer = insert(conn, "steer", "harness", sender)
        assert store.open_steer_attempt(conn, "steer", expected_version=steer["version"], turn_id="cut",
                                        attempt_id="receipt", expected_native_turn_id="native")
    if case == "run_owned":
        _run(engine, "run", "start")
    if case in {"late_run", "batch_run", "run_owned", "claimed_run", "consumed_run"}:
        _run(engine, "late", "steer")
    with engine.begin() as conn:
        store.terminalize_turn(conn, "cut", outcome="failed", settled_by="result", evidence_kind="terminal_result", evidence=_evidence())
        owner = quota.pending(conn, SID)
        assert owner
        if case == "wrong_session":
            from storage.models import message_deliveries

            conn.execute(message_deliveries.update().where(message_deliveries.c.id == owner["id"]).values(session_id="ses_other"))
        if case == "wrong_turn":
            evidence = json.loads(store.get_turn(conn, "cut")["terminal_evidence_json"])
            evidence["ending"]["turn_id"] = "other"
            conn.execute(session_turns.update().where(session_turns.c.id == "cut").values(terminal_evidence_json=json.dumps(evidence)))
        if case in {"claimed", "consumed", "consumed_other", "claimed_run", "consumed_run"}:
            rendered = quota.render(conn, owner, "en")
            store.claim_start_batch(conn, turn_id="trial", session_id=SID, backend="codex",
                                    deliveries=[{**owner, **rendered}], dispatch_text=rendered["dispatch_text"])
            if case not in {"claimed", "claimed_run"}:
                _complete(conn, "trial")
        if case == "superseded":
            assert store.retire_not_written(conn, SID, owner["id"], reason="quota_ending_superseded")
    if case == "stopped":
        assert quota.cancel_queued(engine, SID)
    with engine.begin() as conn:
        if case == "batch_run":
            accepted, = store.materialize_steer_acceptance(conn, leader_delivery_id="steer", expected_attempt_id="receipt",
                                                           turn_id="cut", evidence={})
        else:
            accepted = store.materialize_acceptance(conn, delivery_id="steer", expected_attempt_id="receipt", turn_id="cut", evidence={})
        assert accepted["state"] == "accepted" and accepted["message_id"] == "steer"
        carry = store.get_delivery(conn, "steer~carry")
        if case in {"late_run", "batch_run", "run_owned", "claimed_run", "consumed_run"}:
            assert not carry and "late" not in store.accepted_agent_run_ids_for_turn(conn, "cut")
            linked = store.get_delivery(conn, _run_delivery(conn, "late"))
            if case == "run_owned":
                assert _run_delivery(conn, "run") == owner["id"] != linked["id"]
            elif case in {"claimed_run", "consumed_run"}:
                assert linked["turn_id"] == "trial"
            else:
                assert linked["id"] == owner["id"]
        elif case in {"same", "claimed", "consumed"}:
            assert carry is None
        else:
            assert carry and carry["state"] == "queued" and carry["dispatch_text"] == "steer"
            assert store.admitted_authority(carry["snapshot_json"]) == sender


@pytest.mark.usefixtures("the_old_way")
def test_human_bypasses_wait_and_a_new_cut_joins_the_same_owner(managers):
    gate, other, engine, _, starts = managers
    first, _ = asyncio.run(_activate(gate))
    _cut(gate, first)
    stale = _observe(other)
    second, _ = asyncio.run(_activate(other, text="new work"))
    assert starts[-1][1] == "new work"
    assert not _claim(gate, stale)
    _cut(other, second, source_label="Replacement")
    assert not _claim(gate, stale)
    fresh = _observe(gate)
    assert fresh.delivery_id == stale.delivery_id
    assert _claim(gate, fresh)
    with engine.connect() as conn:
        row = quota.pending(conn, SID)
        assert [item["cut_turn_id"] for item in quota.cuts(row)] == [first, second]
        assert row["dispatch_text"].startswith("Your earlier Turn was cut at ")
        assert "the quota of Fixture ran out" in row["dispatch_text"]
        assert "Messages that came after it were cut too and are not answered yet." in row["dispatch_text"]
        assert "written nothing." in row["dispatch_text"]


@pytest.mark.parametrize('case', ['plain', 'earlier_clock_ahead', 'later', 'later_clock_behind'])
def test_cut_order_is_shared_by_notice_and_admission(managers, case):
    gate, _, engine, _, _ = managers
    if case == 'earlier_clock_ahead':
        earlier, _ = asyncio.run(_activate(gate))
        gate._terminalize_durable_turn(earlier, 'completed', settled_by='result', evidence_kind='terminal_result')
        with engine.begin() as conn:
            conn.execute(session_turns.update().where(session_turns.c.id == earlier).values(
                created_at='2099-01-01T00:00:00.000000Z'))
    with engine.begin() as conn:
        seed_failed_notice(conn, session_id=SID, evidence=_evidence())
        wait = quota.pending(conn, SID)
        if case.startswith('later'):
            _, later, _ = seed_failed_notice(conn, session_id=SID)
            stamp = '2001' if case == 'later_clock_behind' else '2099'
            conn.execute(session_turns.update().where(session_turns.c.id == later['id']).values(
                created_at=f'{stamp}-01-01T00:00:00.000000Z'))
        assert quota.current_ending(conn, wait, for_notice=True)
        assert quota.current_cut(conn, wait)
    trial = _claim(gate, _observe(gate))
    with engine.connect() as conn:
        position = "earlier" if case.startswith("later") else "last"
        assert store.get_turn(conn, trial)["dispatch_text"].startswith(f"Your {position} Turn was cut at ")


@pytest.mark.parametrize("cause", ["backend_refresh", "backend_disabled", "agent_run_canceled", "stopped", "replaced", "restart"])
async def test_non_person_interruption_of_other_work_keeps_the_wait(managers, cause):
    gate, restarted, engine, _, _ = managers
    first, _ = await _activate(gate)
    _cut(gate, first)
    other, _ = await _activate(gate, text="other question")
    if cause == "restart":
        restarted._active_identity = lambda *_: None
        await restarted.recover_durable_delivery_state(SID, service_restart=True)
        gate = restarted
    else:
        gate._terminalize_durable_turn(other, "canceled", settled_by=cause, evidence_kind="terminal_result")
    with engine.connect() as conn:
        assert store.get_turn(conn, other)["terminal_outcome"] in {"failed", "canceled"}
        assert quota.current_ending(conn, quota.pending(conn, SID), for_notice=True)
    seen = _observe(gate)
    trial = _claim(gate, seen)
    assert trial and not _claim(gate, seen)
    with engine.connect() as conn:
        assert store.get_turn(conn, trial)["dispatch_text"].startswith("Your earlier Turn was cut at ")


@pytest.mark.parametrize("path", ["network", "twice", "restart", "completed", "stop"])
async def test_intervening_failures_keep_the_original_wait_until_recovery_or_explicit_end(managers, path):
    from storage import messages_service
    from tests.test_quota_retry_completion import _accept
    from tests.test_turn_input_handoff import _end, _notice

    gate, restarted, engine, _, starts = managers
    first, _ = await _activate(gate)
    with engine.begin() as conn:
        notice = _notice(conn, first)
    _cut(gate, first)
    seen = _observe(gate)
    for i in range(2 if path == "twice" else 1):
        other, _ = await _activate(gate, text=f"other question {i}")
        assert not _claim(gate, seen)
        with engine.begin() as conn:
            failure = _notice(conn, other)
            _end(conn, other, kind="network", notice=False)
            content = messages_service.get_message(conn, notice["id"])["content"]
            assert content["quota_continuation"]["id"] == seen.delivery_id
            assert content["quota_notice"]["waiting"]
            assert "quota_continuation" not in messages_service.get_message(conn, failure["id"])["content"]
            with conn.begin_nested() as attempt:
                assert reserve_failure_retry(conn, failure)["id"] != seen.delivery_id
                attempt.rollback()
    if path == "restart":
        gate = restarted
        await gate.recover_durable_delivery_state()
        seen = _observe(gate)
    elif path == "completed":
        done, _ = await _activate(gate, text="finish")
        gate._terminalize_durable_turn(done, "completed", settled_by="result", evidence_kind="terminal_result")
    elif path == "stop":
        assert (await gate.cancel(SID, person_stop=True))["ok"]
    before = len(starts)
    trial = _claim(gate, seen)
    assert not _claim(gate, seen)
    if path == "stop":
        assert not trial
    else:
        assert trial
        with engine.begin() as conn:
            accepted = store.get_turn(conn, trial)
            assert accepted["initial_delivery_id"] == seen.delivery_id
            assert accepted["dispatch_text"].startswith("Your earlier Turn was cut at ")
            _accept(conn, trial)
            store.terminalize_turn(conn, trial, outcome="completed", settled_by="result", evidence_kind="terminal_result")
    with engine.connect() as conn:
        assert not quota.pending(conn, SID) and not store.active_turn(conn, SID)
        assert "quota_continuation" not in messages_service.get_message(conn, notice["id"])["content"]
    assert len(starts) == before


async def test_clock_step_during_previous_turn_does_not_retire_due_wait(managers):
    gate, _, engine, _, starts = managers
    prior, _ = await _activate(gate)
    gate._terminalize_durable_turn(prior, 'completed', settled_by='result', evidence_kind='terminal_result')
    with engine.begin() as conn:
        conn.execute(session_turns.update().where(session_turns.c.id == prior).values(
            created_at='2099-01-01T00:00:00.000000Z'))
        seed_failed_notice(conn, session_id=SID, evidence=_evidence())
    starts.clear()
    seen = _observe(gate)
    trial = _claim(gate, seen)
    with engine.connect() as conn:
        owner = store.get_delivery(conn, seen.delivery_id)
        assert 'quota_ending_superseded' not in owner['delivery_history_json']
        assert trial and owner['turn_id'] == trial and owner['state'] == 'claimed'
    gate._outage_binding_matches = AsyncMock(return_value=True)
    gate.controller.model_hub_service = Mock(route_eligible_for_held_trial=AsyncMock(return_value=True))
    await gate._start_persisted_turn(trial, read_owner_off_loop=True)
    assert [tid for tid, _ in starts] == [trial]


def test_unrelated_turn_growth_does_not_add_work_to_a_wait(managers):
    from storage import quota_episode

    gate, _, engine, _, _ = managers
    _seed_session(engine, "ses_other")
    with engine.begin() as conn:
        notice, _, _ = seed_failed_notice(conn, session_id=SID, evidence=_evidence())
        owner = quota.pending(conn, SID)
        _, _, inputs = seed_failed_notice(conn, session_id="ses_other")
        params = {"sid": SID, "anchor": notice["id"], "current": ""}
        db = conn.connection.driver_connection

        def count_steps():
            steps = 0

            def step():
                nonlocal steps
                steps += 1
                return 0

            db.set_progress_handler(step, 1)
            try:
                assert quota.current_cut(conn, owner)
                assert quota.current_ending(conn, owner, for_notice=True)
                assert conn.exec_driver_sql(quota_episode._COMPLETED_SINCE, params).scalar() == 0
            finally:
                db.set_progress_handler(None, 0)
            return steps

        before = count_steps()
        conn.exec_driver_sql("""
            WITH RECURSIVE n(i) AS (VALUES(1) UNION ALL SELECT i+1 FROM n WHERE i<1000)
            INSERT INTO session_turns(id, session_id, initial_delivery_id, backend, state, terminal_outcome,
                                      start_receipt_outcome, created_at, updated_at, terminal_at)
            SELECT 'other_'||i, 'ses_other', ?, 'codex', 'terminal', 'not_written', 'not_written', ?, ?, ? FROM n
        """, (inputs[0]["id"], *([store.turn_now_iso()] * 3)))
        assert count_steps() <= before + 10
    assert _claim(gate, _observe(gate))
    with engine.connect() as conn:
        assert quota.current_ending(conn, owner, for_notice=True)
        assert quota.current_cut(conn, owner) is None  # A live trial prevents a second claim.


def test_scoped_read_plans_and_remote_authority_loss(managers):
    gate, _, engine, _, _ = managers
    plans = []

    @event.listens_for(engine, "before_cursor_execute")
    def capture(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("SELECT") and any(term in statement for term in (
            "WHERE message_deliveries.dedupe_key =", "WHERE agent_events.turn_id =", "later.rowid > cut.rowid",
            "min(message_deliveries.submitted_at)",
        )):
            plans.extend(row[3] for row in cursor.connection.execute("EXPLAIN QUERY PLAN " + statement, parameters))

    source, _ = asyncio.run(_activate(gate))
    with engine.begin() as conn:
        from storage.models import messages

        # Persisted remote origin no longer grants access. It must not become
        # an ordinary local Harness input just because the sender changed.
        message_id = store.get_turn(conn, source)["initial_delivery_id"]
        conn.execute(messages.update().where(messages.c.id == message_id).values(
            metadata_json=json.dumps({"resource_user_context": {"source": "remote", "can_chat": False}}),
        ))
    _cut(gate, source)
    seen = _observe(gate)
    assert _claim(gate, seen) is None
    with engine.connect() as conn:
        assert not quota.pending(conn, SID)
        retired = store.get_delivery(conn, seen.delivery_id)
        assert retired["state"] == "retired" and "quota_ending_superseded" not in retired["delivery_history_json"]
    assert all("SEARCH" in plan for plan in plans), plans
    for key in ("dedupe_key=?", "turn_id=?", "ix_session_turns_session_outcome (session_id=?)", "session_id=? AND state=?"):
        assert any(key in plan for plan in plans), plans


def test_retry_and_queue_controls_cannot_bypass_recovery(managers):
    gate, _, engine, _, _ = managers
    with engine.begin() as conn:
        notice, _, _ = seed_failed_notice(conn, session_id=SID, evidence=_evidence())
        owner = quota.pending(conn, SID)
        assert not store.list_queued(conn, SID)
        assert not store.retire_queued(conn, SID, owner["id"])
        assert reserve_failure_retry(conn, notice)["id"] == owner["id"]
    assert _claim(gate, _observe(gate))
    with engine.begin() as conn:
        assert reserve_failure_retry(conn, notice)["id"] == owner["id"]
        assert not store.claimable_fifo_head(conn, SID)


async def test_fenced_oldest_wait_does_not_block_another_session_on_the_route(managers, monkeypatch):
    from types import SimpleNamespace
    from core.session_turns import _EarlyStop

    gate, _, engine, _, _ = managers
    _seed_session(engine, "second")
    with engine.begin() as conn:
        for sid in (SID, "second"):
            seed_failed_notice(conn, session_id=sid, evidence=_evidence())
    observed, _ = gate.scan_runtime_delivery_recovery(limit=50, occupied=frozenset())
    indexed = {row.delivery_id: row for row in observed}
    # Drive both reads after the route distance has elapsed: only the
    # accepted Stop should keep the older head from starting.
    monkeypatch.setattr(store, "quota_trial_deferred", lambda *args: False)
    generation, (older, younger) = gate._outage_candidates(ROUTE)
    # The older Turn cut during its interrupt. Acceptance is waiting for
    # retirement; the younger Session must still be able to try this route.
    tid = quota.cuts(older)[-1]["cut_turn_id"]
    gate._early_stops[tid] = _EarlyStop(tid, None, None)
    assert not gate._claim_outage_head(indexed[older["id"]], generation)
    gate.controller.model_hub_service = SimpleNamespace(route_eligible_for_held_trial=AsyncMock(return_value=True))
    monkeypatch.setattr(gate, "_outage_binding_matches", AsyncMock(return_value=True))
    monkeypatch.setattr(gate, "_start_persisted_turn", AsyncMock(return_value=True))
    assert await gate.recover_outage_head(indexed[younger["id"]])
    with engine.connect() as conn:
        assert store.get_delivery(conn, older["id"])["state"] == "queued"
        assert store.active_turn(conn, younger["session_id"])["initial_delivery_id"] == younger["id"]


def test_thirty_sessions_share_one_trial_until_verified(managers, monkeypatch):
    monkeypatch.setattr(store, "quota_trial_deferred", lambda *args: False)
    gate, other, engine, _, _ = managers
    for number in range(30):
        sid = f"held-{number:02d}"
        _seed_session(engine, sid)
        with engine.begin() as conn:
            seed_failed_notice(conn, session_id=sid, evidence=_evidence())
    observed, _ = gate.scan_runtime_delivery_recovery(limit=50, occupied=frozenset())
    indexed = {o.delivery_id: o for o in observed}
    generation, candidates = gate._outage_candidates(ROUTE)
    assert len(indexed) == len(candidates) == 30
    first, second = [indexed[row["id"]] for row in candidates[:2]]
    trial = gate._claim_outage_head(first, generation)
    assert trial and other._claim_outage_head(second, generation) is None
    with engine.begin() as conn:
        assert store.bind_native_start(conn, trial, expected_version=store.get_turn(conn, trial)["version"],
                                       runtime_key="first", runtime_turn_id="first", native_turn_id="first")
        store.materialize_start_acceptance(conn, turn_id=trial, evidence={"kind": "fixture"})
    assert other._claim_outage_head(second, generation) is None
    with engine.begin() as conn:
        assert store.record_outage_route_success(conn, ROUTE, store.turn_now_iso())
    assert _claim(other, second)


def test_no_write_for_stale_generation_or_switched_route(managers, monkeypatch):
    gate, other, engine, _, _ = managers
    with engine.begin() as conn:
        seed_failed_notice(conn, session_id=SID, evidence=_evidence())
    old = _observe(gate)
    generation, _ = gate._outage_candidates(ROUTE)
    replacement = ("codex", "replacement")
    monkeypatch.setattr(other, "_outage_binding_matches", AsyncMock(return_value=False))
    monkeypatch.setattr(quota, "selected_route", AsyncMock(return_value=replacement))
    broken = Mock(side_effect=RuntimeError("missed wake"))
    monkeypatch.setattr(quota, "wake", broken)
    assert not asyncio.run(other.recover_outage_head(old))
    broken.assert_called_once()
    assert not gate._claim_outage_head(old, generation)
    new = _observe(gate)
    assert new.outage_route == replacement and new.delivery_id == old.delivery_id
    generation, _ = gate._outage_candidates(replacement)
    with engine.begin() as conn:
        store.mark_outage_route_waiting(conn, replacement)
    assert not gate._claim_outage_head(new, generation)
    assert _claim(gate, new)
