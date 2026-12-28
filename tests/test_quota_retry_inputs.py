"""A report can be answered without answering the person who joined it, and vice versa."""

import asyncio

import pytest
from sqlalchemy import event

from core.backend_failure_retry import RetryUnavailable, work_finished_since
from core.session_turns import DeliveryRequest
from storage import message_deliveries as store, messages_service
from tests.backend_failure_retry_helpers import reserve_failure_retry, seed_failed_notice
from tests.test_quota_continuation import SID, _evidence
from tests.test_quota_retry_completion import _accept, _trial
from tests.test_session_delivery_fsm import _activate, _context, _fsm_schema_template, managers  # noqa: F401
from tests.test_turn_input_handoff import _complete_started, _end, _merge, _notice, _start_next


def _start_report(gate, engine):
    tid = asyncio.run(gate.deliver(DeliveryRequest(session_id=SID, priority="p3", content="report", source="harness",
                                                   author="harness", message_type="harness"), context=_context())).turn_id
    with engine.begin() as conn:
        _accept(conn, tid)
    return tid


@pytest.mark.parametrize("first", ["person", "report", "report_only"])
@pytest.mark.parametrize("path", ["carry", "quota", "carry_then_quota"])
def test_finished_work_requires_every_accepted_input(managers, first, path):
    gate, _, engine, _, _ = managers
    if first == "person":
        tid, _ = asyncio.run(_activate(gate))
        _merge(gate, "report")
    else:
        tid = _start_report(gate, engine)
        if first == "report":
            _merge(gate, "my question", harness=False)
    with engine.begin() as conn:
        notice = _notice(conn, tid)
        if path != "quota":
            _end(conn, tid, kind="network", notice=False)
            carried = _start_next(conn)
            assert store.get_turn(conn, carried)["dispatch_text"] == "report"
            if path == "carry":
                _complete_started(conn, carried)
            else:
                tid = carried
        if path != "carry":
            store.terminalize_turn(conn, tid, outcome="failed", settled_by="result", evidence_kind="terminal_result",
                                   evidence=_evidence())
    if path != "carry":
        _trial(gate, engine, "completed")
    with engine.begin() as conn:
        if path == "quota" or first == "report_only":
            with pytest.raises(RetryUnavailable, match="retry_stale"):
                reserve_failure_retry(conn, notice)
        else:
            assert reserve_failure_retry(conn, notice)["id"]


def test_carried_completion_does_not_answer_an_unwritten_input(managers):
    gate, _, engine, _, _ = managers
    report = _start_report(gate, engine)
    with engine.begin() as conn:
        _end(conn, report, kind="network")
        notice, turn, inputs = seed_failed_notice(conn, session_id=SID, not_written=True)
        carried, = [r for r in store.list_queued(conn, SID) if store.turn_carry(store.get_delivery(conn, r["id"]))]
        store.claim_start_batch(conn, turn_id="carried", session_id=SID, backend="codex",
                                deliveries=[store.get_delivery(conn, carried["id"])], dispatch_text="report")
        _accept(conn, "carried")
        _complete_started(conn, "carried")
        assert not work_finished_since(conn, turn)
        assert reserve_failure_retry(conn, notice)["id"] == inputs[0]["id"]


def test_completed_wait_does_not_count_an_independently_carried_late_report(managers, monkeypatch):
    from storage import quota_callers

    gate, _, engine, _, _ = managers
    tid, _ = asyncio.run(_activate(gate))
    with engine.begin() as conn:
        notice = _notice(conn, tid)
        report = store.insert_delivery(conn, delivery_id="late", session_id=SID, priority="p1", state="queued",
                                       dispatch_text="report", snapshot=store.message_snapshot(
                                           scope_id=None, session_id=SID, platform="avibe", author="harness",
                                           source="harness", message_type="harness", text="report"))
        assert store.open_steer_attempt(conn, "late", expected_version=report["version"], turn_id=tid,
                                        attempt_id="late_receipt", expected_native_turn_id=store.get_turn(conn, tid)["native_turn_id"])
        store.terminalize_turn(conn, tid, outcome="failed", settled_by="result", evidence_kind="terminal_result",
                               evidence=_evidence())
        monkeypatch.setattr(quota_callers, "join_late", lambda *_: False)
        accepted = store.materialize_acceptance(conn, delivery_id="late", expected_attempt_id="late_receipt",
                                                turn_id=tid, evidence={})
        assert accepted["state"] == "accepted" and store.get_delivery(conn, "late~carry")["state"] == "queued"
    _trial(gate, engine, "completed")
    with engine.begin() as conn:
        assert not work_finished_since(conn, store.get_turn(conn, tid))
        # This Codex press must defer to the queued carry, not reject the work as finished.
        with pytest.raises(RetryUnavailable, match="retry_pending_input"):
            reserve_failure_retry(conn, notice)


def test_newer_person_input_skips_the_completion_query_on_read_and_press(managers, monkeypatch):
    gate, _, engine, _, _ = managers
    with engine.begin() as conn:
        notice, _, _ = seed_failed_notice(conn, session_id=SID, evidence=_evidence())
    _trial(gate, engine, "completed")
    later, _ = asyncio.run(_activate(gate))
    with engine.begin() as conn:
        _complete_started(conn, later)
        monkeypatch.setattr("core.backend_failure_retry.work_finished_since", lambda *_: pytest.fail("unneeded query"))
        assert "retry_done" not in messages_service.get_message(conn, notice["id"])["content"]
        with pytest.raises(RetryUnavailable, match="retry_stale"):
            reserve_failure_retry(conn, notice)


def test_workspace_retry_read_fault_only_removes_the_offer(managers):
    from core.backend_failure_retry import workspace_notice_retry_available
    from storage.agent_session_rows import resolve_workspace_notice_session

    _, _, engine, _, _ = managers
    with engine.begin() as conn:
        original, turn, _ = seed_failed_notice(conn, session_id=SID)
        workspace = resolve_workspace_notice_session(conn)
        row = messages_service.append(conn, session_id=workspace, scope_id=None, platform="avibe", author="agent",
                                      source="agent", message_type="notify", text="failure", metadata={
                                          "event": "backend_failure", "failure_id": original["metadata"]["failure_id"],
                                      })
        assert row["content"]["failure_source"] == {"session_id": SID, "retry": True}
        reached = []

        @event.listens_for(conn, "before_cursor_execute")
        def fail(conn, cursor, statement, *args):
            if "later.rowid > source.rowid" in statement:
                reached.append(True)
                raise RuntimeError("read failed")

        assert not workspace_notice_retry_available(conn, row, SID, turn["id"])
        assert messages_service.get_message(conn, row["id"])["content"]["failure_source"] == {"session_id": SID, "retry": False}
        assert len(reached) == 2
