"""Vibey adapter → real turn gateway → synthetic strict engine; never a provider proof."""

from dataclasses import replace
import json

import pytest

from core.agent_core.ai.openai_responses import OpenAIResponsesAdapter
from core.agent_core.ai.provider import Done, ProviderError, ThreadObservation
from core.agent_core.cancel import CancelToken
from core.agent_core.messages import TextBlock, UserMessage
from modules.agents.vibey.models import selection_from_hop
from tests.agent_core.ai.test_provider_adapters import _request
from tests.test_native_responses_gateway import accept, claim, fixture_hub, launch, settle
from tests.test_vibey_agent import engine  # noqa: F401


@pytest.mark.asyncio
async def test_adapter_uses_only_committed_parent_across_real_turn_admissions(engine, tmp_path, monkeypatch):
    async with fixture_hub(tmp_path, monkeypatch, mode="consumer") as hub:
        history = ()
        for i in range(6):
            tid = f"turn_c{i}"
            hop = await launch(hub, claim(engine, "ses_consumer", tid))
            accept(engine, tid)
            ep = selection_from_hop(hop).endpoint
            assert hop["native_responses_grant"] not in repr(ep)
            history += (UserMessage((TextBlock("remember violet" if i == 0 else "which marker?"),)),)
            obs = ThreadObservation("ses_consumer")
            req = replace(_request("openai_responses"), endpoint=ep, messages=history, thread_observation=obs)
            adapter = OpenAIResponsesAdapter(gateway=True)
            try:
                events = [e async for e in adapter.stream(req, CancelToken())]
            finally:
                await adapter.aclose()
            assert isinstance(events[-1], Done), events[-1]
            assert events[-1].message.content[0].text == "violet"
            assert obs.attempts[-1]["engine_create_bytes"] > 0
            assert hop["native_responses_grant"] not in json.dumps(obs.attempts)
            history += (events[-1].message,)
            await settle(engine, hub.controller.model_hub_runtime, tid)
        assert [len(f["input"]) for f in hub.frames] == [1, 1, 1, 1, 1, 9, 1]
        assert [f.get("previous_response_id") for f in hub.frames] == [
            None,
            "resp_1",
            "resp_2",
            "resp_3",
            "resp_4",
            None,
            "resp_6",
        ]
        assert len(hub.sockets) == 2


@pytest.mark.parametrize("mode", ["drop", "embedded", "changed_epoch"])
async def test_ambiguous_native_exchange_does_not_retry_or_fall_back(engine, tmp_path, monkeypatch, mode):
    async with fixture_hub(tmp_path, monkeypatch, mode=mode) as hub:
        hop = await launch(hub, claim(engine, "ses_unknown", "turn_unknown"))
        accept(engine, "turn_unknown")
        obs = ThreadObservation("ses_unknown")
        req = replace(_request("openai_responses"), endpoint=selection_from_hop(hop).endpoint, thread_observation=obs)
        adapter = OpenAIResponsesAdapter(gateway=True)
        try:
            terminal = [e async for e in adapter.stream(req, CancelToken())][-1]
        finally:
            await adapter.aclose()
        assert isinstance(terminal, ProviderError) and not terminal.retryable and not terminal.continuable
        assert len(hub.frames) == len(obs.attempts) == 1
        assert obs.attempts[0]["engine_create_bytes"] is None
        assert obs.attempts[0]["outcome"] == "unknown"
