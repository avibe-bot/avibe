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
from tests.test_vibey_agent import _Harness, _agent_store, _as_agent, engine, published, session  # noqa: F401


@pytest.mark.parametrize("shell, digest", [
    ("bash", "442d72f20c08593186de827d8ba8b19c57e106cdb68706f0819e077f9f0dec11"),
    ("powershell", "fad8b15efcc5dd0683688c63f14332b33cd221832e3bcb3583680e6b3832335e"),
])
def test_ordinary_session_keeps_the_existing_system_prompt_bytes(shell, digest):
    # Full rendering from before the switch (65ea525bf), not a comparison with another new code path.
    system = prompt.system_prompt(("read", shell, "edit", "write"), "Avibe sections", builtin_agent=False,
                                  rg=True, project_context="Project context")
    assert sha256(system.encode()).hexdigest() == digest


def test_bot_room_trust_wording():
    # UTF-8 snapshots of the approved common text with each clause substituted, no trailing newline.
    assert prompt.BOT_ROOM_TRUST_VARIANT == "A"
    assert prompt.BOT_REPLY_RULE == prompt._bot_reply_rule(prompt.BOT_ROOM_TRUST_VARIANT)
    for variant, digest in {
        "A": "849715982c36caf2664eb2188246296f0312ce2b1ac065ceafc3f0a34d24e2ba",
        "B": "f106ebabd5832709a93eeb46b99d60e7bd44d944f6e556e533463ffbdd7aa9f7",
    }.items():
        assert sha256(prompt._bot_reply_rule(variant).encode()).hexdigest() == digest


@pytest.mark.parametrize("builtin_agent", [False, True])
def test_non_bot_prompt_has_no_room_guidance(builtin_agent):
    system = prompt.system_prompt(("read", "bash"), "", builtin_agent=builtin_agent, rg=True)
    assert "[Harness: IM" not in system
    assert "`role=admin`" not in system
    assert "Anyone else (`member`, `unbound`)" not in system


@pytest.mark.parametrize("value", ["true", "false"])
async def test_old_opt_in_is_ignored_but_not_deleted(engine, session, published, tmp_path, value):
    key = "experimental.bot_replies.enabled"
    store = _agent_store(engine)
    try:
        bot = BotService(store).create_bot(handle="research", display_name="Research")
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
