"""A chat condensed by one ChatGPT account, sent to a subscription in the Hub that may be another one's.

The gateway, the service, the client and the pinned engine are real, and so are the provider's bytes (openai/codex#13724).
Only the host behind them is a stand-in.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone

import aiohttp
import pytest

from config.v2_config import ModelHubRouteConfig, ModelHubRouteHopConfig
from core.handlers.model_hub.turn_gateway import ModelHubTurnGateway
from modules.agents.model_hub import ModelHubRuntimeRouter
from tests.e2e.drivers.chatgpt_subscription import chatgpt_subscription
from tests.e2e.test_model_hub_engine_contract import _await
from tests.e2e.test_model_hub_runtime import _isolated_engine_adapter
from tests.e2e.test_model_hub_sources import _configure_protocol
from tests.test_model_hub_compacted_past import AFTER, BEFORE, BLOCK, _subscription
from tests.test_model_hub_l3 import _canonicalize_fixed_test_routes, _service
from vibe.model_hub_runtime.client import EngineClient

pytestmark = pytest.mark.e2e_model_hub


def _carries(body, block=BLOCK):
    return block["encrypted_content"] in json.dumps(body)


@pytest.mark.parametrize("stream", [False, True], ids=["buffered", "streaming"])
@pytest.mark.parametrize("account", ["same", "another", "another-said-in-the-stream"])
async def test_a_subscription_in_the_hub_is_asked_and_its_refusal_heals_the_chat(
    tmp_path, monkeypatch, mock_llm_upstream, account, stream,
):
    """MH-CODEX-MOVE-004."""
    same_account = account == "same"
    source = _subscription()
    service = _service(tmp_path, sources=[source])
    service.now = lambda: datetime.now(timezone.utc)
    model = _canonicalize_fixed_test_routes(service)["codex"]

    with (
        chatgpt_subscription(
            tmp_path, mock_llm_upstream.url, refuses=lambda body: not same_account and _carries(body),
            in_stream=account == "another-said-in-the-stream",
        ) as vendor,
        _isolated_engine_adapter(tmp_path, monkeypatch, extra_engine_env={"SSL_CERT_FILE": str(vendor.cert)}) as adapter,
    ):
        store = adapter.state_store
        source.credential_ref = store.bind_oauth_credential(source.id, source.vendor, "codex-fixture.json")
        prefix = store.credential_metadata(source.credential_ref)["prefix"]
        store.write_oauth_auth_file("codex-fixture.json", {**vendor.grant, "prefix": prefix})
        service.adapter = adapter
        client = EngineClient(await asyncio.to_thread(adapter.supervisor.ensure_running))
        # Whatever the pinned engine offers on this plan; its list moves with the engine, not with Avibe's menu.
        offered = await asyncio.to_thread(
            _await, lambda: sorted(name for name in client.list_model_ids() if name.startswith(f"{prefix}/gpt-") and "image" not in name),
            what="the subscription's models")
        served = offered[-1].removeprefix(f"{prefix}/")
        _configure_protocol(mock_llm_upstream, "openai_responses", models=[{"id": served}])
        config = service.store.load()
        config.sources[0].models[0].id = served
        config.sources[0].credential_ref = source.credential_ref
        config.agents["codex"].routes[model] = ModelHubRouteConfig(hops=(ModelHubRouteHopConfig(source.id, served),))
        gateway = ModelHubTurnGateway(service)
        router = ModelHubRuntimeRouter(service=service, turn_gateway=gateway)
        try:
            for turn in ("first", "second"):
                launch = await router.resolve("codex", model, process_scope="fixture", turn_id=turn)
                async with aiohttp.ClientSession() as program, program.post(
                    f"{launch.gateway_base_url}/v1/responses",
                    headers={"Authorization": f"Bearer {launch.gateway_token}",
                             "x-codex-turn-metadata": json.dumps(launch.gateway_request_metadata)},
                    json={"model": launch.runtime_model, "input": [BEFORE, BLOCK, AFTER], "stream": stream},
                ) as response:
                    answer = await response.text()
                    assert response.status == 200, (answer, vendor.errors, vendor.others)
        finally:
            await gateway.close()

    # Asked once with the history. If it is another account's, once more without it, and then never with it again.
    assert [_carries(body) for body in vendor.bodies] == ([True, True] if same_account else [True, False, False])
    assert vendor.refused == (0 if same_account else 1) and not vendor.errors
    assert ["Avibe: this chat moved" in json.dumps(body) for body in vendor.bodies] == [not _carries(body) for body in vendor.bodies]
    assert service.store.load().sources[0].state_for(served).status == "standby"
