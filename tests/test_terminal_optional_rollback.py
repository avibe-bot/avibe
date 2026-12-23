"""A failed optional savepoint must never acknowledge an outer write SQLite lost."""

import asyncio

import pytest
from sqlalchemy import event
from sqlalchemy.exc import DBAPIError

from core import inbox_events, web_push_notifications
from core.session_turns import DeliveryRequest
from storage import harness_delivery, message_deliveries as store, person_stop, quota_callers, quota_continuations as quota
from storage.background_turn_runs import run_update_event_transaction
from storage.models import agent_runs, session_turns, state_meta
from tests.backend_failure_retry_helpers import seed_failed_notice
from tests.test_delegation_safety_net import _send, harness  # noqa: F401
from tests.test_person_stop import _stop
from tests.test_quota_continuation import SID, _evidence
from tests.test_session_delivery_fsm import _activate, _context, _fsm_schema_template, managers  # noqa: F401


def _fault(conn, target, action):
    conn.exec_driver_sql(f"CREATE TRIGGER break_optional BEFORE {target} BEGIN SELECT RAISE({action}, 'fixture'); END")


@pytest.mark.parametrize("step", ["reserve", "stop"])
@pytest.mark.parametrize("action", ["ROLLBACK", "ABORT"])
def test_optional_work_cannot_commit_a_phantom_ending(managers, step, action, monkeypatch, caplog):
    gate, _, engine, other, _ = managers
    tid, _ = asyncio.run(_activate(gate))
    assert engine.url.database == other.url.database and engine.url.database != ":memory:"
    if step == "stop":
        with engine.begin() as conn:
            conn.execute(session_turns.update().where(session_turns.c.id == tid).values(
                control_state="waiting_terminal", control_mode="stop_only", control_receipt_outcome="accepted",
                control_receipt_json='{"origin":"person_stop"}',
            ))
        target = "INSERT ON state_meta WHEN NEW.key LIKE 'pending_stop:%'"
        warning = "Stop projection failed"
        outcome, settled_by, evidence = "canceled", "stopped", {}
    else:
        target = "INSERT ON message_deliveries WHEN NEW.id GLOB '~quota_*'"
        warning = "Quota continuation reservation failed"
        outcome, settled_by, evidence = "failed", "result", _evidence()
    with engine.begin() as conn:
        _fault(conn, target, action)
    # A swallowed ROLLBACK can leave a later write committed *alone*.
    terminalize = store.terminalize_turn

    def with_tail(conn, *args, **kwargs):
        result = terminalize(conn, *args, **kwargs)
        conn.execute(state_meta.insert().values(key="after_terminal", value_json="{}", updated_at=store.turn_now_iso()))
        return result

    monkeypatch.setattr(store, "terminalize_turn", with_tail)
    published, requests = [], []
    monkeypatch.setattr(inbox_events.bus, "publish", lambda name, row: published.append(name))
    monkeypatch.setattr(web_push_notifications, "_send_to_enabled_subscriptions", requests.append)
    caplog.clear()

    def settle():
        return gate._terminalize_durable_turn(tid, outcome, settled_by=settled_by,
                                               evidence_kind="terminal_result", evidence=evidence)

    raised = False
    try:
        result = settle()
    except DBAPIError:
        if action != "ROLLBACK":
            raise
        raised = True
    else:
        if action == "ABORT":
            assert result["changed"]
            assert caplog.text.count(warning) == 1
    with other.connect() as conn:
        turn = store.get_turn(conn, tid)
        tail = conn.exec_driver_sql("SELECT count(*) FROM state_meta WHERE key='after_terminal'").scalar()
        assert quota.pending(conn, SID) is None
        if action == "ROLLBACK":
            assert (raised, turn["state"], turn["terminal_outcome"], tail) == (True, "active", None, 0)
            assert not published and not requests
        else:
            assert (turn["state"], turn["terminal_outcome"], tail) == ("terminal", outcome, 1)


@pytest.mark.parametrize("action", ["ROLLBACK", "ABORT"])
async def test_stop_cleanup_cannot_acknowledge_a_lost_native_receipt(managers, action, caplog):
    gate, restarted, engine, other, _ = managers
    previous, _ = await _activate(gate)
    with engine.begin() as conn:
        _stop(conn, previous)
    tid = (await restarted.deliver(DeliveryRequest(SID, "p3", "Next"), context=_context())).turn_id
    assert person_stop.native_context(engine, SID, tid, "codex")
    with engine.begin() as conn:
        before = store.get_turn(conn, tid)
        _fault(conn, "DELETE ON state_meta WHEN OLD.key LIKE 'pending_stop:%'", action)

    def accept():
        with engine.begin() as conn:
            assert store.bind_native_start(conn, tid, expected_version=before["version"], runtime_key=tid,
                                           runtime_turn_id=tid, native_turn_id=tid)
            return store.materialize_start_acceptance(conn, turn_id=tid, evidence={})

    if action == "ROLLBACK":
        with pytest.raises(DBAPIError):
            accept()
    else:
        assert accept()
        assert caplog.text.count("Could not clear Stop context") == 1
    with other.connect() as conn:
        turn = store.get_turn(conn, tid)
        row = store.get_delivery(conn, before["initial_delivery_id"])
        if action == "ROLLBACK":
            assert turn == before and row["state"] == "claimed"
        else:
            assert turn["state"] == "active" and row["state"] == "accepted"


@pytest.mark.parametrize("action", ["ROLLBACK", "ABORT"])
def test_closure_cannot_fail_a_run_without_retiring_its_delivery(harness, action, caplog):
    engine = harness.engine
    run = _send(harness)
    with engine.begin() as conn:
        row = store.insert_delivery(
            conn, delivery_id="queued-run", session_id="sesB", priority="p3", state="queued",
            dispatch_text=run.prompt, snapshot=store.message_snapshot(
                scope_id=None, session_id="sesB", platform="avibe", author="harness", source="harness",
                message_type="harness", text=run.prompt,
            ),
        )
        conn.execute(agent_runs.update().where(agent_runs.c.id == run.id).values(delivery_id=row["id"]))
        seed_failed_notice(conn, session_id="sesB", backend="vibey", evidence=_evidence(backend="vibey"))
        wait = quota.pending(conn, "sesB")
        assert wait
        _fault(conn, "UPDATE OF delivery_history_json ON message_deliveries WHEN OLD.id GLOB '~quota_*'", action)
    before = harness.requests.get_run(run.id)

    def retire():
        with run_update_event_transaction(engine) as conn:
            harness_delivery._retire(conn, row, [run.id], harness_delivery.TASK_NOT_STARTED)

    if action == "ROLLBACK":
        with pytest.raises(DBAPIError):
            retire()
        assert harness.requests.get_run(run.id) == before
    else:
        retire()
        assert caplog.text.count("Quota closure recording failed") == 1
        assert harness.requests.get_run(run.id)["status"] == "failed"
    with engine.connect() as conn:
        assert store.get_delivery(conn, row["id"])["state"] == ("queued" if action == "ROLLBACK" else "retired")
        assert quota.pending(conn, "sesB") == wait


@pytest.mark.parametrize("cleanup_fails", [False, True])
def test_failed_release_never_commits_the_optional_writes(managers, cleanup_fails, caplog):
    gate, _, engine, other, _ = managers
    tid, _ = asyncio.run(_activate(gate))
    opened = []

    def fail(conn, cursor, statement, *args):
        # The reservation can contain smaller optional steps. Fault only its
        # outer RELEASE, after its Delivery and history have been written.
        if statement.startswith("SAVEPOINT ") and not opened:
            opened.append(statement.split()[-1])
        if not opened or not statement.endswith(opened[0]):
            return
        if statement.startswith("RELEASE ") and len(opened) == 1:
            opened.append("failed")
            raise RuntimeError("release failed")
        if cleanup_fails and statement.startswith("ROLLBACK TO "):
            raise RuntimeError("rollback failed")

    event.listen(engine, "before_cursor_execute", fail)
    try:
        def settle():
            return gate._terminalize_durable_turn(tid, "failed", settled_by="result",
                                                   evidence_kind="terminal_result", evidence=_evidence())

        if cleanup_fails:
            with pytest.raises(RuntimeError, match="rollback failed"):
                settle()
        else:
            assert settle()["changed"]
            assert caplog.text.count("Quota continuation reservation failed") == 1
    finally:
        event.remove(engine, "before_cursor_execute", fail)
    with other.connect() as conn:
        assert store.get_turn(conn, tid)["state"] == ("active" if cleanup_fails else "terminal")
        assert quota.pending(conn, SID) is None


@pytest.mark.parametrize("step", ["late_input", "deferred_stop"])
@pytest.mark.parametrize("action", ["ROLLBACK", "ABORT"])
def test_optional_projections_must_not_commit_the_tail_alone(managers, action, step, monkeypatch, caplog):
    _, _, engine, other, _ = managers
    key = f"pending_stop:{SID}"
    with engine.begin() as conn:
        conn.execute(state_meta.insert().values(key=key, value_json='{"backend":"vibey","turn_id":"old"}',
                                                updated_at=store.turn_now_iso()))
        _fault(conn, "INSERT ON state_meta WHEN NEW.key='fault'", action)

    def fault(conn, *args):
        conn.execute(state_meta.insert().values(key="fault", value_json="{}", updated_at=store.turn_now_iso()))

    if step == "deferred_stop":
        monkeypatch.setattr(person_stop, "_source", fault)
        warning = "Could not project pending Stop"

        def write():
            person_stop.finish_vibey(engine, SID, starting=True)
    else:
        monkeypatch.setattr(quota_callers, "candidates", fault)
        warning = "Quota late transfer failed"

        def write():
            with engine.begin() as conn:
                conn.execute(state_meta.update().where(state_meta.c.key == key).values(updated_at="writing"))
                assert not quota_callers.join_late(conn, {}, {}, {"turn_id": "late"})
                person_stop.clear(conn, SID)

    if action == "ROLLBACK":
        with pytest.raises(DBAPIError):
            write()
    else:
        write()
        assert caplog.text.count(warning) == 1
    with other.connect() as conn:
        assert bool(conn.exec_driver_sql("SELECT 1 FROM state_meta WHERE key=?", (key,)).scalar()) == (action == "ROLLBACK")
