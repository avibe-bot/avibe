"""MESSAGE-DELIVERY-030: a surviving Claude writer still owns the accepted Turn.

Final-recovery cases assume the writer has exited. A service loss can instead leave
it alive through another restart; reading its last line must not release the queue.
"""
import asyncio
import json

from types import SimpleNamespace

import pytest

from core import process_isolation
from core.controller import Controller
from core.process_isolation import PROCESS_IDENTITY_ENV, fingerprint_process_marker
from storage import message_deliveries as store
from tests.test_backend_failure_retry import _accepted_turn, _notices
from tests.test_native_restart_codex import _immediate
from tests.test_native_restart_final import claude_history
from tests.test_ui_session_stream import isolated_state  # noqa: F401
from vibe.ui_server import _session_runtime_projection


@pytest.mark.parametrize("token,mark,state", [("same", "m", "alive"), ("other", "m", "gone"),
                                               (None, "m", "unknown"), ("same", "changed", "unknown")])
def test_writer_birth_and_marker_are_independent(monkeypatch, token, mark, state):
    """The registry alone cannot distinguish reuse from a temporarily unreadable birth."""
    from vibe import runtime

    proc = SimpleNamespace(status=lambda: "running", create_time=lambda: 15.0, environ=lambda: {PROCESS_IDENTITY_ENV: mark})
    monkeypatch.setattr(process_isolation.psutil, "Process", lambda pid: proc)
    monkeypatch.setattr(runtime, "process_start_token", lambda pid: token)
    owner = dict(pid=88, birth="same", create_time=14.0, worker_fingerprint=fingerprint_process_marker("m"))
    assert process_isolation.writer_state(owner) == state
    assert process_isolation.writer_state(dict(owner, birth=None)) == "unknown"


@pytest.mark.parametrize("unreadable", [False, True])
def test_wait_survives_second_loss_before_taking_final(isolated_state, tmp_path, monkeypatch, unreadable):
    """An unreadable writer must not release queued or reserved words, even beside a clean final."""
    cut = _accepted_turn(tmp_path, backend="claude")
    sid, tid, manager = cut.session_id, cut.turn_id, cut.manager
    claude_history(monkeypatch, tmp_path, cut.engine, sid, tid)
    manager.controller._session_id_from_context = Controller._session_id_from_context
    manager._active_identity = lambda *_: None
    manager._transport_can_deliver = lambda _: True
    updates = []
    monkeypatch.setattr(manager, "_publish_queue_update", updates.append)
    with cut.engine.begin() as conn:
        turn = store.get_turn(conn, tid)
        receipt = json.loads(turn["start_receipt_json"])
        receipt["run_route"]["thread_id"] = manager._native_thread(conn, sid, "claude")
        receipt["run_route"]["claude_writer"] = {"pid": 88, "birth": "boot:88"}
        assert store.cas_turn(conn, tid, expected_version=turn["version"], expected_states=("active",),
                              values={"start_receipt_json": json.dumps(receipt)})

    state = "alive"
    monkeypatch.setattr(process_isolation, "writer_state", lambda owner: state)

    async def restart():
        await manager.recover_durable_delivery_state(service_restart=True)
        return await manager.turn_state_async(sid)

    first = asyncio.run(restart())
    assert first["in_flight"] and first["leftover_since"]
    assert _session_runtime_projection(first)["leftover_since"] == first["leftover_since"]
    assert "leftover_since" not in _session_runtime_projection(first, shared_bot=True)
    assert updates == [sid]
    assert asyncio.run(restart())["leftover_since"] == first["leftover_since"]
    assert updates == [sid] and not cut.starts and not _notices(cut.engine, sid)
    state = "unknown" if unreadable else "gone"
    if unreadable:
        _immediate(cut)
    last = asyncio.run(restart())
    assert not last["in_flight"] and "leftover_since" not in _session_runtime_projection(last)
    with cut.engine.connect() as conn:
        assert store.get_turn(conn, tid)["terminal_outcome"] == ("failed" if unreadable else "completed")
        if unreadable:
            assert store.words_of_his(conn, "word") == "unsent"
            assert store.last_history_event(store.get_delivery(conn, "word"))["outcome"] == store.START_UNCONFIRMED
    assert not cut.starts and bool(_notices(cut.engine, sid)) == unreadable
