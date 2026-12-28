"""Codex refuses to resume a thread on another provider: the person hears it once and the chat stays free.

The Turn owner, delivery recovery, the Codex adapter and the stored rows are real. The app-server's answers are the
ones measured from Codex 0.180.0.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from core.backend_failure_retry import notice_retryable
from core.native_dispatch_phase import DISPATCH_PHASE_PREWRITE, set_dispatch_phase
from modules.agents.base import AgentRequest
from storage import message_deliveries
from tests.codex_generation_support import acquire_returning, codex_agent_shell
from tests.test_model_hub_needs_person_launch import _Chat
from tests.test_model_hub_vibey_consumer import _vibey_service
from tests.test_vibey_agent import SESSION, engine, session  # noqa: F401

REFUSED = ("Codex RPC error: {'code': -32600, 'message': \"failed to load configuration: Cannot change this thread's model "
           "provider from `openai` to `avibe_model_hub` on resume.\"}")
MISSING_DIRECTORY = ("Codex RPC error: {'code': -32600, 'message': "
                     "'failed to load configuration: No such file or directory (os error 2)'}")


class _Registry:
    def __getattr__(self, _name):
        return Mock(return_value=None)


@pytest.fixture
def codex_chat(engine, session, tmp_path):  # noqa: F811
    def build(refusal):
        chat = _Chat(engine, tmp_path, _vibey_service(tmp_path, []))
        controller = chat.controller
        controller.resolve_agent_for_context = lambda _context: "codex"
        controller.model_hub_runtime = None
        agent = codex_agent_shell()
        agent.controller = controller
        agent.sessions = SimpleNamespace(get_agent_session_id=lambda *_args: "thread-old")
        agent.resumes, agent.refusal = [], refusal

        async def answer(method, params):
            if method == "config/read":
                return {"config": {"model_provider": "avibe_model_hub"}}
            if method == "thread/read":
                return {"thread": {"id": "thread-old", "modelProvider": "openai"}}
            assert method == "thread/resume" and params["modelProvider"] == "avibe_model_hub"
            agent.resumes.append(params["threadId"])
            raise RuntimeError(agent.refusal)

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


def test_a_refused_provider_change_is_said_once_and_the_chat_stays_free(codex_chat):
    chat, agent = codex_chat(REFUSED)

    async def scenario():
        first = await chat.say("first")
        assert (chat.starts, agent.resumes, chat.held()) == (["first"], ["thread-old"], [])
        [notice] = chat.notices()
        assert notice["content_text"] == f"❌ Codex error: {REFUSED}"
        assert notice_retryable({**notice, "metadata": json.loads(notice["metadata_json"])})
        with chat.engine.connect() as conn:
            row = message_deliveries.get_delivery(conn, first.delivery_id)
            assert message_deliveries.get_turn(conn, row["turn_id"])["terminal_outcome"] == "failed"
        await chat.say("second")
        assert (chat.starts, chat.held(), len(chat.notices())) == (["first", "second"], [], 2)
        await chat.gateway.close()

    asyncio.run(scenario())
    # No app-server is replaced for an answer that a new one gives as well.
    agent._drop_generation_after_failure.assert_not_awaited()


def test_a_missing_directory_still_gets_a_new_app_server(codex_chat):
    """The same words begin it, and a restart does help there."""
    chat, agent = codex_chat(MISSING_DIRECTORY)

    async def scenario():
        await chat.say("first")
        await chat.gateway.close()

    asyncio.run(scenario())
    assert agent._drop_generation_after_failure.await_count == len(chat.starts) == 3
    assert chat.held() == [("first", True)]
