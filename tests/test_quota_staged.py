"""Exercise staged failures at the actual terminal and recovery boundaries."""

import asyncio
import json

import pytest
from sqlalchemy import select

from core import inbox_events, message_mirror
from core.runtime_recovery import SessionDeliveryRecoveryHandler
from storage import message_deliveries as store, messages_service, quota_continuations as quota
from storage.models import messages, session_turns, state_meta
from tests.test_quota_continuation import _evidence
from tests.test_quota_episode import _accept, _fail, _manager, episode  # noqa: F401
from tests.test_quota_episode_recovery import _consume, _notices

SID = "ses_project"


async def _stage(context, tid, text="ordinary failure"):
    row = await message_mirror.persist_agent_message_async(
        context, "notify", text, metadata={"event": "backend_failure", "turn_id": tid, "failure_id": f"turn:{tid}"},
        stage_quota=True,
    )
    assert row and row.get("quota_staged")
    return row["id"]


def _end(gate, tid, outcome="failed", **kwargs):
    return gate._terminalize_durable_turn(tid, outcome, settled_by="result", evidence_kind="terminal_result", **kwargs)


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["raise", "busy", "crash"])
async def test_staged_failure_is_never_left_hidden(episode, monkeypatch, fault):
    engine, asks = episode
    gate = _manager(engine)
    context, tid = await _accept(gate, SID, "start")
    mid = await _stage(context, tid)
    assert not asks and not _notices(engine, SID)
    if fault != "crash":
        monkeypatch.setattr(gate, "TERMINAL_WRITE_RETRY_SECONDS", 0.04)
        with engine.connect() as blocker:
            if fault == "busy":
                blocker.exec_driver_sql("BEGIN IMMEDIATE")
            else:
                blocker.exec_driver_sql("CREATE TRIGGER reject BEFORE UPDATE ON session_turns "
                                        "WHEN NEW.state='terminal' BEGIN SELECT RAISE(ABORT, 'failed end'); END")
                blocker.commit()
            result = await gate._schedule_delivered_terminal_off_loop(
                session_id=SID, turn_id=tid, outcome="failed", settled_by="result",
                evidence=_evidence(backend="vibey"), fallback_agent_status=None,
            )
            assert result.get("defer_queue_resume")
        if fault == "raise":
            assert _notices(engine, SID) == [mid] and len(asks) == 1
    if fault in ("crash", "busy"):
        engine.dispose()
        gate = _manager(engine)
        recovery = SessionDeliveryRecoveryHandler(gate)
        with engine.begin() as conn:
            conn.execute(state_meta.update().where(state_meta.c.key == f"quota_due:{tid}").values(updated_at="2000-01-01T00:00:00Z"))
        for _ in range(2):
            await asyncio.to_thread(recovery.scan, limit=10, occupied=frozenset())
    visible, = _notices(engine, SID)
    assert [p["message_id"] for p in asks] == [visible]
    with engine.connect() as conn:
        assert messages_service.get_message(conn, visible)["text"] == "ordinary failure"
        assert store.get_turn(conn, tid)["state"] == "active"
    if fault == "busy":
        assert _end(gate, tid, evidence=_evidence(backend="vibey"))["changed"]
        assert len(asks) == 1 and _notices(engine, SID) == [mid]


@pytest.mark.asyncio
@pytest.mark.parametrize("late", [False, True])
async def test_recovery_after_terminal_commit_retries_only_unacknowledged_push(episode, monkeypatch, late):
    from storage import quota_episode

    engine, asks = episode
    gate = _manager(engine)
    context, tid = await _accept(gate, SID, "start")
    with monkeypatch.context() as patch:
        patch.setattr(quota_episode, "publish", lambda *args: None)
        if late:
            assert _end(gate, tid, evidence=_evidence(backend="vibey"))["changed"]
            await _stage(context, tid)
        else:
            await _fail(gate, context, 0)
    assert not asks
    engine.dispose()
    with engine.begin() as conn:
        conn.execute(state_meta.update().where(state_meta.c.key == f"quota_due:{tid}").values(updated_at="2000-01-01T00:00:00Z"))
    recovery = SessionDeliveryRecoveryHandler(_manager(engine))
    for _ in range(2):
        await asyncio.to_thread(recovery.scan, limit=10, occupied=frozenset())
    assert [p["message_id"] for p in asks] == _notices(engine, SID) and len(asks) == 1
    with engine.connect() as conn:
        assert not conn.scalar(select(state_meta.c.key).where(state_meta.c.key == f"quota_due:{tid}"))


@pytest.mark.asyncio
@pytest.mark.parametrize("recut", [False, True])
async def test_resumed_turn_does_not_publish_a_stale_attempt(episode, recut):
    engine, asks = episode
    context, tid = await _accept(_manager(engine), SID, "start")
    await _stage(context, tid, "stale")
    engine.dispose()
    gate = _manager(engine)
    if recut:
        await _fail(gate, context, 1)
    else:
        assert _end(gate, tid, "completed")["changed"]
    assert len(asks) == len(_notices(engine, SID)) == int(recut)
    assert all("stale" not in p["body"] for p in asks)


@pytest.mark.asyncio
@pytest.mark.parametrize("check", ["activity", "projection"])
async def test_running_trial_does_not_move_or_revert_the_anchor(episode, monkeypatch, check):
    engine, asks = episode
    gate = _manager(engine)
    context, _ = await _accept(gate, SID, "start")
    await _fail(gate, context, 0)
    mid = asks[0]["message_id"]
    with engine.connect() as conn:
        original = messages_service.get_inbox_session(conn, SID)
    events = []
    monkeypatch.setattr(inbox_events.bus, "publish", lambda name, row: events.append((name, row)))
    context, _ = await _accept(gate, SID)
    with engine.connect() as conn:
        running = messages_service.get_inbox_session(conn, SID)
        row = messages_service.get_message(conn, mid)
        assert "quota_continuation" not in row["content"]
        if check == "projection":
            assert row["text"] == original["preview_text"] == running["preview_text"]
            assert messages_service.find_in_session(conn, session_id=SID, query="continues by itself")["total"] == 1
            updates = [r["text"] for name, r in events if name == "message.updated" and r["id"] == mid]
            assert updates and set(updates) == {row["text"]}
    await _fail(gate, context, 1)
    with engine.connect() as conn:
        after = messages_service.get_inbox_session(conn, SID)
        assert after["last_activity_at"] == running["last_activity_at"] == original["last_activity_at"]
        assert messages_service.get_message(conn, mid)["content"]["quota_continuation"]


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["failed", "stopped", "recut_twice"])
async def test_progress_marks_one_trial_regardless_of_ending(episode, ending):
    engine, _ = episode
    gate = _manager(engine)
    context, _ = await _accept(gate, SID, "start")
    await _fail(gate, context, 0)
    for i in range(1, 3 if ending == "recut_twice" else 2):
        context, tid = await _accept(gate, SID)
        with engine.begin() as conn:
            assert store.record_turn_reply(conn, tid, "progress")
        if ending == "recut_twice":
            await _fail(gate, context, i, wrote=True)
        else:
            assert gate._terminalize_durable_turn(tid, "failed", settled_by="stopped" if ending == "stopped" else "result",
                                                  evidence_kind="terminal_result")["changed"]
    with engine.connect() as conn:
        assert len(list(conn.scalars(select(messages.c.id).where(messages.c.session_id == SID,
                                                                  messages.c.content_text == "Continued by itself")))) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["missing_anchor", "unknown_output", "unresolved_steer"])
async def test_quiet_requires_a_real_anchor_and_proven_empty_attempt(episode, monkeypatch, case):
    engine, asks = episode
    gate = _manager(engine)
    context, _ = await _accept(gate, SID, "start")
    await _fail(gate, context, 0)
    context, tid = await _accept(gate, SID)
    if case == "missing_anchor":
        with engine.begin() as conn:
            conn.execute(messages.delete().where(messages.c.id == asks[0]["message_id"]))
    if case == "unresolved_steer":
        monkeypatch.setattr(store, "turn_has_unresolved_steer", lambda conn, turn: turn == tid)
    mid = await _stage(context, tid)
    evidence = _evidence(backend="vibey")
    if case == "unknown_output":
        evidence["quota_cut"].pop("model_output_possible")
    assert _end(gate, tid, evidence=evidence)["quota_owner"]
    assert mid in _notices(engine, SID)
    assert len(asks) == 1 + int(case == "missing_anchor")
    if case == "unknown_output":
        with engine.connect() as conn:
            owner = quota.pending(conn, SID)
            assert owner and quota.latest_cut_turn_id(owner) == tid
            assert "model_output_possible" not in quota.current_cut(conn, owner)
        _, retry = await _accept(_manager(engine), SID)
        with engine.connect() as conn:
            turn = store.get_turn(conn, retry)
            assert turn["initial_delivery_id"] == owner["id"]
            assert "Before the cut it may have begun to write." in turn["dispatch_text"]


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", ["quota_delivery_id", "cause"])
async def test_unproven_cut_cannot_mask_context(episode, missing):
    engine, _ = episode
    gate = _manager(engine)
    context, _ = await _accept(gate, SID, "start")
    await _fail(gate, context, 0)
    context, tid = await _accept(gate, SID)
    transcript = await _consume(engine, SID, tid)
    await _fail(gate, context, 1)
    with engine.begin() as conn:
        assert quota.pending(conn, SID)
        evidence = json.loads(store.get_turn(conn, tid)["terminal_evidence_json"])
        evidence["ending"].pop(missing)
        conn.execute(session_turns.update().where(session_turns.c.id == tid).values(terminal_evidence_json=json.dumps(evidence)))
    assert any(r.kind == "input" and "Fixture0" in str(r.message) for r in (await transcript.load_for_run(SID)).entries)
