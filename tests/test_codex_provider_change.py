"""Codex refuses to resume a thread on another provider: the person hears it once, the message stands as not sent, and the chat stays free.

The Turn owner, delivery recovery, the Codex adapter and the stored rows are real. The app-server's answers are the
ones measured from Codex 0.180.0.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import select

from core.backend_failure_retry import notice_retryable
from core.native_dispatch_phase import DISPATCH_PHASE_PREWRITE, set_dispatch_phase
from core.scheduled_tasks import TaskExecutionStore
from modules.agents.base import AgentRequest
from modules.agents.codex.transport import CodexRPCError
from storage.models import agent_runs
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
REFUSED = f"failed to load configuration: Cannot change this thread's model provider from `{OWN}` to `{HUB}` on resume."
# On the way back the app-server does not know the thread's provider, and says that instead.
UNKNOWN = f"failed to load configuration: Model provider `{HUB}` not found"
MISSING_DIRECTORY = "failed to load configuration: No such file or directory (os error 2)"


class _Registry:
    def __getattr__(self, _name):
        return Mock(return_value=None)


@pytest.fixture
def codex_chat(engine, session, tmp_path):  # noqa: F811
    def build(message, *, began_on, now_on):
        chat = _Chat(engine, tmp_path, _vibey_service(tmp_path, []))
        controller = chat.controller
        controller.resolve_agent_for_context = lambda _context: "codex"
        controller.model_hub_runtime = None
        agent = codex_agent_shell()
        agent.controller = controller
        agent.sessions = SimpleNamespace(get_agent_session_id=lambda *_args: "thread-old")
        agent.resumes = []

        async def answer(method, params):
            if method == "config/read":
                return {"config": {"model_provider": None if now_on == OWN else now_on}}
            if method == "thread/read":
                return {"thread": {"id": "thread-old", "modelProvider": began_on}}
            assert method == "thread/resume" and params["modelProvider"] == now_on
            agent.resumes.append(params["threadId"])
            raise CodexRPCError({"code": -32600, "message": message})

        transports = [SimpleNamespace(send_request=answer, stop=AsyncMock()) for _ in range(12)]
        agent._acquire_generation = acquire_returning(agent, *transports, session=None)
        agent._turn_registry = _Registry()
        agent._session_mgr = SimpleNamespace(
            set_session_key=Mock(), set_cwd=Mock(), get_thread_id=Mock(return_value=None), set_thread_id=Mock())
        agent._event_handler = SimpleNamespace(_release_stream_turn=lambda context: controller.mark_turn_complete(context))
        agent.ensure_agent_session_id = agent.bind_agent_session_id = Mock(return_value=SESSION)
        agent._bind_runtime_agent_session_id = Mock()
        agent._reserved_native_session_id = Mock(return_value="thread-old")
        agent._inject_caller_env_config = Mock(return_value=(None, None))
        agent._process_environment = Mock(return_value={})
        agent._resource_failure_for_transport = Mock(return_value=None)
        agent._drop_generation_after_failure = AsyncMock(return_value=True)
        agent._move_session_to = agent._delete_ack = agent._remove_ack_reaction = AsyncMock()
        agent._build_thread_developer_instructions = AsyncMock(return_value=None)

        controller.agent_service.register(agent)

        async def handle(context, body, *, lifecycle_snapshot=None):
            chat.starts.append(body)
            set_dispatch_phase(context, DISPATCH_PHASE_PREWRITE)
            await controller.agent_service.handle_message("codex", AgentRequest(
                context=context, message=body, user_message=body, working_path=str(tmp_path),
                base_session_id=SESSION, composite_session_id=SESSION, session_key=f"avibe::{SESSION}",
                vibe_agent_model="gpt-6.2-sol"))

        controller.message_handler = SimpleNamespace(handle_user_message=handle, handle_scheduled_message=handle)
        return chat, agent

    return build


BOTH_WAYS = pytest.mark.parametrize("message, began_on, now_on", [(REFUSED, OWN, HUB), (UNKNOWN, HUB, OWN)], ids=["to-hub", "back"])


@BOTH_WAYS
def test_a_refused_provider_change_is_said_once_and_the_message_goes_back_as_not_sent(
    codex_chat, monkeypatch, message, began_on, now_on,
):
    chat, agent = codex_chat(message, began_on=began_on, now_on=now_on)
    monkeypatch.setattr(internal_client, "dispatch_async", AsyncMock(return_value={"status_code": 202, "body": {"ok": True}}))
    owner = local_owner()

    async def settle():
        await chat.settled()

    for count, words in enumerate(("first", "second"), start=1):
        send(owner, SESSION, words, key=words)
        asyncio.run(settle())
        # Nothing is held, so the second one starts as well.
        assert (len(chat.starts), len(agent.resumes), chat.held()) == (count, count, [])
        rows = page(owner, SESSION, "queue")["queued"]
        assert [(row["text"], row["unsent"]) for row in rows] == [("first", True), ("second", True)][:count]
        notices = [json.loads(row["metadata_json"]) | {"text": row["content_text"]} for row in chat.notices()]
        assert len(notices) == count and all(message in notice["text"] for notice in notices)
        # The row offers to send it again. A Retry on the notice would have no input to take.
        assert not any(notice_retryable({**row, "metadata": json.loads(row["metadata_json"])}) for row in chat.notices())
    asyncio.run(chat.gateway.close())
    # No app-server is replaced for an answer that a new one gives as well, and no Source is blamed twice.
    agent._drop_generation_after_failure.assert_not_awaited()


@BOTH_WAYS
def test_a_letter_that_meets_it_fails_once_for_its_sender(codex_chat, engine, tmp_path, message, began_on, now_on):  # noqa: F811
    chat, _agent = codex_chat(message, began_on=began_on, now_on=now_on)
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
    assert len(told) == 1 and message in told[0]


def test_a_missing_directory_still_gets_a_new_app_server(codex_chat):
    """The same words begin it, but no change was asked for, and a restart does help there."""
    chat, agent = codex_chat(MISSING_DIRECTORY, began_on=HUB, now_on=HUB)

    async def scenario():
        await chat.say("first")
        await chat.gateway.close()

    asyncio.run(scenario())
    assert agent._drop_generation_after_failure.await_count == len(chat.starts) == 3
    assert chat.held() == [("first", True)]
