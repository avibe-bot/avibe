"""A chat whose conversation is gone in Claude Code, Antigravity or OpenCode says so once and stays free (#6809).

The Turn owner, delivery recovery, the three adapters' failure roads and the page's queue are real. Each program is a
double that refuses the stored conversation as the real one does. For Codex see ``test_codex_unopened_chat.py``.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import select, update

from core.backend_failure_retry import notice_retryable
from core.handlers.session_handler import ClaudeSessionNotFoundError, SessionHandler
from core.message_output import terminal_turn_output
from core.native_dispatch_phase import DISPATCH_PHASE_PREWRITE, mark_backend_dispatch_attempted, set_dispatch_phase
from core.scheduled_tasks import TaskExecutionStore
from modules.agents.acp.client import AcpRpcError
from modules.agents.antigravity.agent import AntigravityAgent, AntigravityResumeUnavailableError
from modules.agents.base import AgentRequest
from modules.agents.claude_agent import ClaudeAgent
from modules.agents.opencode.agent import OpenCodeAgent
from modules.agents.opencode.session import OpenCodeSessionManager
from storage.models import agent_runs, agent_sessions
from tests.test_antigravity_agent import antigravity_config
from tests.test_delegation_safety_net import _accept
from tests.test_model_hub_needs_person_launch import _Chat
from tests.test_model_hub_vibey_consumer import _vibey_service
from tests.test_partner_topic_talk import local_owner, send
from tests.test_rooms import page
from tests.test_scheduled_tasks import _callback_service
from tests.test_vibey_agent import SESSION, _insert_session, engine, session  # noqa: F401
from vibe import internal_client

NATIVE = "11111111-2222-4016-8444-555555555555"
GONE = "This chat's history can't be loaded, so {} can't continue it. Start a new chat"


def _claude(chat, tmp_path):
    chat.controller.stored_session_mappings = {}
    chat.controller.session_handler = handler = SessionHandler(chat.controller)
    handler.finalize_scheduled_delivery = lambda *_args: None
    handler.get_or_create_claude_session = chat.open
    chat.refusal = ClaudeSessionNotFoundError(NATIVE, str(tmp_path), history_gone=True)
    agent = ClaudeAgent(chat.controller)
    agent.record_model_hub_native_failure = AsyncMock()
    return agent


def _antigravity(chat, tmp_path):
    agent = AntigravityAgent(chat.controller, antigravity_config("agy"), rules_base_dir=tmp_path / "rules")
    agent._build_launch = AsyncMock(return_value=(SimpleNamespace(auth_fingerprint=""), {}, None))
    agent._get_or_create_session = chat.open
    chat.refusal = AntigravityResumeUnavailableError(
        NATIVE, "Antigravity could not open the conversation of this chat", "vibeyAgent.error.historyUnreadable")
    chat.refusal.__cause__ = AcpRpcError(-32603, f"Failed to read session {NATIVE}; retry, or load it with session/load")
    return agent


def _opencode(chat, _tmp_path):
    agent = OpenCodeAgent.__new__(OpenCodeAgent)
    agent.controller, agent.config, agent.name = chat.controller, chat.controller.config, "opencode"
    agent.sessions = chat.controller.sessions
    agent._active_requests, agent._session_generations, agent._steering_states = {}, {}, {}
    agent._session_last_activity = {}

    async def get_session(*_args, **_kwargs):
        if chat.refusal is not None:
            raise chat.refusal
        return None

    server = SimpleNamespace(
        identity=None, ensure_directory_ready=AsyncMock(), get_session=get_session, get_session_status=AsyncMock())
    agent._prepare_launch = AsyncMock(return_value=(None, None, None, None))
    agent._runtime = SimpleNamespace(
        acquire=AsyncMock(return_value=SimpleNamespace(generation=SimpleNamespace(runtime=server))))
    agent._release_binding = AsyncMock()
    agent._resource_failure_for_server = Mock(return_value=None)
    agent._session_manager = OpenCodeSessionManager(chat.controller.settings_manager, "opencode")
    agent._session_manager.sessions = chat.controller.sessions
    agent._session_manager.ensure_working_dir = AsyncMock()
    return agent


PROGRAMS = {
    "claude": (_claude, GONE.format("Claude Code")),
    "antigravity": (_antigravity, GONE.format("Antigravity")),
    "opencode": (_opencode, GONE.format("OpenCode")),
}


@pytest.fixture
def unopened(engine, session, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setattr(internal_client, "dispatch_async", AsyncMock(return_value={"status_code": 202, "body": {"ok": True}}))
    made = []

    def build(name):
        chat = _Chat(engine, tmp_path, _vibey_service(tmp_path, []))
        made.append(chat)
        controller, chat.refusal = chat.controller, None
        controller.resolve_agent_for_context = lambda _context: name
        controller.model_hub_runtime = None
        chat.offer = AsyncMock(return_value=True)
        controller.agent_auth_service = SimpleNamespace(maybe_emit_auth_recovery_message=chat.offer)
        controller.sessions = SimpleNamespace(
            get_agent_session_id=lambda *_a, **_k: NATIVE, bind_agent_session_by_id=lambda sid, *_a, **_k: sid,
            get_agent_session_runtime_marker=lambda *_a, **_k: None)
        controller.session_manager = Mock()
        controller.claude_sessions, controller.receiver_tasks = {}, {}
        controller.claude_client = SimpleNamespace(_is_skip_message=lambda message: False)
        controller.im_client.formatter = SimpleNamespace(format_error=lambda text: f"❌ {text}")
        with engine.begin() as conn:
            conn.execute(update(agent_sessions).where(agent_sessions.c.id == SESSION).values(
                agent_backend=name, native_session_id=NATIVE))

        async def open_(*_args, **_kwargs):
            raise chat.refusal

        chat.open = open_
        agent = PROGRAMS[name][0](chat, tmp_path)
        agent._delete_ack = agent._remove_ack_reaction = AsyncMock()
        agent.ensure_agent_session_id = agent.bind_agent_session_id = Mock(return_value=SESSION)
        controller.agent_service.register(agent)

        async def handle(context, body, *, lifecycle_snapshot=None):
            chat.starts.append(body)
            set_dispatch_phase(context, DISPATCH_PHASE_PREWRITE)
            context.platform_specific = {**(context.platform_specific or {}), "agent_session_target": {
                "id": SESSION, "agent_backend": name, "native_session_id": _bound(engine)}}
            await controller.agent_service.handle_message(name, AgentRequest(
                context=context, message=body, user_message=body, working_path=str(tmp_path), base_session_id=SESSION,
                composite_session_id=SESSION, session_key=f"avibe::{SESSION}", vibe_agent_model="some-model"))

        async def answer(request):
            mark_backend_dispatch_attempted(request.context)
            agent.mark_runtime_turn_started(request.context)
            await controller.emit_agent_message(request.context, "result", "answer", output=terminal_turn_output())
            controller.mark_turn_complete(request.context)

        def found():
            """The program has the conversation again. What it does with it is not the matter here."""
            agent.handle_message = answer

        chat.found = found
        controller.message_handler = SimpleNamespace(handle_user_message=handle, handle_scheduled_message=handle)
        chat.owner = local_owner()

        def write(words):
            send(chat.owner, SESSION, words, key=words)

            async def settle():
                await chat.settled()

            asyncio.run(settle())
            return [row["content_text"] for row in chat.notices()]

        chat.write = write
        return chat

    yield build
    for chat in made:
        asyncio.run(chat.gateway.close())


def _bound(engine):  # noqa: F811
    with engine.connect() as conn:
        return conn.scalar(select(agent_sessions.c.native_session_id).where(agent_sessions.c.id == SESSION))


@pytest.fixture
def no_way_on(monkeypatch):
    """The chat cannot go on from Avibe's record (``test_go_on_from_record.py``), so it says what stands in its way."""
    monkeypatch.setattr("storage.agent_session_rows.leave_lost_native", Mock(side_effect=OSError("the store is busy")))


@pytest.mark.usefixtures("the_old_way")
@pytest.mark.parametrize("name", PROGRAMS)
def test_it_is_said_once_and_the_next_message_is_free(unopened, engine, no_way_on, name):  # noqa: F811
    """MESSAGE-DELIVERY-029."""
    chat = unopened(name)
    for count, words in enumerate(("first", "second"), start=1):
        told = chat.write(words)
        assert (len(chat.starts), chat.held(), len(told), _bound(engine)) == (count, [], count, NATIVE)
        assert PROGRAMS[name][1] in told[-1] and NATIVE not in told[-1]
        rows = page(chat.owner, SESSION, "queue")["queued"]
        assert [(row["text"], row["unsent"]) for row in rows] == [("first", True), ("second", True)][:count]
        assert not any(notice_retryable({**row, "metadata": json.loads(row["metadata_json"])}) for row in chat.notices())
    chat.offer.assert_not_awaited()
    chat.found()
    chat.write("third")
    assert chat.answers() == ["answer"]


@pytest.mark.parametrize("name", PROGRAMS)
def test_a_letter_that_meets_it_fails_once_for_its_sender(unopened, engine, tmp_path, no_way_on, name):  # noqa: F811
    chat = unopened(name)
    requests = TaskExecutionStore()
    with engine.begin() as conn:
        _insert_session(conn, "ses_sender", None)
    run = requests.enqueue_agent_run(
        session_id=SESSION, session_policy="existing", message="work", agent_backend=name, source_kind="agent",
        source_actor="ses_sender", callback_session_id="ses_sender", metadata={"callback_mode": "failure"})
    _accept(SimpleNamespace(engine=engine), run, queue_only=True)

    async def settle():
        await chat.settled()

    asyncio.run(settle())
    chat.turns._reconcile_terminal_agent_runs()
    lane = _callback_service(tmp_path=tmp_path, request_store=requests)
    for _ in range(2):
        asyncio.run(lane._drain_callbacks())
    with engine.connect() as conn:
        told = list(conn.execute(select(agent_runs.c.prompt).where(agent_runs.c.session_id == "ses_sender")).scalars())
    assert (chat.starts, chat.held(), requests.get_run(run.id)["status"], len(told)) == (["work"], [], "failed", 1)
    assert NATIVE not in told[0] and "session/load" not in told[0]


def test_a_claude_transcript_that_is_not_known_to_be_gone_advises_nobody_to_leave(unopened):
    chat = unopened("claude")
    chat.refusal = ClaudeSessionNotFoundError(NATIVE, "/work", (
        f"No conversation found with session ID: {NATIVE}\nsettings.json: invalid type: string \"correct-horse-battery\"\n"
        f"while reading {NATIVE}.jsonl"))
    (told,) = chat.write("first")
    assert told == (
        "❌ Claude Code can't open this chat right now, and your message wasn't sent. You can try sending it again.\n"
        "settings.json: invalid type: string “…” while reading ….jsonl")
    assert not chat.held()
    for count, more in enumerate(("", "\n 3 | token = correct-horse-battery"), start=1):
        chat.refusal.stderr = f"No conversation found with session ID: {NATIVE}{more}"
        assert chat.write(f"again {count}")[count].endswith("You can try sending it again.")


def test_an_opencode_that_answers_something_else_is_no_lost_history(unopened):
    chat = unopened("opencode")
    chat.offer.return_value = False
    chat.refusal = RuntimeError("get session failed: HTTP 503 starting")
    told = chat.write("first")
    assert "HTTP 503" in told[0] and not any("history" in words for words in told)
    assert [words for words, _explicit in chat.held()] == ["first"]
