"""A message sent while a program's own sign-in cools waits, is told once, and starts by itself."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import select, update

from config.v2_config import ModelHubSourceStateConfig
from core.backend_failure_retry import notice_retryable
from core.message_output import terminal_turn_output
from core.native_dispatch_phase import DISPATCH_PHASE_PREWRITE, mark_backend_dispatch_attempted, prewrite_failure_evidence, set_dispatch_phase
from modules.agents import model_hub
from modules.agents.base import AgentRequest
from modules.agents.model_hub import ModelHubRuntimeRouter
from core.scheduled_tasks import TaskExecutionStore
from storage.models import agent_runs, agent_sessions
from storage.rooms import TOPIC_INPUT
from tests.codex_generation_support import acquire_returning, codex_agent_shell
from tests.test_model_hub_l3 import _canonicalize_fixed_test_routes, _service, _source
from tests.test_model_hub_needs_person_launch import _Chat, _needs
from tests.test_partner_topic_talk import local_owner, send
from tests.test_rooms import page
from tests.test_delegation_safety_net import _accept
from tests.test_scheduled_tasks import _callback_service
from tests.test_vibey_agent import SESSION, _insert_session, engine, session  # noqa: F401
from vibe import internal_client


@pytest.fixture
def cooling_chat(engine, session, tmp_path):  # noqa: F811
    own = _source("src_native001", "Own sign-in", channel="native_cli")
    refused = _needs(_source("src_needsyou1", "Work account"), "oauth_expired")
    service = _service(tmp_path, sources=[own, refused])
    model = _canonicalize_fixed_test_routes(service)["codex"]
    chat = _Chat(engine, tmp_path, service)
    service.now = lambda: datetime.now(timezone.utc)
    controller = chat.controller
    controller.resolve_agent_for_context = lambda _context: "codex"
    controller.model_hub_runtime = ModelHubRuntimeRouter(
        service=service, turn_gateway=chat.gateway, native_cli_ready=lambda _backend: True)
    controller.scheduled_task_service = SimpleNamespace(_failure_notice_route=lambda _session: ("codex", model))
    with engine.begin() as conn:
        conn.execute(update(agent_sessions).where(agent_sessions.c.id == SESSION).values(agent_backend="codex", model=model))

    def cool(seconds=0.4):
        until = (service.now() + timedelta(seconds=seconds)).isoformat().replace("+00:00", "Z")
        config = service.store.load()
        config.sources[0].state = ModelHubSourceStateConfig(
            status="cooldown", retry_at=until, detail_key="models.source.cooldown.server_error")
        service.store.save(config)

    chat.cool, chat.ran = cool, []
    agent = codex_agent_shell()
    agent.controller = controller
    agent._acquire_generation = acquire_returning(agent, *[SimpleNamespace(stop=AsyncMock()) for _ in range(12)], session="thread-1")
    agent._session_mgr = SimpleNamespace(
        set_session_key=Mock(), set_cwd=Mock(), get_cwd=Mock(return_value=None), get_thread_id=Mock(return_value="thread-1"), set_thread_id=Mock())
    agent._turn_registry = SimpleNamespace(**{name: Mock(return_value=None) for name in (
        "remember_request", "get_active_turn", "get_pending_turn_start", "clear_pending_turn_start", "begin_turn_start")})
    agent._event_handler = SimpleNamespace(_release_stream_turn=lambda context: controller.mark_turn_complete(context))
    agent.ensure_agent_session_id = agent.bind_agent_session_id = Mock(return_value=SESSION)
    agent._bind_runtime_agent_session_id = Mock()
    agent._move_session_to = agent._delete_ack = agent._remove_ack_reaction = AsyncMock()
    agent._refresh_thread_developer_instructions_if_needed = AsyncMock()

    async def start_turn(_transport, request, thread_id, *, developer_instructions=None):
        chat.ran.append(request.message)
        mark_backend_dispatch_attempted(request.context)
        agent._mark_runtime_turn_started(request.context)
        await controller.emit_agent_message(request.context, "result", "answer", output=terminal_turn_output())
        return thread_id

    agent._start_turn = start_turn
    controller.agent_service.register(agent)

    async def handle(context, body, *, lifecycle_snapshot=None):
        chat.starts.append(body)
        set_dispatch_phase(context, DISPATCH_PHASE_PREWRITE)
        await controller.agent_service.handle_message("codex", AgentRequest(
            context=context, message=body, user_message=body, working_path=str(tmp_path), base_session_id=SESSION,
            composite_session_id=SESSION, session_key=f"avibe::{SESSION}", vibe_agent_model=model))

    controller.message_handler = SimpleNamespace(handle_user_message=handle, handle_scheduled_message=handle)
    return chat


def _shown(chat):
    """What the page reads of the running Turn."""
    return [(wait["phase"], wait["attempt_count"]) for wait in chat.turns.turn_state(SESSION).get("model_recovery", [])]


async def _until(ready):
    for _ in range(500):
        if ready():
            return
        await asyncio.sleep(0.01)
    pytest.fail("it never came")


@pytest.mark.usefixtures("the_old_way")
def test_messages_sent_while_the_own_sign_in_cools_wait_in_order_and_start_by_themselves(cooling_chat, monkeypatch):
    """MH-OWN-SIGN-IN-COOLING-001."""
    chat, state = cooling_chat, {}
    chat.cool()

    async def scenario():
        first = asyncio.create_task(chat.say("first"))
        await _until(lambda: _shown(chat))
        assert _shown(chat) == [("waiting", 1)] and not chat.ran
        state.update(chat.turns.turn_state(SESSION))
        (wait,) = state["model_recovery"]
        # The page shows a wait only between these two (ui/src/lib/modelHubRecovery.ts).
        assert datetime.fromisoformat(wait["started_at"]) <= datetime.fromisoformat(wait["window_end"])
        # It holds no runtime: he can sign in again meanwhile, and a restart of the backend does not wait for it.
        assert not chat.controller.agent_service.runtime_turn_tokens_for_backend("codex")
        await chat.say("second")
        await first
        assert not _shown(chat) and not chat.controller.model_hub_runtime.own_sign_in_waits
        await chat.gateway.close()

    asyncio.run(scenario())
    # Shown while it lasts, and nothing stays behind in the chat.
    assert (chat.ran, chat.answers(), chat.notices(), chat.held()) == (["first", "second"], ["answer"] * 2, [], [])
    # What the running service said then reaches the page, by both ways it asks.
    monkeypatch.setattr(internal_client, "turn_state", AsyncMock(return_value={"status_code": 200, "body": state}))
    owner = local_owner()
    drawn = [{**state["model_recovery"][0], "source_id": None, "reason": None}]
    assert page(owner, SESSION, "turn-state")["model_recovery"] == drawn
    assert page(owner, SESSION, "bootstrap")["turn_state"]["model_recovery"] == drawn


@pytest.mark.usefixtures("the_old_way")
def test_after_three_rounds_it_is_told_once_and_the_chat_is_free(cooling_chat, monkeypatch):
    chat, rounds = cooling_chat, []
    monkeypatch.setattr(internal_client, "dispatch_async", AsyncMock(return_value={"status_code": 202, "body": {"ok": True}}))
    owner = local_owner()

    async def scenario():
        chat.cool()
        waits = chat.controller.model_hub_runtime.own_sign_in_waits
        settled = asyncio.create_task(chat.settled())
        while not settled.done():
            # Another chat tries the same sign-in first each time, and it cools again.
            for wait in list(waits.values()):
                if wait["next_eligible_at"] not in rounds:
                    rounds.append(wait["next_eligible_at"])
                if (datetime.fromisoformat(wait["next_eligible_at"]) - chat.service.now()).total_seconds() < 0.1:
                    chat.cool()
            await asyncio.sleep(0.01)
        await settled

    send(owner, SESSION, "first", key="first")
    asyncio.run(scenario())
    assert len(rounds) == 3 and not chat.ran and not chat.held()
    (notice,) = chat.notices()
    assert "Own sign-in" in notice["content_text"]
    # The row offers to send it again. A Retry on the notice would have no input to take.
    assert not notice_retryable({**notice, "metadata": json.loads(notice["metadata_json"])})
    assert [(row["text"], row["unsent"]) for row in page(owner, SESSION, "queue")["queued"]] == [("first", True)]
    chat.cool(0)
    send(owner, SESSION, "second", key="second")

    async def rest():
        await chat.settled()
        await chat.gateway.close()

    asyncio.run(rest())
    assert (chat.ran, chat.answers(), len(chat.notices())) == (["second"], ["answer"], 1)


def test_his_stop_ends_the_wait_at_once(cooling_chat):
    chat = cooling_chat
    chat.cool(60)
    # Slack and Discord draw the wait in the Turn's status bubble, which begins with the wait and goes with it.
    bubble = chat.controller.message_dispatcher = SimpleNamespace(
        begin_status_bubble=AsyncMock(), finish_prewrite_stop_surfaces=AsyncMock(), status_key_for_context=lambda _context: "key")

    async def scenario():
        saying = asyncio.create_task(chat.say("first"))
        await _until(lambda: _shown(chat) and bubble.begin_status_bubble.await_count)
        # Its heartbeat runs on: it asks whether this is still the current Turn.
        assert chat.controller.agent_service.emit_matches_runtime_turn(bubble.begin_status_bubble.await_args.args[0])
        bubble.finish_prewrite_stop_surfaces.assert_not_awaited()
        await chat.turns.cancel(SESSION, person_stop=True)
        await saying
        bubble.finish_prewrite_stop_surfaces.assert_awaited_once()
        assert not _shown(chat) and not chat.turns.in_flight
        chat.cool(0)
        await chat.say("second")
        await chat.gateway.close()

    asyncio.run(asyncio.wait_for(scenario(), 20))
    assert (chat.ran, chat.notices(), chat.held()) == (["second"], [], [])


def test_a_source_that_comes_back_meanwhile_is_used_at_once(cooling_chat, monkeypatch):
    chat = cooling_chat
    monkeypatch.setattr(model_hub, "_OWN_SIGN_IN_RECHECK_SECONDS", 0.05)
    chat.cool(60)

    async def scenario():
        saying = asyncio.create_task(chat.say("first"))
        await _until(lambda: _shown(chat))
        config = chat.service.store.load()
        config.sources[1].state = ModelHubSourceStateConfig(status="standby")
        chat.service.store.save(config)
        await saying
        await chat.gateway.close()

    asyncio.run(asyncio.wait_for(scenario(), 20))
    assert (chat.ran, chat.notices()) == (["first"], [])


def test_a_letter_fails_once_for_its_sender_after_the_last_round(cooling_chat, engine, tmp_path, monkeypatch):  # noqa: F811
    chat = cooling_chat
    monkeypatch.setattr(model_hub, "_OWN_SIGN_IN_ROUNDS", 0)
    chat.cool(60)
    requests = TaskExecutionStore()
    with engine.begin() as conn:
        _insert_session(conn, "ses_sender", None)
    run = requests.enqueue_agent_run(
        session_id=SESSION, session_policy="existing", message="work", agent_backend="codex", source_kind="agent",
        source_actor="ses_sender", callback_session_id="ses_sender", metadata={"callback_mode": "failure"})
    _accept(SimpleNamespace(engine=engine), run, queue_only=True)

    async def scenario():
        await chat.settled()
        await chat.gateway.close()

    asyncio.run(scenario())
    chat.turns._reconcile_terminal_agent_runs()
    lane = _callback_service(tmp_path=tmp_path, request_store=requests)
    for _ in range(2):
        asyncio.run(lane._drain_callbacks())
    with engine.connect() as conn:
        told = list(conn.execute(select(agent_runs.c.prompt).where(agent_runs.c.session_id == "ses_sender")).scalars())
    assert (chat.starts, chat.held(), requests.get_run(run.id)["status"], len(told)) == (["work"], [], "failed", 1)


def test_in_a_topic_it_is_given_back_the_way_a_topic_tells_it(cooling_chat, monkeypatch):
    """A topic shows no failure of a Turn: the main chat says so, for an input that asks for a person's retry."""
    chat = cooling_chat
    monkeypatch.setattr(model_hub, "_OWN_SIGN_IN_ROUNDS", 0)
    chat.cool(60)
    context = SimpleNamespace(platform_specific={"delivery_id": f"{TOPIC_INPUT}1", "turn_token": "turn-1"})
    set_dispatch_phase(context, DISPATCH_PHASE_PREWRITE)
    _backend, model = chat.controller.scheduled_task_service._failure_notice_route(SESSION)

    async def scenario():
        await model_hub.wait_for_own_sign_in(chat.controller, "codex", AgentRequest(
            context=context, message="", user_message="", working_path="", base_session_id=SESSION,
            composite_session_id=SESSION, session_key="", vibe_agent_model=model))
        await chat.gateway.close()

    asyncio.run(scenario())
    evidence = prewrite_failure_evidence(context)
    assert evidence["requires_explicit_retry"] is True and "retire_input" not in evidence


@pytest.mark.parametrize("case", ["another Turn runs", "the backend is gone after the wait"])
def test_the_early_bubble_never_touches_a_running_turn_and_never_stays_behind(cooling_chat, monkeypatch, case):
    chat = cooling_chat
    service = chat.controller.agent_service
    bubble = chat.controller.message_dispatcher = SimpleNamespace(
        begin_status_bubble=AsyncMock(), finish_prewrite_stop_surfaces=AsyncMock(), status_key_for_context=lambda _context: "key")
    chat.cool(0.3)
    _backend, model = chat.controller.scheduled_task_service._failure_notice_route(SESSION)
    context = chat.context()
    context.platform_specific["turn_token"] = "turn-1"
    request = AgentRequest(
        context=context, message="", user_message="", working_path="", base_session_id=SESSION,
        composite_session_id=SESSION, session_key="", vibe_agent_model=model)

    async def scenario():
        if case == "another Turn runs":
            gate = service._get_turn_gate(service._runtime_turn_key(service.get("codex"), request))
            await gate.lock.acquire()
            turn = asyncio.create_task(service.handle_message("codex", request))
            await _until(lambda: chat.controller.model_hub_runtime.own_sign_in_waits)
            turn.cancel()
            await asyncio.gather(turn, return_exceptions=True)
            bubble.begin_status_bubble.assert_not_awaited()
            bubble.finish_prewrite_stop_surfaces.assert_not_awaited()
        else:
            monkeypatch.setattr(service, "wait_backend_ready", AsyncMock(side_effect=KeyError("codex")))
            with pytest.raises(KeyError):
                await service.handle_message("codex", request)
            bubble.begin_status_bubble.assert_awaited_once()
            bubble.finish_prewrite_stop_surfaces.assert_awaited_once_with(context, consolidated_key="key")
        await chat.gateway.close()

    asyncio.run(scenario())
