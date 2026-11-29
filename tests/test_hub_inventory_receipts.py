import asyncio
import threading
from dataclasses import replace

import pytest

from core.handlers.model_hub.adapter import ApiKeyModelsCheck, DiscoveredModel
from core.handlers.model_hub.inventory_receipts import InventoryReceipts
from tests.test_model_hub_background_discovery import ListingAdapter, _background, _hub_source


@pytest.mark.parametrize("damage", ["missing", "corrupt"])
def test_only_a_later_complete_read_of_that_grant_can_replace_its_receipt(tmp_path, damage):
    receipts = InventoryReceipts(tmp_path)
    a, b = _hub_source("src_receipta"), _hub_source("src_receiptb")
    successor = replace(a, credential_generation="vp_" + "a" * 32)
    x, y = DiscoveredModel(id="listed-x"), DiscoveredModel(id="listed-y")

    async def run():
        old = receipts.ticket()
        await receipts.publish(a, receipts.ticket(), [x])
        assert receipts.publish(a, old, [y]) is None
        assert receipts.publish(a, receipts.ticket(), [DiscoveredModel(id="")]) is None
        assert receipts.read(a) == (x.id,)
        assert receipts.read(successor) is None  # even the same handle is not the same grant
        await receipts.publish(successor, receipts.ticket(), [y])
        await receipts.publish(a, receipts.ticket(), [x])
        assert receipts.read(successor) == (y.id,)
        path = receipts._path(a)
        if damage == "missing":
            path.unlink()
        else:
            path.write_bytes(b"{truncated")
        await receipts.publish(b, receipts.ticket(), [])
        restarted = InventoryReceipts(tmp_path)
        assert restarted.read(a) is None
        assert restarted.read(b) == ()
        assert restarted.read(successor) == (y.id,)
        if damage == "corrupt":
            assert path.read_bytes() == b"{truncated"

    asyncio.run(run())


@pytest.mark.parametrize("renewed", [False, True], ids=["same-generation", "new-generation-same-handle"])
def test_late_background_read_cannot_reverse_newer_manual_observation(tmp_path, monkeypatch, renewed):
    source = _hub_source("src_racegrant", ())
    service, store, adapter, _ = _background(tmp_path, [source])

    async def run():
        entered, release = asyncio.Event(), asyncio.Event()

        async def listing(*args, start_engine=True):
            if not start_engine:
                entered.set()
                await release.wait()
                return (DiscoveredModel(id="old-only"),)
            return (DiscoveredModel(id="new-only"),)

        monkeypatch.setattr(adapter, "discover_models", listing)
        pending = asyncio.create_task(service._refresh_listed_source_in_background(source.id))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            if renewed:
                updated = service._clone_config(store.load())
                updated.sources[0].credential_generation = "vp_" + "b" * 32
                store.save(updated)
            await service.refresh_source(source.id)
        finally:
            release.set()
            await asyncio.wait_for(pending, 2)
        await service.inventory_receipts.drain()
        assert service.inventory_receipts.read(store.load().sources[0]) == ("new-only",)
        if renewed:
            assert service.inventory_receipts.read(source) is None

    asyncio.run(run())


@pytest.mark.parametrize("older_finishes_first", [False, True])
def test_overlapping_manual_listings_commit_the_newer_result(tmp_path, monkeypatch, older_finishes_first):
    from core.handlers.model_hub.service import ModelHubError

    source = _hub_source("src_manualrace", ())
    service, store, adapter, _ = _background(tmp_path, [source])

    async def run():
        gates = [(asyncio.Event(), asyncio.Event()) for _ in range(2)]
        calls = iter(enumerate(gates))

        async def listing(*args, **kwargs):
            index, (entered, release) = next(calls)
            entered.set()
            await release.wait()
            return (DiscoveredModel(id="old-only"),) if index == 0 else ()

        monkeypatch.setattr(adapter, "discover_models", listing)
        tasks = []
        try:
            for entered, _ in gates:
                tasks.append(asyncio.create_task(service.refresh_source(source.id)))
                await asyncio.wait_for(entered.wait(), 2)
            first = 0 if older_finishes_first else 1
            gates[first][1].set()
            await asyncio.wait_for(tasks[first], 2)
            gates[1 - first][1].set()
            if older_finishes_first:
                await asyncio.wait_for(tasks[1], 2)
            else:
                with pytest.raises(ModelHubError) as stale:
                    await asyncio.wait_for(tasks[0], 2)
                assert stale.value.status == 409
        finally:
            for _, release in gates:
                release.set()
            await asyncio.gather(*tasks, return_exceptions=True)
        await service.inventory_receipts.drain()
        committed = store.load().sources[0]
        assert service.inventory_receipts.read(committed) == ()
        assert not any(row.id == "old-only" and not row.retired for row in committed.models)

    asyncio.run(run())


@pytest.mark.parametrize("proof", ["verified", "gated", "public"])
def test_key_setup_returns_while_postcommit_publication_is_blocked(tmp_path, monkeypatch, proof):
    from core.handlers.model_hub import inventory_receipts
    from config.v2_config import ModelHubModelConfig

    mid = "gpt-listed-only"
    service, store, adapter, _ = _background(tmp_path, [], ListingAdapter((mid,)))

    async def check(*args, **kwargs):
        return ApiKeyModelsCheck(authenticated=True if proof == "gated" else None, models=(DiscoveredModel(id=mid),))

    monkeypatch.setattr(adapter, "check_api_key_models", check)
    release = threading.Event()
    entered = threading.Event()
    write = inventory_receipts.write_state_document

    def blocked(path, data):
        assert store.load().sources
        entered.set()
        assert release.wait(4)
        write(path, data)

    monkeypatch.setattr(inventory_receipts, "write_state_document", blocked)

    async def run():
        try:
            await asyncio.wait_for(service.create_source({"kind": "api_key", "vendor": "openai", "protocol": "openai_responses",
                "key": "fixture-only", "models": [ModelHubModelConfig(id="manual-only", provenance="manual").to_payload()],
                "save_unverified": proof != "verified"}), 2)
            source, = store.load().sources
            if proof != "public":
                assert await asyncio.to_thread(entered.wait, 2)
            assert not service._mutation_lock.locked()
            assert service.inventory_receipts.read(source) is None
        finally:
            release.set()
            await service.inventory_receipts.drain()
        assert service.inventory_receipts.read(source) == (None if proof == "public" else (mid,))
        assert entered.is_set() == (proof != "public")
        if proof == "public":
            # A scheduled or explicit list from the same public endpoint does
            # not establish that the unverified key was accepted.
            await service._refresh_listed_source_in_background(source.id)
            await service.refresh_source(source.id)
            await service.inventory_receipts.drain()
            assert service.inventory_receipts.read(store.load().sources[0]) is None

    asyncio.run(run())
