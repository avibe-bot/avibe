"""Vibey adapter → real turn gateway → synthetic strict engine; never a provider proof."""

import asyncio
from dataclasses import replace
import json
import time

import httpx

import pytest

from core.agent_core.ai.openai_responses import OpenAIResponsesAdapter
from core.agent_core.ai.provider import Done, ProviderError, ThreadObservation
from core.agent_core.cancel import CancelToken
from core.agent_core.messages import TextBlock, UserMessage
from modules.agents.vibey.models import selection_from_hop
from tests.agent_core.ai.test_provider_adapters import _events, _request, _TrackCloseStream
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
            uploads = []
            req = replace(
                _request("openai_responses"),
                endpoint=ep,
                messages=history,
                thread_observation=obs,
                successful_wires=uploads,
            )
            before_us = time.time_ns() // 1000
            adapter = OpenAIResponsesAdapter(gateway=True)
            try:
                events = [e async for e in adapter.stream(req, CancelToken())]
            finally:
                await adapter.aclose()
            assert isinstance(events[-1], Done), events[-1]
            assert events[-1].message.content[0].text == "violet"
            assert obs.attempts[-1]["engine_create_bytes"] > 0
            assert len(uploads) == 1  # the definitively rejected POST on turn 5 was not successful
            assert uploads[0]["body_bytes"] == obs.attempts[-1]["client_body_bytes"]
            assert uploads[0]["source_id"] == ep.source_id
            assert before_us <= uploads[0]["sent_at_us"] <= time.time_ns() // 1000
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


@pytest.mark.parametrize("completion", ["same_cycle", "during_join", "detached"])
async def test_native_header_arrival_during_stop_is_closed(engine, tmp_path, monkeypatch, completion):
    from core.agent_core.ai import _common

    monkeypatch.setattr(_common, "CLEANUP_TIMEOUT_S", 0.01)
    async with fixture_hub(tmp_path, monkeypatch) as hub:
        hop = await launch(hub, claim(engine, "ses_race", "turn_race"))
        accept(engine, "turn_race")
        req = replace(
            _request("openai_responses"),
            endpoint=selection_from_hop(hop).endpoint,
            thread_observation=ThreadObservation("ses_race"),
            successful_wires=[],
        )
        cancel = CancelToken()
        started, release = asyncio.Event(), asyncio.Event()
        stream = _TrackCloseStream(b"")

        async def handler(request):
            assert request.url.path.endswith("/responses/native")
            started.set()
            if completion == "same_cycle":
                cancel.cancel("header race")
            else:
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    if completion == "detached":
                        await release.wait()
            return httpx.Response(200, stream=stream)

        try:
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                task = asyncio.create_task(_events(OpenAIResponsesAdapter(client, gateway=True), req, cancel))
                await asyncio.wait_for(started.wait(), 1)
                cancel.cancel("header race")
                result = await asyncio.wait_for(task, 1)
                assert len(result) == 1 and result[0].kind == "aborted"
                assert not req.successful_wires
                release.set()
                await asyncio.wait_for(stream.closed.wait(), 1)
        finally:
            release.set()
            await stream.aclose()
