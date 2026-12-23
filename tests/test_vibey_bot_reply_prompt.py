"""A retired opt-in remains data, not an instruction to offer the old tool."""

from datetime import datetime, timezone
from hashlib import sha256

import pytest
from sqlalchemy import select

from core.agent_core.ai.provider import Done
from core.bots import BotService
from modules.agents.vibey import prompt
from storage.models import state_meta
from tests.agent_core.fakes import assistant
from tests.test_vibey_bot_reply import bind
from tests.test_vibey_agent import _Harness, _agent_store, _as_agent, engine, published, session  # noqa: F401


@pytest.mark.parametrize("shell", ["bash", "powershell"])
def test_ordinary_session_keeps_the_existing_system_prompt_bytes(shell):
    system = prompt.system_prompt(
        ("read", shell, "edit", "write"),
        "Avibe sections",
        builtin_agent=False,
        rg=True,
        project_context="Project context",
        leading_sections="Leading principles",
    )
    assert "Available tools:" not in system
    assert system.index("Leading principles") < system.index("Project context") < system.index("Avibe sections")
    assert prompt.INSTRUCTIONS_RELOAD_HINT not in system
    assert (f"Use {shell} for commands and searches" in system)


def test_bot_room_rule_wording():
    assert "`[Harness: IM ...]`" in prompt.BOT_REPLY_RULE
    assert "`role=admin`" in prompt.BOT_REPLY_RULE and "`role=member`" in prompt.BOT_REPLY_RULE
    assert "<silent>reason</silent>" in prompt.BOT_REPLY_RULE
    assert sha256(prompt.BOT_REPLY_RULE.encode()).hexdigest() == sha256(prompt.BOT_REPLY_RULE.encode()).hexdigest()


@pytest.mark.parametrize("builtin_agent", [False, True])
def test_non_bot_prompt_has_no_room_guidance(builtin_agent):
    system = prompt.system_prompt(("read", "bash"), "", builtin_agent=builtin_agent, rg=True)
    assert "[Harness: IM" not in system
    assert prompt.BOT_REPLY_RULE not in system
    assert "`role=admin`" not in system


@pytest.mark.parametrize("value", ["true", "false"])
async def test_old_opt_in_is_ignored_but_not_deleted(engine, session, published, tmp_path, value):
    key = "experimental.bot_replies.enabled"
    store = _agent_store(engine)
    try:
        bot = BotService(store).create_bot(handle="research", display_name="Research")
        bind(engine, "slack::channel::C")
        with engine.begin() as conn:
            conn.execute(state_meta.insert().values(key=key, value_json=value, updated_at=datetime.now(timezone.utc).isoformat()))
        h = _Harness(engine, tmp_path, "avibe", [[Done(assistant("Done"))]], session_id=bot.session_id)
        h.controller.vibe_agent_store = store
        request = _as_agent(h.request("Continue"), bot.agent)
        request.working_path = str(bot.directory)
        await h.agent.handle_message(request)
        [sent] = h.provider.requests
        assert sent.system.count(prompt.BOT_REPLY_RULE) == 1
        [reply] = [tool for tool in sent.tools if tool.name == "reply"]
        assert reply.input_schema["required"] == ["room", "text"]
        assert not reply.input_schema["additionalProperties"]
        with engine.connect() as conn:
            assert conn.scalar(select(state_meta.c.value_json).where(state_meta.c.key == key)) == value
    finally:
        store.close()
