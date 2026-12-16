"""Focused contract and performance tests for Model Hub ledger coalescing.

Protects the Model Hub provenance read cache + opt-in write coalescing and
the lengthened usage ledger coalesce window:
1. ``BoundedProvenanceStore`` defaults to immediate durable writes
   (``coalesce_seconds=0.0``), preserves cross-instance visibility and
   monkeypatch compatibility, and serves warm reads without re-reading disk.
2. Coalesced ``BoundedProvenanceStore`` (``coalesce_seconds=15.0``) provides
   0-ms / 0-disk-I/O visibility for ``get`` / ``latest_for_model``, coalesces
   rapid ``put`` bursts into a single atomic rewrite, handles concurrent
   ``put``s arriving during an in-flight ``flush`` without losing records,
   preserves ``#5618`` settlement-wait semantics, and drains cleanly on
   ``ModelHubTurnGateway.close()`` and ``ModelHubService.stop()``.
3. ``UsageWriter`` uses a 30-second coalesce window while projecting buffered
   calls immediately to readers and flushing cleanly on ``drain()``.
"""

from __future__ import annotations

import asyncio
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.handlers.model_hub import provenance as provenance_mod
from core.handlers.model_hub import usage as usage_mod
from core.handlers.model_hub.events import BoundedEventLog
from core.handlers.model_hub.provenance import (
    PROVENANCE_WRITE_COALESCE_SECONDS,
    BoundedProvenanceStore,
    TurnCorrelationRegistry,
)
from core.handlers.model_hub.service import ModelHubService, create_default_service
from core.handlers.model_hub.service_usage_probe import _ModelHubUsageAndProbeMixin
from core.handlers.model_hub.turn_gateway import ModelHubTurnGateway
from core.handlers.model_hub.usage import BoundedUsageLedger, UsageWriter
from core.run_settlement import SETTLED_BY_TERMINAL_RESULT

NOW = datetime(2026, 12, 16, 4, 30, tzinfo=timezone.utc)


def _record(
    turn_id: str,
    *,
    backend: str = "claude",
    model_id: str = "claude-opus-5",
    source_id: str = "src_hub01",
) -> dict:
    return {
        "contract_version": 23,
        "turn_id": turn_id,
        "ts": "2026-12-16T04:30:00Z",
        "agent": backend,
        "requested_model_id": model_id,
        "outcome": "served",
        "failed_attempts": [{"source_id": "src_old", "reason": "rate_limited"}],
        "served": {
            "source_id": source_id,
            "configured_model_id": model_id,
            "channel": "hub",
        },
        "terminal_error": None,
        "canceled_attempt": None,
        "model_supply_state": None,
        "blockers": [],
    }


def test_default_provenance_store_persists_immediately_caches_warm_reads_and_detects_external_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "model_hub_turn_provenance.json"
    store = BoundedProvenanceStore(path)
    assert store.coalesce_seconds == 0.0

    disk_reads = 0
    real_read_with_stat = BoundedProvenanceStore._read_path_with_stat

    def counting_read(p: Path):
        nonlocal disk_reads
        disk_reads += 1
        return real_read_with_stat(p)

    monkeypatch.setattr(BoundedProvenanceStore, "_read_path_with_stat", staticmethod(counting_read))

    rec1 = _record("turn_imm_1")
    store.put(rec1)
    # Caller mutation after put() cannot corrupt stored record.
    rec1["served"]["source_id"] = "mutated_after_put"

    # Immediate durability: a separate instance sees it right away on disk.
    external = BoundedProvenanceStore(path)
    assert external.get("turn_imm_1")["served"]["source_id"] == "src_hub01"

    reads_after_put = disk_reads
    # Repeated warm get() and latest_for_model() hits perform zero disk reads.
    for _ in range(20):
        got = store.get("turn_imm_1")
        assert got is not None
        assert got["served"]["source_id"] == "src_hub01"
        # Caller mutation of returned copy cannot corrupt cache.
        got["served"]["source_id"] = "mutated_after_get"
        latest = store.latest_for_model("claude", "claude-opus-5")
        assert latest is not None
        assert latest["turn_id"] == "turn_imm_1"
    assert disk_reads == reads_after_put

    # External modification invalidates the cache via stat signature and reloads once.
    external.put(_record("turn_imm_2", source_id="src_ext02"))
    loaded = store.get("turn_imm_2")
    assert loaded is not None
    assert loaded["served"]["source_id"] == "src_ext02"
    reads_after_external = disk_reads
    assert reads_after_external > reads_after_put
    # Subsequent read is cached again.
    assert store.get("turn_imm_2")["served"]["source_id"] == "src_ext02"
    assert disk_reads == reads_after_external


def test_provenance_store_monkeypatched_io_bypasses_cache() -> None:
    backing: list[dict] = []
    read_calls = 0
    write_calls = 0
    store = BoundedProvenanceStore(None)  # type: ignore[arg-type]

    def fake_read() -> list[dict]:
        nonlocal read_calls
        read_calls += 1
        return list(backing)

    def fake_write(rows: list[dict]) -> None:
        nonlocal write_calls
        write_calls += 1
        backing[:] = rows

    store._read = fake_read  # type: ignore[method-assign]
    store._write = fake_write  # type: ignore[method-assign]

    store.put(_record("turn_mp_1"))
    assert write_calls == 1
    assert store.get("turn_mp_1")["turn_id"] == "turn_mp_1"
    assert store.latest_for_model("claude", "claude-opus-5")["turn_id"] == "turn_mp_1"
    assert read_calls == 3


def test_coalesced_provenance_store_batches_500_puts_into_one_write_with_immediate_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "model_hub_turn_provenance.json"
    # Pre-seed an older record on disk to verify cold-start preservation before any get().
    BoundedProvenanceStore(path).put(_record("turn_seed_0", model_id="claude-sonnet-5"))

    write_calls = 0
    real_write_doc = provenance_mod.write_state_document

    def counting_write(p: Path, payload, **kwargs):
        nonlocal write_calls
        write_calls += 1
        return real_write_doc(p, payload, **kwargs)

    monkeypatch.setattr(provenance_mod, "write_state_document", counting_write)

    read_calls = 0
    real_read_with_stat = BoundedProvenanceStore._read_path_with_stat

    def counting_read(p: Path):
        nonlocal read_calls
        read_calls += 1
        return real_read_with_stat(p)

    monkeypatch.setattr(BoundedProvenanceStore, "_read_path_with_stat", staticmethod(counting_read))

    store = BoundedProvenanceStore(
        path,
        max_entries=500,
        coalesce_seconds=PROVENANCE_WRITE_COALESCE_SECONDS,
    )
    try:
        for idx in range(500):
            store.put(_record(f"turn_burst_{idx:03d}"))

        # Zero atomic rewrites before flush; only the single cold-start load read disk.
        assert write_calls == 0
        assert read_calls == 1

        # Immediate 0-disk-I/O visibility for both get() and latest_for_model(),
        # including max_entries eviction of the oldest seed record.
        assert store.get("turn_seed_0") is None
        assert store.get("turn_burst_000")["turn_id"] == "turn_burst_000"
        assert store.get("turn_burst_499")["turn_id"] == "turn_burst_499"
        assert store.latest_for_model("claude", "claude-opus-5")["turn_id"] == "turn_burst_499"
        assert read_calls == 1
        assert write_calls == 0

        # A single flush persists all 500 records in 1 atomic write.
        assert store.flush() is True
        assert write_calls == 1
        # Second flush while clean is a no-op.
        assert store.flush() is False
        assert write_calls == 1

        # Fresh reader sees exact persisted contents.
        fresh = BoundedProvenanceStore(path)
        assert fresh.get("turn_seed_0") is None
        assert fresh.get("turn_burst_000")["turn_id"] == "turn_burst_000"
        assert fresh.get("turn_burst_499")["turn_id"] == "turn_burst_499"
    finally:
        store.close()


def test_coalesced_provenance_store_timer_flushes_automatically(tmp_path: Path) -> None:
    path = tmp_path / "model_hub_turn_provenance.json"
    store = BoundedProvenanceStore(path, coalesce_seconds=0.05)
    try:
        store.put(_record("turn_timer_1"))
        store.put(_record("turn_timer_2"))
        assert not path.exists()

        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and not path.exists():
            time.sleep(0.02)
        assert path.exists()
        fresh = BoundedProvenanceStore(path)
        assert fresh.get("turn_timer_1")["turn_id"] == "turn_timer_1"
        assert fresh.get("turn_timer_2")["turn_id"] == "turn_timer_2"
    finally:
        store.close()


def test_concurrent_put_during_inflight_flush_does_not_block_or_lose_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "model_hub_turn_provenance.json"
    real_write_doc = provenance_mod.write_state_document

    flush_entered = threading.Event()
    release_flush = threading.Event()
    write_count = 0

    def blocking_first_write(p: Path, payload, **kwargs):
        nonlocal write_count
        write_count += 1
        if write_count == 1:
            flush_entered.set()
            assert release_flush.wait(timeout=5.0)
        return real_write_doc(p, payload, **kwargs)

    monkeypatch.setattr(provenance_mod, "write_state_document", blocking_first_write)

    store = BoundedProvenanceStore(path, coalesce_seconds=15.0)
    try:
        store.put(_record("turn_before_flush"))
        flush_result: list[bool] = []
        flush_thread = threading.Thread(target=lambda: flush_result.append(store.flush()))
        flush_thread.start()
        assert flush_entered.wait(timeout=2.0)

        # put() and get() must NOT block on the in-flight disk fsync.
        started = time.monotonic()
        store.put(_record("turn_during_flush"))
        got = store.get("turn_during_flush")
        elapsed = time.monotonic() - started
        assert elapsed < 0.5
        assert got is not None and got["turn_id"] == "turn_during_flush"

        release_flush.set()
        flush_thread.join(timeout=5.0)
        assert flush_result == [True]
        assert write_count == 1

        # Dirty flag must stay True because turn_during_flush arrived mid-flush.
        assert store._dirty is True
        assert BoundedProvenanceStore(path).get("turn_during_flush") is None

        # Next flush/close persists turn_during_flush cleanly.
        store.close()
        assert write_count == 2
        assert store._dirty is False
        fresh = BoundedProvenanceStore(path)
        assert fresh.get("turn_before_flush")["turn_id"] == "turn_before_flush"
        assert fresh.get("turn_during_flush")["turn_id"] == "turn_during_flush"
    finally:
        release_flush.set()
        store.close()


def test_flush_write_failure_retains_dirty_buffer_and_post_close_put_persists_immediately(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "model_hub_turn_provenance.json"
    real_write_doc = provenance_mod.write_state_document
    fail_once = {"fail": True}

    def flaky_write(p: Path, payload, **kwargs):
        if fail_once["fail"]:
            fail_once["fail"] = False
            raise OSError("simulated disk full")
        return real_write_doc(p, payload, **kwargs)

    monkeypatch.setattr(provenance_mod, "write_state_document", flaky_write)

    store = BoundedProvenanceStore(path, coalesce_seconds=15.0)
    store.put(_record("turn_retry_1"))
    with pytest.raises(OSError, match="simulated disk full"):
        store.flush()
    assert store._dirty is True
    assert store.get("turn_retry_1")["turn_id"] == "turn_retry_1"

    store.close()
    assert store._dirty is False
    assert BoundedProvenanceStore(path).get("turn_retry_1")["turn_id"] == "turn_retry_1"

    # A late put() after close() writes immediately and spawns no timer.
    store.put(_record("turn_post_close"))
    assert store._flush_timer is None
    assert BoundedProvenanceStore(path).get("turn_post_close")["turn_id"] == "turn_post_close"


def test_5618_settlement_wait_sees_coalesced_provenance_in_zero_disk_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "model_hub_turn_provenance.json"
    write_calls = 0
    real_write_doc = provenance_mod.write_state_document

    def counting_write(p: Path, payload, **kwargs):
        nonlocal write_calls
        write_calls += 1
        return real_write_doc(p, payload, **kwargs)

    monkeypatch.setattr(provenance_mod, "write_state_document", counting_write)

    store = BoundedProvenanceStore(path, coalesce_seconds=PROVENANCE_WRITE_COALESCE_SECONDS)
    registry = TurnCorrelationRegistry(store)
    service = _ModelHubUsageAndProbeMixin()
    service.provenance = store
    service.correlation = registry
    service._known_turn = lambda turn_id: ("claude", None)  # type: ignore[method-assign]

    async def exercise() -> None:
        turn_id = "turn_5618_coalesced"
        token = registry.credentials("claude", "proc", turn_id)
        assert (
            registry.begin_gateway_request(
                backend="claude",
                token=token,
                requested_model_id="claude-opus-5",
            )
            == turn_id
        )
        registry.begin_attempt(
            turn_id,
            source_id="src_hub01",
            resolved_model_id="gpt-6-astra",
            channel="hub",
            via_mapping=True,
        )
        registry.finish_attempt(
            turn_id,
            outcome=SimpleNamespace(stream_started=True, response_correlation_ids=()),
            decision=SimpleNamespace(action="return", error_code=None),
        )
        registry.mark_turn_finishing(turn_id)

        reader = asyncio.create_task(
            service.get_turn_provenance_async(turn_id, settlement_wait_seconds=2.0)
        )
        await asyncio.sleep(0)
        assert not reader.done()

        registry.settle(
            turn_id,
            settled_by=SETTLED_BY_TERMINAL_RESULT,
            ts="2026-12-16T04:30:00Z",
        )
        result = await reader
        assert result["outcome"] == "served"
        assert result["served"]["source_id"] == "src_hub01"
        assert write_calls == 0

    try:
        asyncio.run(exercise())
    finally:
        store.close()
    assert write_calls == 1
    assert BoundedProvenanceStore(path).get("turn_5618_coalesced")["outcome"] == "served"


def test_runtime_wiring_coalesces_provenance_and_drains_on_gateway_close_and_service_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / "avibe-home"))

    class _DummyAdapter:
        async def stop(self) -> None:
            return None

    service = create_default_service(
        adapter=_DummyAdapter(),  # type: ignore[arg-type]
        native_oauth_adapter=object(),  # type: ignore[arg-type]
    )
    assert service.provenance.coalesce_seconds == PROVENANCE_WRITE_COALESCE_SECONDS == 15.0

    gateway = ModelHubTurnGateway(service)
    assert gateway.correlation.store is service.provenance

    service.provenance.put(_record("turn_gateway_drain"))
    assert not service.provenance.path.exists()

    asyncio.run(gateway.close())
    assert service.provenance.path.exists()
    assert BoundedProvenanceStore(service.provenance.path).get("turn_gateway_drain")["turn_id"] == "turn_gateway_drain"

    # Also verify ModelHubService.stop() drains a standalone coalesced store.
    stop_path = tmp_path / "service-stop-provenance.json"
    stop_store = BoundedProvenanceStore(stop_path, coalesce_seconds=PROVENANCE_WRITE_COALESCE_SECONDS)
    stop_service = ModelHubService(
        store=service.store,
        adapter=_DummyAdapter(),  # type: ignore[arg-type]
        events=BoundedEventLog(tmp_path / "events.json"),
        provenance=stop_store,
        usage=BoundedUsageLedger(tmp_path / "usage.json", now=lambda: NOW),
        native_oauth_adapter=object(),  # type: ignore[arg-type]
    )
    stop_service.provenance.put(_record("turn_service_stop_drain"))
    assert not stop_path.exists()
    asyncio.run(stop_service.stop())
    assert stop_path.exists()
    assert BoundedProvenanceStore(stop_path).get("turn_service_stop_drain")["turn_id"] == "turn_service_stop_drain"


def test_usage_ledger_coalesce_window_is_30s_with_immediate_overlay_and_drain(
    tmp_path: Path,
) -> None:
    assert usage_mod._USAGE_WRITE_COALESCE_SECONDS == 30.0

    ledger = BoundedUsageLedger(tmp_path / "model_hub_usage.json", now=lambda: NOW)
    writer = UsageWriter(ledger)

    async def exercise() -> None:
        writer.record(source_id="src_a", model_id="claude-opus-5", usage=None, at=NOW)
        writer.record(source_id="src_a", model_id="claude-opus-5", usage=None, at=NOW)
        # Immediate in-memory overlay visibility before disk write.
        assert ledger.summary(days=1, now=NOW)["totals"]["requests"] == 2
        assert not ledger.path.exists()

        unfinished = await writer.drain(timeout=3.0)
        assert unfinished == 0
        assert ledger.path.exists()
        fresh = BoundedUsageLedger(ledger.path, now=lambda: NOW)
        assert fresh.summary(days=1, now=NOW)["totals"]["requests"] == 2

    asyncio.run(exercise())
