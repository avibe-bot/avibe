"""A Codex chat goes on with another provider in a copy of its thread. If Codex refuses, nothing is held or lost.

The Turn owner, delivery recovery, the Codex adapter, the Session store and the page's queue are real. The app-server
is a double that keeps threads by provider, as measured from Codex 0.169.0 and 0.180.0.
"""

from __future__ import annotations

import asyncio
import json
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import select, update

from config import paths
from core.backend_failure_retry import notice_retryable
from core.message_output import terminal_turn_output
from core.native_dispatch_phase import DISPATCH_PHASE_PREWRITE, mark_backend_dispatch_attempted, set_dispatch_phase
from core.scheduled_tasks import TaskExecutionStore
from modules.agents.base import AgentRequest
from modules.agents.codex.agent import CODEX_PROMPT_STRATEGY_METADATA_KEY
from modules.agents.codex.transport import CodexRPCError
from storage.models import agent_runs, agent_sessions
from storage.sessions_service import SQLiteSessionsService
from tests.codex_generation_support import acquire_returning, codex_agent_shell
from tests.test_delegation_safety_net import _accept
from tests.test_model_hub_needs_person_launch import _Chat
from tests.test_model_hub_vibey_consumer import _vibey_service
from tests.test_partner_topic_talk import local_owner, send
from tests.test_rooms import page
from tests.test_scheduled_tasks import _callback_service
from tests.test_vibey_agent import SESSION, _insert_session, engine, session  # noqa: F401
from vibe import internal_client

HUB, OWN = "avibe_model_hub", "openai"
REFUSED = "thread cannot be forked"
MISSING_DIRECTORY = "failed to load configuration: No such file or directory (os error 2)"
MARKER = {"thread_id": "thread-0", "strategy": "fallback", "sha256": "ab" * 32}
BOTH_WAYS = pytest.mark.parametrize("began_on, now_on", [(OWN, HUB), (HUB, OWN)], ids=["to-hub", "back"])


class _Registry:
    def __getattr__(self, _name):
        return Mock(return_value=None)


@pytest.fixture
def codex_chat(engine, session, tmp_path):  # noqa: F811
    def build(*, began_on, now_on, refusals=()):
        chat = _Chat(engine, tmp_path, _vibey_service(tmp_path, []))
        controller = chat.controller
        controller.resolve_agent_for_context = lambda _context: "codex"
        controller.model_hub_runtime = None
        with engine.begin() as conn:
            conn.execute(update(agent_sessions).where(agent_sessions.c.id == SESSION).values(
                agent_backend="codex", native_session_id="thread-0"))
        store = SQLiteSessionsService(paths.get_sqlite_state_path())
        assert store.set_agent_session_runtime_marker(
            SESSION, backend="codex", native_session_id="thread-0", key=CODEX_PROMPT_STRATEGY_METADATA_KEY, value=MARKER)

        def bound():
            with engine.connect() as conn:
                return conn.scalar(select(agent_sessions.c.native_session_id).where(agent_sessions.c.id == SESSION))

        def replace(sid, **ids):
            assert threading.current_thread() is not threading.main_thread(), "a write that blocks every chat"
            return store.replace_agent_session_native(session_id=sid, **ids)

        agent = codex_agent_shell()
        agent.controller = controller
        agent.sessions = SimpleNamespace(
            get_agent_session_id=lambda *_args: bound(),
            replace_agent_session_native=replace,
            get_agent_session_runtime_marker=store.get_agent_session_runtime_marker,
            set_agent_session_runtime_marker=store.set_agent_session_runtime_marker,
        )
        chat.now_on, chat.threads, chat.forks, chat.bound = now_on, {"thread-0": began_on}, [], bound
        chat.refusals, chat.turns_on, chat.lost = list(refusals), [], []
        chat.unopened, chat.path, chat.refuses, chat.unarchived = None, str(tmp_path), {}, 0

        async def app_server(method, params):
            if method in chat.refuses:
                raise chat.refuses[method]
            if method == "config/read":
                return {"config": {"model_provider": None if chat.now_on == OWN else chat.now_on}}
            thread = params["threadId"]
            if method == "thread/read":
                return {"thread": {"id": thread, "modelProvider": chat.threads[thread], "path": chat.path}}
            if method == "thread/unarchive":
                chat.unopened, chat.unarchived = None, chat.unarchived + 1
                return {"thread": {"id": thread}}
            if method == "thread/resume":
                if chat.unopened is not None:
                    raise chat.unopened
                assert params.get("modelProvider", chat.threads[thread]) == chat.threads[thread], "Codex refuses this"
                return {"thread": {"id": thread}}
            assert method == "thread/fork" and params["model"] == "gpt-6.2-sol"
            chat.forks.append(params)
            if chat.refusals:
                raise CodexRPCError({"code": -32600, "message": chat.refusals.pop(0)})
            copy = f"thread-{len(chat.threads)}"
            chat.threads[copy] = params["modelProvider"]
            return {"thread": {"id": copy}}

        async def start_turn(_transport, request, thread_id, *, developer_instructions=None):
            chat.turns_on.append(thread_id)
            if chat.lost:
                raise ConnectionError(chat.lost.pop())
            mark_backend_dispatch_attempted(request.context)
            agent._mark_runtime_turn_started(request.context)
            await controller.emit_agent_message(request.context, "result", "answer", output=terminal_turn_output())
            return thread_id

        transports = [SimpleNamespace(send_request=app_server, stop=AsyncMock()) for _ in range(12)]
        agent._acquire_generation = acquire_returning(agent, *transports, session=None)
        agent._turn_registry, agent._start_turn = _Registry(), start_turn
        agent._session_mgr = SimpleNamespace(
            set_session_key=Mock(), set_cwd=Mock(), get_thread_id=Mock(return_value=None), set_thread_id=Mock())
        agent._event_handler = SimpleNamespace(_release_stream_turn=lambda context: controller.mark_turn_complete(context))
        agent.ensure_agent_session_id = agent.bind_agent_session_id = Mock(return_value=SESSION)
        agent._bind_runtime_agent_session_id = Mock()
        agent._inject_caller_env_config = Mock(return_value=(None, None))
        agent._process_environment = agent._caller_env_for_request = Mock(return_value={})
        agent._resource_failure_for_transport = Mock(return_value=None)
        agent._drop_generation_after_failure = AsyncMock(return_value=True)
        agent._refresh_thread_developer_instructions_if_needed = AsyncMock()
        agent._move_session_to = agent._delete_ack = agent._remove_ack_reaction = AsyncMock()
        agent._build_thread_developer_instructions = AsyncMock(return_value=None)
        controller.agent_service.register(agent)

        async def handle(context, body, *, lifecycle_snapshot=None):
            chat.starts.append(body)
            set_dispatch_phase(context, DISPATCH_PHASE_PREWRITE)
            # As dispatch does: a copy of the Session's row, read before the Turn.
            context.platform_specific = {**(context.platform_specific or {}), "agent_session_target": {
                "id": SESSION, "agent_backend": "codex", "native_session_id": bound()}}
            await controller.agent_service.handle_message("codex", AgentRequest(
                context=context, message=body, user_message=body, working_path=str(tmp_path),
                base_session_id=SESSION, composite_session_id=SESSION, session_key=f"avibe::{SESSION}",
                vibe_agent_model="gpt-6.2-sol"))

        controller.message_handler = SimpleNamespace(handle_user_message=handle, handle_scheduled_message=handle)
        return chat, agent, store

    return build


def _marker(store, thread):
    return store.get_agent_session_runtime_marker(
        SESSION, backend="codex", native_session_id=thread, key=CODEX_PROMPT_STRATEGY_METADATA_KEY)


@pytest.mark.usefixtures("the_old_way")
@BOTH_WAYS
def test_the_chat_goes_on_in_a_copy_and_makes_another_only_for_another_change(codex_chat, began_on, now_on):
    """MH-CODEX-MOVE-001."""
    chat, _agent, store = codex_chat(began_on=began_on, now_on=now_on)

    async def scenario():
        for words in ("first", "second"):
            await chat.say(words)
        assert (chat.turns_on, len(chat.forks)) == (["thread-1", "thread-1"], 1)
        assert {key: chat.forks[0][key] for key in ("threadId", "modelProvider", "approvalPolicy", "sandbox")} == {
            "threadId": "thread-0", "modelProvider": now_on, "approvalPolicy": "never", "sandbox": "danger-full-access"}
        # The prompt its source was given is in the copy: it is not given a second time.
        assert _marker(store, "thread-1") == {**MARKER, "thread_id": "thread-1"}
        chat.now_on = began_on
        await chat.say("back again")
        await chat.gateway.close()

    asyncio.run(scenario())
    # What was said on the other side is only in that copy, so the way back is a copy of it.
    assert (chat.turns_on[-1], chat.forks[-1]["threadId"], chat.bound()) == ("thread-2", "thread-1", "thread-2")
    assert chat.answers() == ["answer"] * 3 and not chat.held() and not chat.notices()
    assert "thread-0" in chat.threads  # Nothing is deleted.


@pytest.mark.usefixtures("the_old_way")
@BOTH_WAYS
def test_a_refused_copy_is_said_once_and_the_message_goes_back_as_not_sent(codex_chat, monkeypatch, began_on, now_on):
    chat, agent, _store = codex_chat(began_on=began_on, now_on=now_on, refusals=[REFUSED] * 2)
    monkeypatch.setattr(internal_client, "dispatch_async", AsyncMock(return_value={"status_code": 202, "body": {"ok": True}}))
    owner = local_owner()

    async def settle():
        await chat.settled()

    for count, words in enumerate(("first", "second"), start=1):
        send(owner, SESSION, words, key=words)
        asyncio.run(settle())
        # Nothing is held, so the second one starts as well, still on the thread the chat began on.
        assert (len(chat.starts), len(chat.forks), chat.held(), chat.bound()) == (count, count, [], "thread-0")
        rows = page(owner, SESSION, "queue")["queued"]
        assert [(row["text"], row["unsent"]) for row in rows] == [("first", True), ("second", True)][:count]
        notices = chat.notices()
        assert len(notices) == count and all(REFUSED in notice["content_text"] for notice in notices)
        # The row offers to send it again. A Retry on the notice would have no input to take.
        assert not any(notice_retryable({**row, "metadata": json.loads(row["metadata_json"])}) for row in notices)
    agent._drop_generation_after_failure.assert_not_awaited()
    send(owner, SESSION, "third", key="third")
    asyncio.run(settle())
    assert (chat.answers(), chat.bound()) == (["answer"], "thread-1")
    asyncio.run(chat.gateway.close())


def test_a_letter_that_meets_a_refused_copy_fails_once_for_its_sender(codex_chat, engine, tmp_path):  # noqa: F811
    chat, _agent, _store = codex_chat(began_on=OWN, now_on=HUB, refusals=[REFUSED])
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
    assert (chat.starts, chat.held(), requests.get_run(run.id)["status"]) == (["work"], [], "failed")
    assert len(told) == 1 and REFUSED in told[0]


@pytest.mark.usefixtures("the_old_way")
def test_a_missing_directory_gets_a_new_app_server_and_the_chat_then_moves(codex_chat):
    chat, agent, _store = codex_chat(began_on=OWN, now_on=HUB, refusals=[MISSING_DIRECTORY])

    async def scenario():
        await chat.say("first")
        await chat.gateway.close()

    asyncio.run(scenario())
    agent._drop_generation_after_failure.assert_awaited_once()
    assert (chat.starts, chat.answers(), chat.bound()) == (["first"], ["answer"], "thread-1")


def test_a_cut_before_the_binding_keeps_the_chat_on_its_old_thread(codex_chat):
    chat, agent, _store = codex_chat(began_on=OWN, now_on=HUB)
    replace, cut = agent.sessions.replace_agent_session_native, [True]

    def interrupted(*args, **kwargs):
        if cut:
            cut.clear()
            raise asyncio.CancelledError
        return replace(*args, **kwargs)

    agent.sessions.replace_agent_session_native = interrupted

    async def scenario():
        await chat.say("first")
        await chat.say("second")
        await chat.gateway.close()

    asyncio.run(scenario())
    # The unused copy stays behind; the chat went on in one made of the whole old thread.
    assert [fork["threadId"] for fork in chat.forks] == ["thread-0", "thread-0"]
    assert set(chat.turns_on) == {"thread-2"} and chat.bound() == "thread-2"


@pytest.mark.usefixtures("the_old_way")
def test_an_app_server_lost_after_the_move_goes_on_in_the_same_copy(codex_chat):
    chat, _agent, _store = codex_chat(began_on=OWN, now_on=HUB)
    chat.lost.append("Codex app-server is not running")

    async def scenario():
        await chat.say("first")
        await chat.gateway.close()

    asyncio.run(scenario())
    # The same request again: it knows the copy, not only the thread it came with.
    assert (chat.turns_on, len(chat.forks), chat.answers()) == (["thread-1", "thread-1"], 1, ["answer"])
    assert not chat.held() and chat.bound() == "thread-1"
