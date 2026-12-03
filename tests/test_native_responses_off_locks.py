"""OFF contract: instrument the ordinary HTTP request through the real local engine adapter."""

from collections import Counter
import asyncio

import aiohttp
import pytest

from core.handlers.model_hub.turn_gateway import ModelHubTurnGateway
from modules.agents.model_hub import ModelHubRuntimeRouter
from tests.test_model_hub_l3 import _source
from tests.test_model_hub_runtime import _fixture_supervisor
from tests.test_model_hub_vibey_consumer import _vibey_service
from vibe.model_hub_runtime.adapter import CLIProxyEngineAdapter


@pytest.mark.asyncio
async def test_off_ordinary_post_has_master_lock_and_authority_read_counts(tmp_path, monkeypatch):
    supervisor, store = _fixture_supervisor(tmp_path / "synthetic-engine")
    source = _source("src_offfixture", "Fixture")
    source.credential_ref = store.store_api_key("synthetic-only", vendor="openai", protocol="openai_responses")
    service = _vibey_service(tmp_path, [source])
    service.adapter = CLIProxyEngineAdapter(supervisor=supervisor)
    gateway = ModelHubTurnGateway(service)
    router = ModelHubRuntimeRouter(service=service, turn_gateway=gateway)
    try:
        await service._ensure_engine_synced()
        await asyncio.to_thread(supervisor.ensure_running)
        hop = await router.resolve_hop("menu-alias", process_scope="vibey:ordinary", turn_id="turn_ordinary")
        assert "native_responses_grant" not in hop
        counts = Counter()

        class CountLock:
            def __init__(self, wrapped, name):
                self.wrapped, self.name = wrapped, name

            def __enter__(self):
                counts[self.name] += 1
                return self.wrapped.__enter__()

            def __exit__(self, *args):
                return self.wrapped.__exit__(*args)

            def acquire(self, *args, **kwargs):
                counts[self.name] += 1
                return self.wrapped.acquire(*args, **kwargs)

            def __getattr__(self, attr):
                return getattr(self.wrapped, attr)

        def count_async(lock, key):
            orig = lock.acquire

            async def acquire():
                counts[key] += 1
                return await orig()

            monkeypatch.setattr(lock, "acquire", acquire)

        def count_sync(owner, attr, key):
            orig = getattr(owner, attr)

            def call(*args, **kwargs):
                counts[key] += 1
                return orig(*args, **kwargs)

            monkeypatch.setattr(owner, attr, call)

        monkeypatch.setattr(gateway.correlation, "_lock", CountLock(gateway.correlation._lock, "registry"))
        count_async(service._mutation_lock, "mutation")
        count_async(service.adapter._routing_lock, "routing")
        count_sync(service.store, "load", "config")
        count_sync(service.revocations, "list", "revocations")
        count_sync(service.adapter, "_acquire_transport", "transport")
        for attr in ("native_route", "native_route_current"):
            if hasattr(supervisor, attr):  # the same measurement also runs on the merge base
                count_sync(supervisor, attr, attr)
        if hasattr(gateway, "_native"):
            from vibe.model_hub_runtime.native_responses_projection import QUALIFIED_NATIVE_MANIFESTS

            assert not QUALIFIED_NATIVE_MANIFESTS
            for attr in ("_exchange", "_witness", "_source", "_read_authority_config"):
                if hasattr(gateway._native, attr):
                    count_sync(gateway._native, attr, attr)
        async with aiohttp.ClientSession() as client:
            async with client.post(
                hop["base_url"] + "/responses",
                headers={"Authorization": "Bearer " + hop["token"], **hop["request_headers"]},
                json={
                    "model": hop["runtime_model"],
                    "stream": False,
                    "store": False,
                    "input": [{"role": "user", "content": "test"}],
                },
            ) as response:
                assert response.status == 200, (response.status, await response.text())
                await response.read()
        # Frozen at the PR merge base with this same synthetic engine + HTTP exchange.
        assert dict(counts) == dict(registry=12, mutation=4, routing=2, transport=1, config=8, revocations=2)
    finally:
        await gateway.close()
        await asyncio.to_thread(supervisor.stop)
