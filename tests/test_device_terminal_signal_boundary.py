"""Prove the existing terminal transaction's optional notification seam.

The owner callbacks are observers here; the separate managed transport tests
must prove actual connection-epoch evidence and audio selection.
"""
import asyncio

import pytest

from core.session_turns import SessionTurnManager, _RuntimeStartOwner
from storage import message_deliveries as deliveries
from tests.test_device_session_receipts import receipt_owner  # noqa: F401


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["completed", "rollback", "before_failure", "after_failure", "failed"])
async def test_live_signal_can_only_follow_actual_terminal_commit(receipt_owner, monkeypatch, path):
    h = receipt_owner
    rid = await h.reserve()
    h.complete(rid, "A result.", outcome=None)
    with h.engine.connect() as conn:
        tid = deliveries.get_delivery(conn, h.states[rid]["delivery_id"])["turn_id"]
    manager = SessionTurnManager(h.controller)
    manager._engine = h.engine
    events = []
    token = object()

    def state():
        # Separate connection observes only committed state. These reads are
        # test instrumentation, never work performed by the production hook.
        with h.engine.connect() as conn:
            return deliveries.get_turn(conn, tid)["state"]

    def before(session_id):
        assert session_id == "ses_main"
        assert state() != "terminal"
        events.append("before")
        if path == "before_failure":
            raise RuntimeError("fixture observation failed")
        return token

    def after(observed, completed):
        assert observed is token and completed == tid
        assert state() == "terminal"
        events.append("after")
        if path == "after_failure":
            raise RuntimeError("fixture signal failed")

    monkeypatch.setattr(h.owner, "before_terminal", before)
    monkeypatch.setattr(h.owner, "after_terminal", after)
    if path == "rollback":
        actual = manager._write_terminal_snapshot

        def abort(*args, **kwargs):
            assert actual(*args, **kwargs)["changed"]
            raise RuntimeError("fixture rollback after terminal write")

        monkeypatch.setattr(manager, "_write_terminal_snapshot", abort)

    def terminal():
        return manager._run_terminalize_transaction(
            turn_id=tid, outcome="failed" if path == "failed" else "completed", settled_by="terminal_result",
            evidence_kind="terminal_result", evidence=None, expected_start_attempt_id=None,
            replay_unknown_start=False, abandon_unaccepted_start=False, forced_retire_ids=set(),
            retire_unwritten_attempt_outcome="invalid_input", resume_successors=False,
            start_owner=_RuntimeStartOwner("ses_main", "vibey", "fixture", None, admitted=False),
            try_write_lock=False, accepted_steers=None,
        )

    if path == "rollback":
        with pytest.raises(RuntimeError, match="fixture rollback"):
            await asyncio.to_thread(terminal)
        assert events == ["before"] and state() != "terminal"
    else:
        assert (await asyncio.to_thread(terminal)).result["changed"]
        assert state() == "terminal"
        assert events == ([] if path == "failed" else ["before"] if path == "before_failure" else ["before", "after"])
        # Another reconciliation of the same terminal Turn is not a new
        # completion. It must not generate a second signal.
        prior = list(events)
        assert not (await asyncio.to_thread(terminal)).result["changed"]
        assert events == prior
