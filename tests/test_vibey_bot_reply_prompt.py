"""A retired opt-in remains data, not an instruction to offer the old tool."""

from datetime import datetime, timezone
from hashlib import sha256

import pytest
from sqlalchemy import select

from core.agent_core.ai.provider import Done
from core.bots import BotService
from core.speaking_texts import T02_IM_REPLY_RULE
from modules.agents.vibey import prompt
from storage.models import state_meta
from tests.agent_core.fakes import assistant
from tests.test_vibey_bot_reply import bind
from tests.test_vibey_agent import _Harness, _agent_store, _as_agent, engine, published, session  # noqa: F401


@pytest.mark.parametrize("shell, digest", [
    ("bash", "af567285c243aa4611486c7a2dfde847edee2acfa2bc995dd837691912747bad"),
    ("powershell", "b2ba9def0ad202a73646fb3ccefcc835289a8addec26ac67903922ffced2d843"),
])
def test_ordinary_session_keeps_the_existing_system_prompt_bytes(shell, digest):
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
    assert sha256(system.encode()).hexdigest() == digest


def test_bot_room_rule_wording():
    # Approved UTF-8 wording, without a trailing newline.
    assert "`[Harness: IM ...]` is the one Harness line that is a person" in prompt.BOT_REPLY_RULE
    assert "administrator in Avibe" in prompt.BOT_REPLY_RULE
    assert "never just to acknowledge" in prompt.BOT_REPLY_RULE
    assert "<silent>reason</silent>" in prompt.BOT_REPLY_RULE
    assert sha256(prompt.BOT_REPLY_RULE.encode()).hexdigest() == (
        "fbba1a3a285ce585a8c99907f341f1d2b02b749ebe8f5ba46b4cef9e5078f7ff"
    )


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
        assert sent.system.count(T02_IM_REPLY_RULE) == 1
        [reply] = [tool for tool in sent.tools if tool.name == "reply"]
        assert reply.input_schema["required"] == ["room", "text"]
        assert not reply.input_schema["additionalProperties"]
        with engine.connect() as conn:
            assert conn.scalar(select(state_meta.c.value_json).where(state_meta.c.key == key)) == value
    finally:
        store.close()


async def test_bot_keeps_its_identity_through_a_linked_home(engine, session, published, tmp_path, monkeypatch):
    from core import bots

    store = _agent_store(engine)
    try:
        bot = BotService(store).create_bot(handle="research", display_name="Research")
        directory = bot.directory
        link = tmp_path / "linked-home"
        link.symlink_to(directory.parent, target_is_directory=True)
        harness = _Harness(engine, tmp_path, "avibe", [[Done(assistant("Done"))] for _ in range(2)],
                           session_id=bot.session_id)
        harness.controller.vibe_agent_store = store
        for cwd in (directory, link / bot.handle):
            monkeypatch.setattr(bots, "bot_directory", lambda handle, parent=cwd.parent: parent / handle)
            request = _as_agent(harness.request("Continue"), bot.agent)
            request.working_path = str(cwd)
            await harness.agent.handle_message(request)
        first, linked = harness.provider.requests
        assert "Research" in first.system and linked.system == first.system
    finally:
        store.close()
