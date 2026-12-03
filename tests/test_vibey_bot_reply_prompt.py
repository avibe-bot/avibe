"""The Bot reply switch is a Turn boundary, including detached request previews."""

from hashlib import sha256
import json
from unittest.mock import AsyncMock

import pytest

from core.agent_core.ai.provider import Done
from core.bots import BotService
from modules.agents.vibey import prompt
from tests.agent_core.fakes import assistant
from tests.test_vibey_agent import _Harness, _agent_store, _as_agent, engine, published, session  # noqa: F401


@pytest.mark.parametrize("shell, digest", [
    ("bash", "442d72f20c08593186de827d8ba8b19c57e106cdb68706f0819e077f9f0dec11"),
    ("powershell", "fad8b15efcc5dd0683688c63f14332b33cd221832e3bcb3583680e6b3832335e"),
])
def test_off_keeps_the_existing_system_prompt_bytes(shell, digest):
    # Full rendering from before the switch (65ea525bf), not a comparison with another new code path.
    system = prompt.system_prompt(("read", shell, "edit", "write"), "Avibe sections", builtin_agent=False,
                                  rg=True, project_context="Project context")
    assert sha256(system.encode()).hexdigest() == digest


def test_only_an_offered_reply_selects_its_rule(monkeypatch):
    # The pending production copy is intentionally identical; distinguish the two choices here only.
    monkeypatch.setattr(prompt, "REPLY_TOOL_FINAL_RULE", "enabled-rule-marker")
    for tools in ([], ["reply"]):
        system = prompt.coding_prompt(tools, builtin_agent=False, rg=False)
        assert ("enabled-rule-marker" in system) is bool(tools)
        assert (prompt.FINAL_REPLY_RULE in system) is not bool(tools)


async def test_reply_gate_replaces_the_warm_prefix_for_preview_then_next_turn(engine, session, published, tmp_path, monkeypatch):
    store = _agent_store(engine)
    try:
        bots = BotService(store)
        bot = bots.create_bot(handle="research", display_name="Research")
        h = _Harness(engine, tmp_path, "avibe", [[Done(assistant("Done"))] for _ in range(3)], session_id=bot.session_id)
        h.controller.vibe_agent_store = store
        h.controller.model_hub_runtime.describe_vibey_request = AsyncMock(return_value=await h.controller._resolve("vibey", "test-model"))
        monkeypatch.setattr("modules.agents.vibey.agent.cache_cold", lambda *args, **kwargs: False)
        # Exercise the production placeholder: declaration change alone has to refresh the warm prefix.
        for turn, enabled in enumerate((False, True, False)):
            request = _as_agent(h.request("Continue"), bot.agent)
            request.working_path = str(bot.directory)
            saved = h.agent.prompt_snapshots.load(bot.session_id)
            if turn:
                assert saved is not None
                assert ("reply" in {tool.name for tool in saved.snapshot.prefix.tools}) is not enabled
                bots.update_bot(bot.handle, reply_while_working=enabled)
                preview = await h.agent.preview_request(bot.session_id, request, context_seq=1)
                assert preview.status == "ready"
                body = json.loads(preview.wire.body)
                assert ("reply" in {t["name"] for t in body["tools"]}) is enabled
                assert h.agent.prompt_snapshots.load(bot.session_id) == saved  # Preview never publishes the change.
            await h.agent.handle_message(request)
            sent = h.provider.requests[-1]
            assert ("reply" in {tool.name for tool in sent.tools}) is enabled
        assert len(h.provider.requests) == 3
    finally:
        store.close()
