"""A quick answer can be stored before the record that the program took its message. It still stands below it."""

import asyncio
import sqlite3
import threading

import pytest
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from core.services.agent_steering import SteerOutcome, result as steer_result
from core.session_turns import DeliveryRequest, SessionTurnManager
from storage import messages_service
from tests.test_controller_loop_writers_perf import _context, _minimal_controller, _seed_session, isolated_loop_census  # noqa: F401

SID = "ses_quick"


@pytest.fixture
def started(isolated_loop_census, monkeypatch):  # noqa: F811
    tmp_path, engine = isolated_loop_census
    _seed_session(engine, SID, backend="claude", workdir=str(tmp_path))
    controller = _minimal_controller()
    manager = controller.session_turns = SessionTurnManager(controller, build_context=lambda sid: _context(sid, backend="claude"))

    async def not_run(*_args, **_kwargs):
        return None

    monkeypatch.setattr(manager, "_run", not_run)
    monkeypatch.setattr(manager, "NATIVE_START_RECORD_RETRY_DELAYS", (0.01,))
    manager._active_identity = lambda _backend, _sid, turn: (turn, f"native-{turn}")

    async def start():
        turn = str((await manager.deliver(DeliveryRequest(session_id=SID, priority="p1", content="the question"),
                                          context=_context(SID, backend="claude"))).turn_id)
        context = _context(SID, backend="claude")
        context.platform_specific["turn_token"] = turn
        return turn, manager.schedule_native_start(context, backend="claude", runtime_key="key", runtime_turn_id="runtime")

    def answer(words="the answer"):
        with engine.begin() as conn:
            messages_service.append(conn, scope_id=None, session_id=SID, platform="avibe", author="agent", message_type="result", text=words)

    def page():
        with engine.connect() as conn:
            return [row["text"] for row in messages_service.list_session_messages(conn, session_id=SID)["messages"]]

    return manager, engine, start, answer, page


def test_the_answer_comes_before_the_record(started, monkeypatch):
    manager, _engine, start, answer, page = started
    real, go = manager._commit_native_start_db, threading.Event()

    def late(**kwargs):
        assert go.wait(10)
        return real(**kwargs)

    monkeypatch.setattr(manager, "_commit_native_start_db", late)

    async def scene():
        _turn, record = await start()
        answer()
        go.set()
        await record

    asyncio.run(scene())
    assert page() == ["the question", "the answer"]


@pytest.mark.parametrize("taken", [True, False])
def test_the_end_records_what_the_start_could_not(started, monkeypatch, taken):
    """``taken`` False: the program never had it. The message goes back to wait, and has no time of this attempt."""
    manager, engine, start, answer, page = started

    def locked(**_kwargs):
        raise OperationalError("BEGIN IMMEDIATE", (), sqlite3.OperationalError("database is locked"))

    monkeypatch.setattr(manager, "_commit_native_start_db", locked)

    async def scene():
        turn, record = await start()
        await record
        assert turn in manager._handed_unrecorded
        if taken:
            answer()
            manager._observe_active_delivery_turn(SID)  # The program is seen at work on it: only this proves it.
        ended = manager._terminalize_durable_turn(
            turn, outcome="completed" if taken else "not_written", settled_by="terminal_result" if taken else "failed",
            evidence_kind="terminal_result" if taken else "definitive_prewrite_failure", evidence={}, resume_successors=False)
        assert ended["changed"] is True, ended

    asyncio.run(scene())
    assert manager._handed_unrecorded == {}
    with engine.connect() as conn:
        (delivery,) = conn.execute(text("SELECT state, materialized_at, message_id FROM message_deliveries")).all()
    if taken:
        assert page() == ["the question", "the answer"] and delivery.state == "accepted"
    else:
        assert page() == [] and tuple(delivery) == ("queued", None, None)


def test_the_recovery_records_what_the_start_could_not(started, monkeypatch):
    manager, _engine, start, answer, page = started
    real, busy = manager._commit_native_start_db, [True]

    def locked(**kwargs):
        if busy:
            raise OperationalError("BEGIN IMMEDIATE", (), sqlite3.OperationalError("database is locked"))
        return real(**kwargs)

    monkeypatch.setattr(manager, "_commit_native_start_db", locked)

    async def scene():
        _turn, record = await start()
        await record
        answer()
        busy.clear()
        await manager.recover_durable_delivery_state()

    asyncio.run(scene())
    assert page() == ["the question", "the answer"]


@pytest.mark.parametrize("way", ["late", "recovered"])
def test_a_message_taken_into_a_running_turn(started, monkeypatch, way):
    """Its receipt is recorded after the answer: a moment later, or by the recovery. All of it within one second."""
    manager, engine, start, answer, page = started
    finish = manager._finish_steer

    async def taken(_backend, _request):
        return steer_result(SteerOutcome.ACCEPTED)

    async def late(delivery_id, receipt, **kwargs):
        answer()
        if way == "recovered":
            manager._steer_is_live = lambda *_args: False
            return await finish(delivery_id, steer_result(SteerOutcome.UNKNOWN), **kwargs)
        return await finish(delivery_id, receipt, **kwargs)

    prepare = manager._steer_input_metadata

    async def prepared(rows):
        answer("said before he had it")  # Checking a sender's right, for one, can take a while.
        return await prepare(rows)

    monkeypatch.setattr(manager, "_attempt_steer", taken)
    monkeypatch.setattr(manager, "_finish_steer", late)
    if way == "late":
        monkeypatch.setattr(manager, "_steer_input_metadata", prepared)

    async def scene():
        _turn, record = await start()
        await record
        sent = await manager.deliver(DeliveryRequest(session_id=SID, priority="p1", content="one more thing"), context=_context(SID, backend="claude"))
        if way == "recovered":
            assert sent.state == "reconciling_steer" and page() == ["the question", "the answer"]
            with engine.connect() as conn:
                (attempt,) = conn.execute(text("SELECT current_attempt_id FROM message_deliveries WHERE id=:id"), {"id": sent.delivery_id}).one()
            await finish(sent.delivery_id, steer_result(SteerOutcome.ACCEPTED), context=None, expected_attempt_id=attempt)

    asyncio.run(scene())
    before = ["said before he had it"] if way == "late" else []
    assert page() == ["the question", *before, "one more thing", "the answer"]


def test_after_a_restart_the_question_still_stands_first(started, monkeypatch):
    """Its start was never recorded, a later message was taken in, and only then Avibe came back."""
    manager, _engine, start, _answer, page = started
    real, finish, busy = manager._commit_native_start_db, manager._finish_steer, [True]

    def locked(**kwargs):
        if busy:
            raise OperationalError("BEGIN IMMEDIATE", (), sqlite3.OperationalError("database is locked"))
        return real(**kwargs)

    async def taken(_backend, _request):
        return steer_result(SteerOutcome.ACCEPTED)

    async def cut(delivery_id, _receipt, **kwargs):
        return await finish(delivery_id, steer_result(SteerOutcome.UNKNOWN), **kwargs)

    monkeypatch.setattr(manager, "_commit_native_start_db", locked)
    monkeypatch.setattr(manager, "_attempt_steer", taken)
    monkeypatch.setattr(manager, "_finish_steer", cut)

    async def scene():
        _turn, record = await start()
        await record
        sent = await manager.deliver(DeliveryRequest(session_id=SID, priority="p1", content="one more thing"), context=_context(SID, backend="claude"))
        assert sent.state == "reconciling_steer"
        manager._handed_unrecorded.clear()  # The memory of the process that ended.
        busy.clear()
        monkeypatch.setattr(manager, "_finish_steer", finish)
        await manager.recover_durable_delivery_state()
        await finish(sent.delivery_id, steer_result(SteerOutcome.ACCEPTED), context=None)

    asyncio.run(scene())
    assert page() == ["the question", "one more thing"]
