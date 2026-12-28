"""Quota episode: one visible alert, not one per accepted trial."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from core import message_mirror, web_push_notifications as push
from core.backend_failure import emit_backend_failure
from core.bots import BotService
from core.handlers.model_hub.provenance import QuotaCutFacts
from core.agent_core.messages import TextBlock, UserMessage
from core.session_turns import DeliveryRequest, SessionTurnManager
from storage import topic_list_setting
from storage.agent_transcript import SQLiteTranscriptStore
from storage import message_deliveries as store, messages_service, quota_continuations as quota
from storage.agent_session_rows import is_bot_session
from storage.db import get_cached_sqlite_engine
from storage.importer import ensure_sqlite_state
from storage.models import agent_sessions, messages
from tests.test_harness_failure_visibility import _live_turn_dispatcher, _workbench_session
from tests.test_quota_continuation import _claim
from tests.test_session_delivery_fsm import _Controller, _context


def _manager(engine):
    controller, _, _ = _live_turn_dispatcher()
    controller.config.platform = "avibe"
    controller.config.language = "en"
    controller._session_id_from_context = _Controller._session_id_from_context
    controller.resolve_agent_for_context = lambda context: "vibey"
    controller._get_session_key = _Controller._get_session_key
    controller.agent_service.agents = {}
    controller.agent_service._turn_gates = {}
    controller.set_agent_status = lambda *args, **kwargs: None
    manager = SessionTurnManager(controller, build_context=_context)
    controller.session_turns = manager
    manager._engine = engine
    manager._run = AsyncMock()
    manager._active_identity = lambda backend, session, token: (token, "native-" + token)
    return manager


async def _accept(gate, sid, person=None, *, backend="vibey"):
    context = _context(sid)
    spec = context.platform_specific
    spec["agent_session_target"].update(agent_backend=backend, id=sid)
    spec["agent_backend"] = backend
    if person:
        request = DeliveryRequest(session_id=sid, priority="p3", content=person)
        turn = (await gate.deliver(request, context=context)).turn_id
    else:
        observations, _ = gate.scan_runtime_delivery_recovery(limit=50, occupied=frozenset())
        obs = next(row for row in observations if row.session_id == sid)
        turn = _claim(gate, obs)
        assert turn
        with gate._engine.connect() as conn:
            attempt = store.get_turn(conn, turn)["start_attempt_id"]
            row = store.get_delivery(conn, obs.delivery_id)
            if backend in ("claude", "codex"):
                gate._prepare_turn_dispatch(context, store.get_turn(conn, turn), [row])
                spec = context.platform_specific
            else:
                spec.update(store.scheduled_delivery_provenance(store.delivery_payload(row))["platform_specific"])
        assert gate._fence_outage_trial_native_start(turn, attempt)
    spec.update(turn_token=turn, agent_runtime_turn_token="rt-" + turn)
    await gate.schedule_native_start(context, backend=backend, runtime_key="base", runtime_turn_id="rt-" + turn)
    with gate._engine.connect() as conn:
        assert store.get_turn(conn, turn)["state"] == "active"
    return context, turn


async def _fail(gate, context, step, *, wrote=False):
    facts = QuotaCutFacts("quota_exhausted", "vibey", "fixture-model", "source", f"Fixture{step}", None, wrote, wrote)
    gate.controller.model_hub_turn_gateway = SimpleNamespace(correlation=SimpleNamespace(
        quota_cut_facts=lambda token, backend: facts if token == context.platform_specific["turn_token"] else None,
    ))
    await emit_backend_failure(gate.controller, context, "vibey", "quota failure")
    for _ in range(150):
        with gate._engine.connect() as conn:
            turn = store.get_turn(conn, context.platform_specific["turn_token"])
            if turn["state"] == "terminal":
                return
        await asyncio.sleep(0.01)
    pytest.fail("failure did not settle")


@pytest.fixture
def episode(monkeypatch, tmp_path):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / "instance"))
    ensure_sqlite_state()
    engine = get_cached_sqlite_engine()
    assert engine.url.database and engine.url.database != ":memory:"
    with BotService() as service:
        service.ensure_main_bot()
    _workbench_session("ses_project", project="proj_quota")
    with engine.begin() as conn:
        assert is_bot_session(conn, "ses_main") and not is_bot_session(conn, "ses_project")
        conn.execute(agent_sessions.update().where(agent_sessions.c.id.in_(("ses_main", "ses_project")))
                     .values(agent_backend="vibey", model="fixture-model"))
    asks = []
    monkeypatch.setattr(push, "_send_to_enabled_subscriptions", asks.append)
    return engine, asks


@pytest.mark.asyncio
@pytest.mark.parametrize("sid", ["ses_main", "ses_project"])
async def test_five_trials_share_one_alert_and_show_only_real_progress(episode, sid):
    engine, asks = episode
    gate = _manager(engine)
    counts, anchors, unread = [], [], []
    for step in range(6):
        if step == 2:
            with engine.begin() as conn:
                messages_service.mark_session_read(conn, sid)
            engine.dispose()
            gate = _manager(engine)
        context, turn = await _accept(gate, sid, "go" if not step else None)
        if step == 3:
            message_mirror.persist_agent_message(context, "output", "progress", metadata={"turn_id": turn})
            with engine.begin() as conn:
                assert store.record_turn_reply(conn, turn, "progress")
        await _fail(gate, context, step, wrote=step == 3)
        with engine.connect() as conn:
            owner = quota.pending(conn, sid)
            assert owner and owner["state"] == "queued"
            rows = messages_service.list_session_messages(conn, session_id=sid, limit=100,
                                                           types=messages_service.TRANSCRIPT_TYPES)["messages"]
            waiting, = [row for row in rows if row["content"].get("quota_continuation")]
            current = waiting["content"]["quota_continuation"]
            assert (current["id"], current["cut_turn_id"], current["source"]) == (owner["id"], turn, f"Fixture{step}")
            anchors.append(waiting["id"])
            unread.append(messages_service.session_unread_summary(conn, sid)["unread_count"])
            assert messages_service.unread_counts_by_session(conn).get(sid, 0) == unread[-1]
            saved = conn.execute(select(messages.c.type, messages.c.content_text).where(messages.c.session_id == sid)).all()
            counts.append((sum(r.type == "notify" for r in saved), sum(r.content_text == "Continued by itself" for r in saved)))
    assert counts == [(1, 0)] * 3 + [(2, 1)] * 3
    assert anchors == [anchors[0]] * 3 + [anchors[3]] * 3 and anchors[0] != anchors[3]
    assert [row["type"] for row in rows] == ["user", "notify", "harness", "output", "notify"]
    assert [row["message_id"] for row in asks] == [anchors[0]]
    assert unread == ([1, 1] if sid == "ses_main" else [0, 0]) + [0] * 4


@pytest.mark.parametrize("finish", ["completed", "stop", "ordinary"])
async def test_mid_answer_plain_display_does_not_rewrite_the_model_input(episode, finish):
    from tests.backend_failure_retry_helpers import reserve_failure_retry
    from tests.test_quota_episode_recovery import _consume

    engine, asks = episode
    gate, sid = _manager(engine), "ses_project"
    context, turn = await _accept(gate, sid, "original question")
    transcript = await _consume(engine, sid, turn)
    if finish == "ordinary":
        await emit_backend_failure(gate.controller, context, "vibey", "ordinary failure")
    else:
        await _fail(gate, context, 0, wrote=True)
    with engine.connect() as conn:
        saved = conn.execute(select(messages.c.id, messages.c.content_text, messages.c.content_json,
                                    messages.c.metadata_json).where(messages.c.session_id == sid,
                                                                    messages.c.type == "notify")).one()
    if finish == "completed":
        _, trial = await _accept(gate, sid)
        await _consume(engine, sid, trial)
        assert gate._terminalize_durable_turn(trial, "completed", settled_by="result", evidence_kind="terminal_result")["changed"]
    elif finish == "stop":
        assert (await gate.cancel(sid, person_stop=True))["ok"]
    plain = "Fixture0 quota used up."
    expected = saved.content_text if finish == "ordinary" else plain
    assert saved.content_text != plain
    with engine.connect() as conn:
        row = messages_service.get_message(conn, saved.id, include_local_error_detail=True)
        assert row["text"] == row["content"]["text"] == expected
        assert "quota_continuation" not in row["content"]
        assert messages_service.find_in_session(conn, session_id=sid, query=expected)["total"] == 1
        assert messages_service.get_inbox_session(conn, sid)["preview_text"] == expected
        assert conn.execute(select(messages.c.id, messages.c.content_text, messages.c.content_json,
                                   messages.c.metadata_json).where(messages.c.id == saved.id)).one() == saved
    assert [p["message_id"] for p in asks] == [saved.id]
    inputs = [entry.message.content[0].text for entry in (await transcript.load_for_run(sid)).entries if entry.kind == "input"]
    assert inputs[0] == "original question" and all(plain not in value and saved.content_text not in value for value in inputs)
    if finish == "stop":
        with engine.begin() as conn:
            fact = reserve_failure_retry(conn, row)["dispatch_text"]
            assert " ".join(saved.content_text.split()).rstrip(".。 ")[:100] in fact and plain not in fact


@pytest.mark.asyncio
@pytest.mark.parametrize("stop_wait", [False, True])
async def test_person_gets_a_visible_answer_but_only_normal_completion_rearms(episode, stop_wait):
    engine, asks = episode
    gate = _manager(engine)
    sid = "ses_main"
    for step in range(2):
        context, _ = await _accept(gate, sid, f"question {step}")
        await _fail(gate, context, step)
        with engine.begin() as conn:
            rows = messages_service.list_session_messages(conn, session_id=sid, types=messages_service.TRANSCRIPT_TYPES)["messages"]
            assert [row["type"] for row in rows] == ["user", "notify"] * (step + 1)
            assert [r["id"] for r in rows if r["content"].get("quota_continuation")] == [rows[-1]["id"]]
            assert messages_service.session_unread_summary(conn, sid)["unread_count"] == 1 - step
            messages_service.mark_session_read(conn, sid)
        if stop_wait and not step:
            assert (await gate.cancel(sid, person_stop=True))["ok"]
            with engine.connect() as conn:
                assert not quota.pending(conn, sid)
                ending = messages_service.get_message(conn, rows[-1]["id"])
                assert ending["type"] == "notify" and "quota_continuation" not in ending["content"]
            assert len(asks) == 1
    assert len(asks) == 1
    # Success on a replacement model belongs to this Session, not the old route.
    with engine.begin() as conn:
        conn.execute(agent_sessions.update().where(agent_sessions.c.id == sid).values(model="replacement"))
    _, turn = await _accept(gate, sid, "try again")
    assert gate._terminalize_durable_turn(turn, "completed", settled_by="result", evidence_kind="terminal_result")["changed"]
    gate = _manager(engine)
    context, _ = await _accept(gate, sid, "new work")
    await _fail(gate, context, 3)
    assert len(asks) == 2
    with engine.connect() as conn:
        assert messages_service.session_unread_summary(conn, sid)["unread_count"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["stage", "_read", "_save", "_progress"])
async def test_uncertain_recut_keeps_ordinary_notice_and_push(episode, monkeypatch, fault):
    from storage import quota_episode

    engine, asks = episode
    gate = _manager(engine)
    sid = "ses_project"
    context, _ = await _accept(gate, sid, "go")
    await _fail(gate, context, 0)
    context, _ = await _accept(gate, sid)
    hit = []

    def broken(*args, **kwargs):
        hit.append(True)
        raise RuntimeError("broken receipt")

    monkeypatch.setattr(quota_episode, fault, broken)
    await _fail(gate, context, 1)
    assert hit and len(asks) == 2
    with engine.connect() as conn:
        assert quota.pending(conn, sid)
        assert [messages_service.get_message(conn, row["message_id"])["type"] for row in asks] == ["notify", "notify"]


@pytest.mark.asyncio
@pytest.mark.parametrize("retirement", ["archive", "reset"])
async def test_retiring_the_conversation_clears_the_action_and_receipt(episode, retirement):
    engine, asks = episode
    sid = "ses_main" if retirement == "reset" else "ses_project"
    gate = _manager(engine)
    context, _ = await _accept(gate, sid, "go")
    await _fail(gate, context, 0)
    if retirement == "reset":
        _, other = await _accept(gate, sid, "other question")
        gate._terminalize_durable_turn(other, "failed", settled_by="result", evidence_kind="terminal_result",
                                       evidence={"output_provenance": {"error_kind": "network"}})
        with engine.connect() as conn:
            assert "quota_continuation" in messages_service.get_message(conn, asks[0]["message_id"])["content"]
        result = await SQLiteTranscriptStore(engine).reset_conversation(sid, notice="reset")
        assert result["ok"]
    else:
        with engine.begin() as conn:
            store.retire_for_archive(conn, sid)
    with engine.connect() as conn:
        assert not quota.pending(conn, sid)
        assert "quota_continuation" not in messages_service.get_message(conn, asks[0]["message_id"])["content"]
    context, _ = await _accept(gate, sid, "another question")
    await _fail(gate, context, 1)
    assert len(asks) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("sid", ["ses_main", "ses_project"])
async def test_suppressed_task_failure_supplies_only_a_waiting_bot_ending(episode, sid):
    engine, asks = episode
    gate = _manager(engine)
    context, _ = await _accept(gate, sid, "task")
    context.platform_specific.update(task_trigger_kind="scheduled", task_execution_id="held-run")
    await _fail(gate, context, 0)
    with engine.connect() as conn:
        assert quota.pending(conn, sid)
        assert messages_service.session_unread_summary(conn, sid)["unread_count"] == int(sid == "ses_main")
        notices = list(conn.scalars(select(messages.c.id).where(messages.c.session_id == sid, messages.c.type == "notify")))
        assert notices == [p["message_id"] for p in asks]
        assert len(notices) == int(sid == "ses_main")


@pytest.mark.asyncio
async def test_settlement_before_mirror_joins_the_same_receipt(episode):
    from tests.test_quota_continuation import _evidence

    engine, asks = episode
    sid = "ses_main"
    gate = _manager(engine)
    for step in range(2):
        context, tid = await _accept(gate, sid, None if step else "question")
        result = gate._terminalize_durable_turn(tid, "failed", settled_by="result", evidence_kind="terminal_result",
                                                 evidence=_evidence(backend="vibey"))
        assert result["quota_owner"]
        assert await message_mirror.persist_agent_message_async(
            context, "notify", "ordinary failure", metadata={"event": "backend_failure", "turn_id": tid,
                                                             "failure_id": f"turn:{tid}"}, stage_quota=True,
        )
        with engine.connect() as conn:
            rows = messages_service.list_session_messages(conn, session_id=sid, types=messages_service.TRANSCRIPT_TYPES)["messages"]
            assert [r["type"] for r in rows] == ["user", "notify"]
            assert rows[-1]["content"]["quota_continuation"]["cut_turn_id"] == tid
            assert messages_service.session_unread_summary(conn, sid)["unread_count"] == 1
    assert [p["message_id"] for p in asks] == [rows[-1]["id"]]


@pytest.mark.asyncio
@pytest.mark.parametrize("failed_after", [None, 0, 1])
async def test_empty_attempts_keep_the_work_before_a_failed_question(episode, failed_after):
    from tests.test_quota_episode_recovery import _consume

    engine, _ = episode
    gate = _manager(engine)
    sid = "ses_project"
    context, tid = await _accept(gate, sid, "write the report")
    await _consume(engine, sid, tid)
    await _fail(gate, context, 0, wrote=True)
    questions = ["write the report"]
    for step in range(3):
        if step == failed_after:
            questions.append("what time is it?")
            _, tid = await _accept(gate, sid, questions[-1])
            await _consume(engine, sid, tid)
            gate._terminalize_durable_turn(tid, "failed", settled_by="result", evidence_kind="terminal_result",
                                           evidence={"output_provenance": {"error_kind": "network"}})
        gate = _manager(engine)
        context, tid = await _accept(gate, sid)
        transcript = await _consume(engine, sid, tid)
        loaded = await transcript.load_for_run(sid)
        inputs = [entry.message.content[0].text for entry in loaded.entries if entry.kind == "input"]
        assert inputs[:-1] == questions
        note = inputs[-1]
        position = "earlier" if len(questions) == 2 else "last"
        assert note.startswith(f"Your {position} Turn was cut at ")
        assert "the quota of Fixture0 ran out" in note
        assert "Before the cut it may have begun to write." in note
        await _fail(gate, context, step + 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["question", "twice", "empty_trial", "begun", "new_work", "answered", "answered_retry", "asked_again"])
async def test_joined_question_and_work_after_a_quota_cut(episode, case):
    from tests.test_quota_episode_recovery import _consume

    engine, _ = episode
    sid = "ses_project"
    gate = _manager(engine)
    questions = ["write the report", "how far?"]
    if case == "twice":
        questions.append("what remains?")
    for step, question in enumerate(questions):
        context, tid = await _accept(gate, sid, question)
        await _consume(engine, sid, tid)
        if step and case == "begun":
            with engine.begin() as conn:
                assert store.record_turn_reply(conn, tid, "let me look")
        await _fail(gate, context, step, wrote=not step or case == "begun")
    if case in ("answered", "answered_retry", "asked_again"):
        questions.append("how far?")
        _, tid = await _accept(gate, sid, questions[-1])
        await _consume(engine, sid, tid)
        gate._terminalize_durable_turn(tid, "completed", settled_by="result", evidence_kind="terminal_result",
                                       evidence={"result_text": "Halfway through the report."})
        if case == "asked_again":
            questions.append("which section?")
            context, tid = await _accept(gate, sid, questions[-1])
            await _consume(engine, sid, tid)
            await _fail(gate, context, 2)
    if case in ("empty_trial", "new_work", "answered_retry"):
        context, tid = await _accept(gate, sid)
        await _consume(engine, sid, tid)
        if case == "new_work":
            with engine.begin() as conn:
                assert store.record_turn_reply(conn, tid, "drafted a section")
        await _fail(gate, context, 3, wrote=case == "new_work")
    _, tid = await _accept(_manager(engine), sid)
    transcript = await _consume(engine, sid, tid)
    inputs = [r.message.content[0].text for r in (await transcript.load_for_run(sid)).entries if r.kind == "input"]
    assert inputs[:-1] == questions
    note = inputs[-1]
    if case == "new_work":
        assert note.startswith("Your last Turn was cut at ") and "Fixture3" in note
        assert "Before the cut it had written output." in note
    else:
        assert note.startswith("Your earlier Turn was cut at ") and "Fixture0" in note
    if case in ("new_work", "answered", "answered_retry"):
        assert "If that work is done by now, output only `<silent>reason</silent>`.\nThe route" in note
        assert "not answered yet" not in note
    else:
        assert "Messages that came after it were cut too and are not answered yet.\nThe route" in note
        assert "<silent>" not in note


@pytest.mark.asyncio
@pytest.mark.parametrize('marked', [False, True])
@pytest.mark.parametrize('joined', [False, True])
async def test_partner_quota_note_uses_the_claim_policy(episode, marked, joined):
    from storage import turn_speech

    engine, _ = episode
    sid = 'ses_main'
    gate = _manager(engine)
    for step in range(1 + joined):
        context, _ = await _accept(gate, sid, 'work' if not step else 'later')
        await _fail(gate, context, step, wrote=not step)
    with engine.begin() as conn:
        topic_list_setting.update_settings(conn, {'enabled': marked})
    _, trial = await _accept(gate, sid)
    with engine.connect() as conn:
        note = store.get_turn(conn, trial)['dispatch_text']
        assert turn_speech.marked(conn, trial) is marked
    expected = ('If that work is done by now, send nothing.' if marked else
                'Messages that came after it were cut too and are not answered yet.' if joined else
                'If that work is done by now, output only `<silent>reason</silent>`.')
    assert f'Before the cut it may have begun to write. {expected}\nThe route' in note


@pytest.mark.asyncio
async def test_quiet_completion_after_another_answer_consumes_the_wait_without_a_label(episode, tmp_path):
    from core.agent_core.ai.provider import Done
    from modules.agents.base import AgentRequest
    from tests.agent_core.fakes import assistant
    from tests.test_vibey_agent import _Harness, _context as vibey_context

    engine, pushes = episode
    sid = "ses_main"
    gate = _manager(engine)
    context, _ = await _accept(gate, sid, "work")
    await _fail(gate, context, 0)
    _, other = await _accept(gate, sid, "progress?")
    gate._terminalize_durable_turn(other, "completed", settled_by="result", evidence_kind="terminal_result")
    with engine.connect() as conn:
        original = messages_service.get_message(conn, pushes[0]["message_id"])
        assert "quota_continuation" in original["content"] and "retry_done" not in original["content"]
    observations, _ = gate.scan_runtime_delivery_recovery(limit=50, occupied=frozenset())
    trial = _claim(gate, next(row for row in observations if row.session_id == sid))
    with engine.connect() as conn:
        turn = store.get_turn(conn, trial)
    assert gate._fence_outage_trial_native_start(trial, turn["start_attempt_id"])
    body = turn["dispatch_text"]
    context = vibey_context("avibe", sid, turn_id=trial, delivery_id=turn["initial_delivery_id"])
    context.platform_specific.update(task_trigger_kind="quota_continuation")
    request = AgentRequest(context, body, body, str(tmp_path), sid, sid, f"avibe::{sid}", vibe_agent_model="test-model")
    h = _Harness(engine, tmp_path, "avibe", [[Done(assistant("<silent>done</silent>"))]], session_id=sid)
    h.controller.session_turns = gate
    await h.agent.handle_message(request)
    await gate._join_session_terminal(sid)
    assert len(h.provider.requests) == 1
    assert body.startswith("Your earlier Turn was cut at ")
    assert any(body in block.text for block in h.provider.requests[0].messages[-1].content if isinstance(block, TextBlock))
    assert "If that work is done by now, output only `<silent>reason</silent>`." in body
    with engine.connect() as conn:
        assert store.get_turn(conn, trial)["terminal_outcome"] == "completed"
        assert not quota.pending(conn, sid)
        assert "quota_continuation" not in messages_service.get_message(conn, original["id"])["content"]
        rows = messages_service.list_session_messages(conn, session_id=sid, types=messages_service.TRANSCRIPT_TYPES)["messages"]
        assert [row["type"] for row in rows] == ["user", "notify", "user"]
    assert len(pushes) == 1


@pytest.mark.asyncio
async def test_vibey_reloads_only_newest_continuation_without_rewriting_inputs(episode):
    engine, _ = episode
    sid = "ses_main"
    gate = _manager(engine)
    for step in range(6):
        context, tid = await _accept(gate, sid, "real request" if not step else None)
        with engine.connect() as conn:
            turn = store.get_turn(conn, tid)
            body = turn["dispatch_text"]
        transcript = SQLiteTranscriptStore(engine)
        await transcript.consume_input(sid, turn["initial_delivery_id"], UserMessage((TextBlock(body),)))
        loaded = await transcript.load_for_run(sid)
        active = [entry.message.content[0].text for entry in loaded.entries if entry.kind == "input"]
        assert active == (["real request", body] if step else ["real request"])
        if step:
            assert f"Fixture{3 if step > 3 else 0}" in body
        await _fail(gate, context, step, wrote=step == 3)
    with engine.connect() as conn:
        assert len(conn.execute(select(messages.c.id).where(messages.c.session_id == sid,
                                                          messages.c.context_seq.is_not(None))).all()) == 6
