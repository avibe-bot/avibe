"""Focused contract and performance-regression tests for Model Hub quota & usage reads.

Covers the four optimization boundaries introduced for Model Hub quota/usage:
1. `load_price_table` parsed-catalog & PriceTable caching with atomic-catalog,
   in-place override, and stale-TTL invalidation.
2. `BoundedUsageLedger` content-validated read cache with copy-on-write
   isolation across overlays/writes/external edits and degraded-read bypass.
3. `SubscriptionQuotaCache` credential-free persisted last-good snapshots
   (strictly excluding reset cards and account digests) and non-forced
   stale-while-revalidate bounded wait vs synchronous forced refresh.
4. `ModelHubService.quota_summary` single config load per read and persisted
   cache eviction on `forget`.
"""

from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest
from jsonschema import Draft7Validator

from core.handlers.model_hub import pricing, quota
from core.handlers.model_hub.pricing import PRICE_OVERRIDE_FILENAME, load_price_table
from core.handlers.model_hub.quota import (
    QUOTA_REFRESH_INTERVAL,
    QuotaSourceRef,
    SubscriptionQuotaCache,
)
from core.handlers.model_hub.service import ModelHubError
from core.handlers.model_hub.stream_wire import ProtocolUsageReport
from core.handlers.model_hub.usage import BoundedUsageLedger, UsageCall
from tests.scenario_harness.model_hub import (
    MemoryModelHubStore,
    ModelHubScenarioAdapter,
    config_with_sources,
    service_for,
    source,
)
from tests.test_model_hub_quota import QUOTA_SCHEMA
from vibe import models_dev_catalog

NOW = datetime(2026, 12, 12, 10, 0, tzinfo=timezone.utc)
WINDOW = {
    "id": "five_hour",
    "kind": "session",
    "label": "five_hour",
    "used_pct": 25.0,
    "window_seconds": 18000,
    "resets_at": "2026-12-12T15:00:00Z",
}
UPDATED_WINDOW = {**WINDOW, "used_pct": 42.5}
CLAUDE = QuotaSourceRef("src_claude", "anthropic", "cred_a", "Claude Max", "alex@example.com")
CODEX = QuotaSourceRef("src_codex", "openai", "cred_b", "ChatGPT Pro", None)
ACCOUNT_HASH = "a" * 64
RESET_CARDS_OK = {
    "state": "ok",
    "lock": None,
    "cards": [
        {
            "kind": "session",
            "count": 2,
            "usable": True,
            "blocked": None,
            "stated": True,
            "blocked_until": None,
            "expires_at": "2090-01-01T00:00:00Z",
        }
    ],
}


def _write_models_dev_cache(path: Path, *, opus_input: float, fetched_at: float) -> None:
    payload = {
        "fetched_at": fetched_at,
        "url": models_dev_catalog._models_dev_url(),
        "catalog": {
            "anthropic": {
                "models": {
                    "claude-opus-5": {
                        "cost": {"input": opus_input, "output": 25, "cache_read": 0.5, "cache_write": 6.25}
                    }
                }
            }
        },
    }
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload), encoding="utf-8")
    tmp.replace(path)


def test_load_price_table_reuses_parsed_catalog_and_invalidates_on_catalog_or_override_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Default `load_price_table` parses models_dev_catalog.json once while unchanged,
    invalidates on in-place same-length override edits or atomic catalog replacement,
    and still schedules background refresh when the cached catalog is past TTL.
    """

    cache_file = tmp_path / "models_dev_catalog.json"
    _write_models_dev_cache(cache_file, opus_input=5.0, fetched_at=time.time())
    monkeypatch.setattr(models_dev_catalog, "_cache_path", lambda: cache_file)

    bg_refreshes: list[bool] = []
    monkeypatch.setattr(models_dev_catalog, "_refresh_in_background", lambda **_: bg_refreshes.append(True) or True)

    read_calls = 0
    real_read_cache = models_dev_catalog._read_cache

    def counting_read_cache(**kwargs):
        nonlocal read_calls
        read_calls += 1
        return real_read_cache(**kwargs)

    monkeypatch.setattr(models_dev_catalog, "_read_cache", counting_read_cache)

    first = load_price_table(tmp_path)
    second = load_price_table(tmp_path)
    assert first is second
    assert first.price("claude-opus-5").input == 5.0
    assert read_calls == 1

    # Editing overrides updates prices immediately without re-parsing the catalog.
    override_file = tmp_path / PRICE_OVERRIDE_FILENAME
    override_file.write_text(json.dumps({"models": {"claude-opus-5": {"input": 3, "output": 4}}}), encoding="utf-8")
    third = load_price_table(tmp_path)
    assert third.price("claude-opus-5").input == 3.0
    assert read_calls == 1

    # Same-length in-place overwrite of overrides still invalidates via content digest.
    override_file.write_text(json.dumps({"models": {"claude-opus-5": {"input": 7, "output": 4}}}), encoding="utf-8")
    fourth = load_price_table(tmp_path)
    assert fourth.price("claude-opus-5").input == 7.0
    assert read_calls == 1

    # Atomic catalog replacement invalidates parsed catalog cache.
    override_file.unlink()
    _write_models_dev_cache(cache_file, opus_input=9.0, fetched_at=time.time())
    fifth = load_price_table(tmp_path)
    assert fifth.price("claude-opus-5").input == 9.0
    assert read_calls == 2

    # A stale cached catalog still triggers background refresh on cache hit.
    stale_fetched_at = time.time() - models_dev_catalog.MODELS_DEV_CACHE_TTL_SECONDS - 60
    _write_models_dev_cache(cache_file, opus_input=9.0, fetched_at=stale_fetched_at)
    bg_refreshes.clear()
    load_price_table(tmp_path)
    load_price_table(tmp_path)
    assert len(bg_refreshes) == 2


def test_usage_ledger_read_cache_serves_repeated_reads_and_invalidates_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`BoundedUsageLedger` reuses normalized rows across repeated reads without re-running
    `json.loads`, isolates cached rows from mutations and overlays, invalidates on writes
    and same-length in-place edits, and never caches degraded files.
    """

    path = tmp_path / "model_hub_usage.json"
    ledger = BoundedUsageLedger(path, now=lambda: NOW)
    usage = ProtocolUsageReport.of(input_tokens=1000, cached_input_tokens=200, output_tokens=500)
    ledger.record_many([UsageCall("src_a", "claude-opus-5", usage, NOW)])

    loads_calls = 0
    real_loads = json.loads

    def counting_loads(*args, **kwargs):
        nonlocal loads_calls
        loads_calls += 1
        return real_loads(*args, **kwargs)

    monkeypatch.setattr("core.handlers.model_hub.usage.json.loads", counting_loads)

    s1 = ledger.summary(days=30, now=NOW)
    s2 = ledger.summary(days=60, now=NOW)
    r1 = ledger.report(window="30d", now=NOW)
    assert s1["totals"]["requests"] == 1
    assert s2["totals"]["requests"] == 1
    assert r1["totals"]["requests"] == 1
    assert loads_calls == 1

    # Mutating rows returned from `window()` must not corrupt the cached ledger.
    rows = ledger.window(days=30, now=NOW)
    rows[0]["requests"] = 999999
    if isinstance(rows[0].get("hours"), list) and rows[0]["hours"]:
        rows[0]["hours"][0]["requests"] = 999999
    assert ledger.summary(days=30, now=NOW)["totals"]["requests"] == 1
    assert loads_calls == 1

    # Buffered overlay must project cleanly without mutating the cached on-disk rows.
    ledger.buffer_many([UsageCall("src_a", "claude-opus-5", usage, NOW)])
    assert ledger.summary(days=30, now=NOW)["totals"]["requests"] == 2
    batch = ledger.begin_buffered_flush()
    ledger.commit_buffered_flush(batch)
    assert ledger.summary(days=30, now=NOW)["totals"]["requests"] == 2
    assert loads_calls == 2  # one parse after commit_buffered_flush invalidated the cache

    # Same-length in-place external edit must invalidate via content digest.
    raw = path.read_text(encoding="utf-8")
    edited = raw.replace('"requests":2', '"requests":5', 1)
    assert len(edited) == len(raw)
    path.write_text(edited, encoding="utf-8")
    assert ledger.summary(days=30, now=NOW)["totals"]["requests"] == 5
    assert loads_calls == 3

    # Corrupt/degraded file must never be cached.
    path.write_text("{corrupt", encoding="utf-8")
    assert ledger.summary(days=30, now=NOW)["totals"]["requests"] == 0
    assert ledger.summary(days=30, now=NOW)["totals"]["requests"] == 0
    assert loads_calls == 5


async def test_quota_cache_persists_last_good_windows_across_restart_and_never_persists_reset_cards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Persisted quota cache serves last-good windows quickly after restart while a slow vendor
    refreshes in the background, never persists reset cards or account digests, rejects a changed
    `credential_ref`, and degrades cleanly on corrupt disk files.
    """

    cache_path = tmp_path / "model_hub_quota_cache.json"
    monkeypatch.setattr(quota, "QUOTA_STALE_REFRESH_WAIT_SECONDS", 0.03)
    clock = [NOW]

    async def initial_fetch(source_id, vendor, credential_ref):
        return {
            "plan": "max_20x",
            "windows": [WINDOW],
            "reset_cards": RESET_CARDS_OK,
            "reset_card_account": ACCOUNT_HASH,
        }

    first_cache = SubscriptionQuotaCache(initial_fetch, now=lambda: clock[0], cache_path=cache_path)
    first_summary = await first_cache.summary([CLAUDE])
    Draft7Validator(QUOTA_SCHEMA).validate(first_summary)
    assert first_summary["sources"][0]["state"] == "ok"
    assert first_summary["sources"][0]["reset_cards"]["state"] == "ok"

    # Disk file is credential-free and never carries reset cards or account digests.
    persisted_text = cache_path.read_text(encoding="utf-8")
    assert ACCOUNT_HASH not in persisted_text
    assert "reset_cards" not in persisted_text
    assert "alex@example.com" not in persisted_text

    # Simulate restart with a slow vendor (takes well over the stale grace window).
    release = asyncio.Event()
    restarted_calls: list[str] = []

    async def slow_fetch(source_id, vendor, credential_ref):
        restarted_calls.append(source_id)
        await release.wait()
        return {
            "plan": "max_20x",
            "windows": [UPDATED_WINDOW],
            "reset_cards": RESET_CARDS_OK,
            "reset_card_account": ACCOUNT_HASH,
        }

    restarted = SubscriptionQuotaCache(slow_fetch, now=lambda: clock[0], cache_path=cache_path)
    t0 = time.monotonic()
    warm_from_disk = await restarted.summary([CLAUDE])
    elapsed = time.monotonic() - t0
    Draft7Validator(QUOTA_SCHEMA).validate(warm_from_disk)

    assert elapsed < 0.5
    assert warm_from_disk["pending"] == ["src_claude"]
    assert restarted_calls == ["src_claude"]
    row = warm_from_disk["sources"][0]
    assert row["state"] == "ok"
    assert row["plan"] == "max_20x"
    assert row["windows"] == [WINDOW]
    # Reset cards are never restored from disk: unread until a live vendor read lands.
    assert row["reset_cards"] == {"state": "unread", "lock": None, "cards": []}
    assert restarted.card_reading(CLAUDE) is None
    assert restarted.card_account(CLAUDE) is None

    # Once the background vendor refresh lands, the next read returns live windows and cards.
    release.set()
    for _ in range(10):
        await asyncio.sleep(0.01)
        settled = await restarted.summary([CLAUDE])
        if "pending" not in settled:
            break
    assert "pending" not in settled
    assert settled["sources"][0]["windows"] == [UPDATED_WINDOW]
    assert settled["sources"][0]["reset_cards"]["state"] == "ok"
    assert restarted.card_reading(CLAUDE) is not None

    # A changed credential_ref must ignore the old grant's persisted snapshot.
    rebound = QuotaSourceRef("src_claude", "anthropic", "cred_new", "Claude Max", None)
    rebound_calls: list[str] = []

    async def rebound_fetch(source_id, vendor, credential_ref):
        rebound_calls.append(credential_ref)
        return {"plan": "pro", "windows": [WINDOW]}

    restarted_rebound = SubscriptionQuotaCache(rebound_fetch, now=lambda: clock[0], cache_path=cache_path)
    rebound_summary = await restarted_rebound.summary([rebound])
    assert rebound_calls == ["cred_new"]
    assert rebound_summary["sources"][0]["plan"] == "pro"

    # Corrupt cache file degrades silently to empty without failing the read.
    cache_path.write_text("{not valid json", encoding="utf-8")
    corrupt_cache = SubscriptionQuotaCache(rebound_fetch, now=lambda: clock[0], cache_path=cache_path)
    recovered = await corrupt_cache.summary([rebound])
    assert recovered["sources"][0]["state"] == "ok"

    # Unhashable window fields (e.g. `kind: []` / `kind: {}`), boolean version,
    # and escaped lone surrogates must also degrade cleanly on summary and flush_persisted.
    for bad_payload in (
        json.dumps({
            "version": 1,
            "entries": {
                "src_claude": {
                    "credential_ref": "cred_new",
                    "plan": "pro",
                    "fetched_at": "2026-12-12T10:00:00Z",
                    "windows": [{**WINDOW, "kind": []}],
                }
            },
        }),
        json.dumps({
            "version": 1,
            "entries": {
                "src_claude": {
                    "credential_ref": "cred_new",
                    "plan": "pro",
                    "fetched_at": "2026-12-12T10:00:00Z",
                    "windows": [{**WINDOW, "kind": {}}],
                }
            },
        }),
        json.dumps({"version": True, "entries": {}}),
        '{"version":1,"entries":{"src_claude":{"credential_ref":"cred_new","plan":"\\uD800","fetched_at":"2026-12-12T10:00:00Z","windows":[]}}}',
    ):
        cache_path.write_text(bad_payload, encoding="utf-8")
        degraded_cache = SubscriptionQuotaCache(rebound_fetch, now=lambda: clock[0], cache_path=cache_path)
        degraded_cache.forget("src_claude")
        await degraded_cache.flush_persisted()
        cache_path.write_text(bad_payload, encoding="utf-8")
        degraded_cache = SubscriptionQuotaCache(rebound_fetch, now=lambda: clock[0], cache_path=cache_path)
        degraded_summary = await degraded_cache.summary([rebound])
        assert degraded_summary["sources"][0]["state"] == "ok"


async def test_quota_stale_while_revalidate_keeps_forced_refresh_synchronous(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When a cached snapshot is older than `QUOTA_REFRESH_INTERVAL`, non-forced reads return
    the cached snapshot within `QUOTA_STALE_REFRESH_WAIT_SECONDS` with `pending`, while
    `force=True` waits synchronously up to `QUOTA_READ_DEADLINE_SECONDS`.
    """

    monkeypatch.setattr(quota, "QUOTA_STALE_REFRESH_WAIT_SECONDS", 0.03)
    clock = [NOW]
    gate = asyncio.Event()
    gate.set()
    version = [1]

    async def fetch(source_id, vendor, credential_ref):
        await gate.wait()
        return {"plan": "max", "windows": [{**WINDOW, "used_pct": float(version[0] * 10)}]}

    cache = SubscriptionQuotaCache(fetch, now=lambda: clock[0])
    first = await cache.summary([CLAUDE])
    assert first["sources"][0]["windows"][0]["used_pct"] == 10.0

    # Advance past the 5-minute refresh interval and make the vendor slow.
    clock[0] += QUOTA_REFRESH_INTERVAL
    version[0] = 2
    gate.clear()

    t0 = time.monotonic()
    swr = await cache.summary([CLAUDE], force=False)
    elapsed = time.monotonic() - t0
    assert elapsed < 0.5
    assert swr["pending"] == ["src_claude"]
    assert swr["sources"][0]["state"] == "ok"
    assert swr["sources"][0]["windows"][0]["used_pct"] == 10.0

    # Let the background refresh finish; cache updates in place.
    gate.set()
    for _ in range(10):
        await asyncio.sleep(0.01)
        after = await cache.summary([CLAUDE])
        if "pending" not in after:
            break
    assert after["sources"][0]["windows"][0]["used_pct"] == 20.0

    # Forced refresh waits for a slow vendor (beyond the stale SWR grace window).
    clock[0] += QUOTA_REFRESH_INTERVAL
    version[0] = 3
    gate.clear()

    async def release_soon():
        await asyncio.sleep(0.08)
        gate.set()

    releaser = asyncio.create_task(release_soon())
    forced = await cache.summary([CLAUDE], force=True)
    await releaser
    assert "pending" not in forced
    assert forced["sources"][0]["windows"][0]["used_pct"] == 30.0


async def test_quota_summary_loads_config_once_and_persists_forget_across_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`ModelHubService.quota_summary` loads `store.load()` only once per call, and
    forgetting a source flushes its removal to disk so a restart never resurrects it.
    """

    monkeypatch.setenv("VIBE_MODEL_HUB_ENABLED", "1")
    cfg = config_with_sources([source("src_max", ["claude-opus-5"], kind="subscription")])

    class CountingStore(MemoryModelHubStore):
        def __init__(self, initial):
            super().__init__(initial)
            self.load_count = 0

        def load(self):
            self.load_count += 1
            return super().load()

    class QuotaAdapter(ModelHubScenarioAdapter):
        async def subscription_quota(self, source_id, vendor, credential_ref):
            return {"plan": "max_20x", "windows": [WINDOW]}

    store = CountingStore(cfg)
    svc = service_for(tmp_path, store, QuotaAdapter(), now=lambda: NOW)
    svc.price_table = lambda: pricing.PriceTable(
        catalog={"anthropic": {"models": {"claude-opus-5": {"cost": {"input": 5, "output": 25}}}}},
        vendor_map={"families": [{"prefix": "claude-", "vendor_id": "anthropic"}]},
        overrides={},
        price_table_date="2026-12-12",
    )

    store.load_count = 0
    summary = await svc.quota_summary()
    assert summary["sources"][0]["state"] == "ok"
    assert store.load_count == 1

    # Persisted cache file now holds src_max; forgetting + flushing evicts it from disk.
    cache_file = svc.events.path.parent / "model_hub_quota_cache.json"
    assert "src_max" in json.loads(cache_file.read_text(encoding="utf-8"))["entries"]
    svc.quota.forget("src_max")
    await svc.quota.flush_persisted()
    assert "src_max" not in json.loads(cache_file.read_text(encoding="utf-8"))["entries"]


async def test_quota_cache_invalidates_same_handle_reauth_via_credential_generation_and_retries_write_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P0: Same-handle OAuth re-authentication bumps `credential_generation`; a persisted
    snapshot from generation 1 must never be served for generation 2, and a failed cache
    write restores `_persist_dirty` so the next read retries persistence.
    """

    cache_path = tmp_path / "model_hub_quota_cache.json"
    monkeypatch.setattr(quota, "QUOTA_STALE_REFRESH_WAIT_SECONDS", 0.03)
    clock = [NOW]

    gen1 = QuotaSourceRef("src_claude", "anthropic", "cred_same", "Claude", None, credential_generation="gen_1")
    gen2 = QuotaSourceRef("src_claude", "anthropic", "cred_same", "Claude", None, credential_generation="gen_2")

    async def fetch_gen1(source_id, vendor, credential_ref):
        return {"plan": "max_20x", "windows": [WINDOW]}

    c1 = SubscriptionQuotaCache(fetch_gen1, now=lambda: clock[0], cache_path=cache_path)
    await c1.summary([gen1])
    stored = json.loads(cache_path.read_text(encoding="utf-8"))["entries"]["src_claude"]
    assert stored["credential_generation"] == "gen_1"

    # Restart with same credential_ref but new credential_generation and a slow fetch:
    # must NOT serve gen1's windows via SWR; must wait for gen2's live read.
    async def fetch_gen2(source_id, vendor, credential_ref):
        await asyncio.sleep(0.06)
        return {"plan": "pro", "windows": [UPDATED_WINDOW]}

    c2 = SubscriptionQuotaCache(fetch_gen2, now=lambda: clock[0], cache_path=cache_path)
    res = await c2.summary([gen2])
    assert "pending" not in res
    assert res["sources"][0]["plan"] == "pro"
    assert res["sources"][0]["windows"] == [UPDATED_WINDOW]

    # A failed disk write on forget/flush must restore _persist_dirty so the next summary retries.
    fail_once = [True]
    real_write = quota.write_state_document

    def flaky_write(path, payload, **kwargs):
        if fail_once[0]:
            fail_once[0] = False
            raise OSError("disk temporarily unavailable")
        real_write(path, payload, **kwargs)

    monkeypatch.setattr(quota, "write_state_document", flaky_write)
    c2.forget("src_claude")
    await c2.flush_persisted()
    # Still on disk because write failed; next summary retries and persists the eviction.
    assert "src_claude" in json.loads(cache_path.read_text(encoding="utf-8"))["entries"]
    await c2.summary([])
    assert "src_claude" not in json.loads(cache_path.read_text(encoding="utf-8"))["entries"]


async def test_delete_source_evicts_source_from_memory_and_persisted_quota_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1: Deleting a Source cancels any in-flight quota refresh for it and evicts it
    from both in-memory entries and `model_hub_quota_cache.json`.
    """

    monkeypatch.setenv("VIBE_MODEL_HUB_ENABLED", "1")
    monkeypatch.setattr(quota, "QUOTA_STALE_REFRESH_WAIT_SECONDS", 0.02)
    source_id = "src_max00001"
    cfg = config_with_sources([source(source_id, ["claude-opus-5"], kind="subscription")])
    clock = [NOW]
    gate = asyncio.Event()
    gate.set()
    cancelled = asyncio.Event()

    class DeletingQuotaAdapter(ModelHubScenarioAdapter):
        async def subscription_quota(self, sid, vendor, credential_ref):
            try:
                await gate.wait()
            except asyncio.CancelledError:
                cancelled.set()
                raise
            return {"plan": "max_20x", "windows": [WINDOW]}

    svc = service_for(tmp_path, MemoryModelHubStore(cfg), DeletingQuotaAdapter(), now=lambda: clock[0])
    svc.price_table = lambda: pricing.PriceTable(
        catalog={"anthropic": {"models": {"claude-opus-5": {"cost": {"input": 5, "output": 25}}}}},
        vendor_map={"families": [{"prefix": "claude-", "vendor_id": "anthropic"}]},
        overrides={},
        price_table_date="2026-12-12",
    )

    await svc.quota_summary()
    cache_file = svc.events.path.parent / "model_hub_quota_cache.json"
    assert source_id in json.loads(cache_file.read_text(encoding="utf-8"))["entries"]

    # Kick off a slow background SWR refresh, then delete the source.
    clock[0] += QUOTA_REFRESH_INTERVAL
    gate.clear()
    swr = await svc.quota_summary()
    assert swr["pending"] == [source_id]
    # The adapter signals cancellation before the refresh exits. Observe completion
    # after the cache's already-registered cleanup callback has run.
    refresh = svc.quota._entries[source_id].task
    assert refresh is not None
    finished = asyncio.Event()
    refresh.add_done_callback(lambda _: finished.set())

    # Confirm the guard plan and delete the source through the real delete_source boundary.
    with pytest.raises(ModelHubError) as guard:
        await svc.delete_source(source_id)
    assert guard.value.status == 409
    await svc.delete_source(
        source_id,
        force=True,
        confirmed_remove_hops=guard.value.data["would_remove_hops"],
        confirmed_interruptions=guard.value.data["would_interrupt"],
    )
    await asyncio.wait_for(finished.wait(), timeout=2.0)
    assert cancelled.is_set() and refresh.cancelled()
    assert source_id not in svc.quota._entries
    assert source_id not in json.loads(cache_file.read_text(encoding="utf-8"))["entries"]
    assert not svc.quota._tasks


async def test_quota_cache_close_drains_active_tasks_before_adapter_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1: `ModelHubService.stop()` cancels and drains active background quota tasks
    before calling `adapter.stop()`.
    """

    monkeypatch.setenv("VIBE_MODEL_HUB_ENABLED", "1")
    monkeypatch.setattr(quota, "QUOTA_STALE_REFRESH_WAIT_SECONDS", 0.02)
    cfg = config_with_sources([source("src_max", ["claude-opus-5"], kind="subscription")])
    clock = [NOW]
    gate = asyncio.Event()
    gate.set()
    order: list[str] = []

    class ShutdownAdapter(ModelHubScenarioAdapter):
        async def subscription_quota(self, source_id, vendor, credential_ref):
            try:
                await gate.wait()
            except asyncio.CancelledError:
                order.append("quota_cancelled")
                raise
            return {"plan": "max_20x", "windows": [WINDOW]}

        async def stop(self):
            order.append("adapter_stop")

    svc = service_for(tmp_path, MemoryModelHubStore(cfg), ShutdownAdapter(), now=lambda: clock[0])
    svc.price_table = lambda: pricing.PriceTable(
        catalog={}, vendor_map={}, overrides={}, price_table_date=None
    )

    await svc.quota_summary()
    clock[0] += QUOTA_REFRESH_INTERVAL
    gate.clear()
    swr = await svc.quota_summary()
    assert swr["pending"] == ["src_max"]

    await svc.stop()
    assert order == ["quota_cancelled", "adapter_stop"]
    assert not svc.quota._tasks


async def test_quota_cache_rejects_symlinks_filters_written_windows_and_forgets_before_load(
    tmp_path: Path,
) -> None:
    """P1 & P2: Reading a symlinked quota cache degrades cleanly without following it;
    writing strips unexpected keys from windows; calling `forget()` before initial load
    still flushes eviction on the next `summary()`.
    """

    cache_path = tmp_path / "model_hub_quota_cache.json"
    secret_target = tmp_path / "target.json"
    secret_target.write_text(
        json.dumps({
            "version": 1,
            "entries": {
                "src_claude": {
                    "credential_ref": "cred_a",
                    "credential_generation": None,
                    "plan": "stolen_plan",
                    "fetched_at": "2026-12-12T10:00:00Z",
                    "windows": [WINDOW],
                }
            },
        }),
        encoding="utf-8",
    )
    cache_path.symlink_to(secret_target)

    async def dirty_fetch(source_id, vendor, credential_ref):
        return {
            "plan": "max_20x",
            "windows": [{**WINDOW, "unexpected_secret": "must-not-persist"}],
            "reset_cards": RESET_CARDS_OK,
            "reset_card_account": ACCOUNT_HASH,
        }

    # Symlink must be rejected on load (does not inherit "stolen_plan"); live fetch runs instead.
    cache = SubscriptionQuotaCache(dirty_fetch, now=lambda: NOW, cache_path=cache_path)
    summary = await cache.summary([CLAUDE])
    assert summary["sources"][0]["plan"] == "max_20x"

    # Replace symlink with a real persisted file via a clean fetch; unexpected window keys are never written.
    cache_path.unlink()
    clean_cache = SubscriptionQuotaCache(dirty_fetch, now=lambda: NOW, cache_path=cache_path)
    await clean_cache.summary([CLAUDE])
    persisted = json.loads(cache_path.read_text(encoding="utf-8"))
    assert "must-not-persist" not in json.dumps(persisted)
    assert persisted["entries"]["src_claude"]["windows"] == []

    # Persist a valid entry, then restart and call `forget()` BEFORE initial load runs.
    async def valid_fetch(source_id, vendor, credential_ref):
        return {"plan": "max_20x", "windows": [WINDOW]}

    c_seed = SubscriptionQuotaCache(valid_fetch, now=lambda: NOW, cache_path=cache_path)
    await c_seed.summary([CLAUDE])
    assert "src_claude" in json.loads(cache_path.read_text(encoding="utf-8"))["entries"]

    c_forget = SubscriptionQuotaCache(valid_fetch, now=lambda: NOW, cache_path=cache_path)
    c_forget.forget("src_claude")
    await c_forget.summary([])
    assert "src_claude" not in json.loads(cache_path.read_text(encoding="utf-8"))["entries"]


def test_load_price_table_does_not_poison_cache_on_vendor_map_error_and_freezes_internals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1 & P2: A transient `load_model_vendor_map()` error or empty map must not poison
    the parsed catalog cache; cached `PriceTable` internals are read-only and `_memo` is bounded.
    """

    cache_file = tmp_path / "models_dev_catalog.json"
    _write_models_dev_cache(cache_file, opus_input=5.0, fetched_at=time.time())
    monkeypatch.setattr(models_dev_catalog, "_cache_path", lambda: cache_file)

    # Keep vendor_file valid and unchanged on disk (same stat stamp across both calls),
    # and inject a transient OSError on the first read so the catalog_key is identical.
    vendor_file = tmp_path / "model_vendors.json"
    vendor_file.write_text(
        json.dumps({
            "schema_version": 1,
            "families": [{"prefix": "claude-", "vendor_id": "anthropic"}],
            "aggregators": [],
        }),
        encoding="utf-8",
    )
    monkeypatch.setattr(models_dev_catalog, "_vendor_map_path", lambda: vendor_file)

    fail_once = [True]
    real_read_text = Path.read_text

    def flaky_vendor_read(self: Path, *args, **kwargs):
        if self == vendor_file and fail_once[0]:
            fail_once[0] = False
            raise OSError("transient read error")
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", flaky_vendor_read)

    degraded = load_price_table(tmp_path)
    assert degraded.price("claude-opus-5") is None

    # Next call with the exact same file stat must NOT see a poisoned empty cache entry.
    recovered = load_price_table(tmp_path)
    assert recovered.price("claude-opus-5") is not None
    assert recovered.price("claude-opus-5").input == 5.0

    # Frozen internals cannot be mutated by callers.
    with pytest.raises(TypeError):
        recovered._prices["anthropic"] = {}  # type: ignore[index]
    with pytest.raises(TypeError):
        recovered._prices["anthropic"]["claude-opus-5"] = None  # type: ignore[index]
    with pytest.raises(TypeError):
        recovered._fees["claude_pro"] = 0.0  # type: ignore[index]
    with pytest.raises(TypeError):
        recovered._model_overrides["x"] = (None, None)  # type: ignore[index]
    with pytest.raises(TypeError):
        recovered._sources["src_x"] = pricing.SourcePlan()  # type: ignore[index]

    # Memoization stays bounded even under arbitrary model ID queries.
    for idx in range(pricing._MAX_MEMO_ENTRIES + 100):
        assert recovered.price(f"unlisted-model-{idx}") is None
    assert len(recovered._memo) <= pricing._MAX_MEMO_ENTRIES

