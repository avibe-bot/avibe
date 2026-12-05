"""One-shot closed-default acceptance for #4783; no engine, cloud or provider requests."""

from dataclasses import replace

import aiohttp
import pytest
from core.agent_core.ai.openai_responses import OpenAIResponsesAdapter
from core.agent_core.ai.provider import Done, ThreadObservation
from core.agent_core.cancel import CancelToken
from core.agent_core.messages import UserMessage, TextBlock
from core.handlers.model_hub.adapter import RawOutcomeKind
from core.handlers.model_hub.turn_gateway import ModelHubTurnGateway
from core.run_settlement import SETTLED_BY_TERMINAL_RESULT
from modules.agents.model_hub import ModelHubRuntimeRouter
from modules.agents.vibey.models import selection_from_hop
from tests.agent_core.ai.test_provider_adapters import _request
from tests.test_model_hub_l3 import _outcome, _source, LiveInvokeHandle
from tests.test_model_hub_vibey_consumer import _vibey_service


@pytest.mark.asyncio
async def test_closed_gateway_never_upgrades_and_answers_both_turns_by_full_history(tmp_path):
    src = _source("src_primary01", "Responses", vendor="openai", protocol="openai_responses", model_id="gpt-test")
    wire = (
        b'data: {"type":"response.output_item.done","output_index":0,"item":{"type":"message","id":"msg_a","content":[{"type":"output_text","text":"seed-answer"}]}}\n\n'
        b'data: {"type":"response.completed","response":{"id":"resp_a","status":"completed","usage":{"input_tokens":1,"output_tokens":2}}}\n\n'
    )
    svc = _vibey_service(
        tmp_path, [src], handles=[LiveInvokeHandle(_outcome(RawOutcomeKind.SUCCESS), (wire,)) for _ in range(2)]
    )
    gw = ModelHubTurnGateway(svc)
    router = ModelHubRuntimeRouter(service=svc, turn_gateway=gw)
    adapter = OpenAIResponsesAdapter(gateway=True)
    history = (UserMessage((TextBlock("first-user-marker"),)),)
    try:
        for i in range(2):
            tid = f"turn-closed-{i}"
            hop = await router.resolve_hop("menu-alias", process_scope="vibey:closed-default", turn_id=tid)
            if i == 0:
                async with aiohttp.ClientSession() as client:
                    with pytest.raises(aiohttp.WSServerHandshakeError) as denied:
                        await client.ws_connect(
                            hop["base_url"] + "/responses",
                            headers={"Authorization": "Bearer " + hop["token"], **hop["request_headers"]},
                            protocols=["responses.native.v1"],
                        )
                    assert denied.value.status == 405
                    assert not svc.adapter.requests
            observation = ThreadObservation("closed-default")
            req = replace(_request("openai_responses"), endpoint=selection_from_hop(hop).endpoint,
                          messages=history, thread_observation=observation)
            events = [e async for e in adapter.stream(req, CancelToken())]
            assert isinstance(events[-1], Done), events[-1]
            frame, = observation.attempts
            assert set(frame) == {"mode", "reason", "input_items", "client_body_bytes", "engine_create_bytes"}
            assert (frame["mode"], frame["reason"]) == ("direct_full", "no_admission")
            history = (*history, events[-1].message, UserMessage((TextBlock("second-user-marker"),)))
            done = router.settle_turn(tid, settled_by=SETTLED_BY_TERMINAL_RESULT, ts="2026-12-03T00:32:00Z")
            if done:
                await done
        first, second = svc.adapter.requests
        assert all("previous_response_id" not in b and b["store"] is False for b in [first, second])
        assert len(first["input"]) == 1 and len(second["input"]) == 3
        assert (
            "first-user-marker" in str(second["input"][0])
            and "seed-answer" in str(second["input"][1])
            and "second-user-marker" in str(second["input"][2])
        )
    finally:
        await adapter.aclose()
        await gw.close()
