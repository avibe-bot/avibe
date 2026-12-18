from __future__ import annotations

import asyncio
import sys

import pytest

from core import read_attribution as reads


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    monkeypatch.setattr(reads, "_stats", {})


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS process counter")
def test_rusage_v4_is_cumulative():
    first = reads._sample()
    assert first is not None and 0 <= first <= reads._sample()


def test_nested_deltas_and_unattributed_bytes(monkeypatch):
    monkeypatch.setattr(reads, "_reader", iter([10, 12, 17, 30, 32, 42, 50]).__next__)
    with reads.track_read_op("watch_cycle"):
        with reads.track_read_op("who_snapshot") as span:
            span.rows = 4
    with reads.track_read_op("watch_cycle"):
        pass
    result = reads.read_stats_snapshot()
    outer = result["operations"]["watch_cycle"]
    inner = result["operations"]["who_snapshot"]
    assert outer["calls"] == 2 and outer["overlap_calls"] == inner["overlap_calls"] == 1
    assert outer["read_bytes"] == 30 and outer["max_read_bytes"] == 20 and outer["exclusive_read_bytes"] == 10
    assert inner["read_bytes"] == 5 and inner["exclusive_read_bytes"] == 0 and inner["rows_returned"] == 4
    assert result["total_process_read_bytes"] == 50 and result["unattributed_read_bytes"] == 40


@pytest.mark.asyncio
async def test_cross_task_and_worker_overlap_survives_cancellation(monkeypatch):
    monkeypatch.setattr(reads, "_reader", iter(range(100)).__next__)
    entered = asyncio.Event()

    async def wait():
        with reads.track_read_op("watch_reconcile"):
            entered.set()
            await asyncio.Future()

    @reads.track_read_op("who_snapshot")
    def worker():
        assert reads.read_stats_snapshot()["active_count"] == 2

    task = asyncio.create_task(wait())
    await entered.wait()
    await asyncio.to_thread(worker)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    snapshot = reads.read_stats_snapshot()
    assert snapshot["active_count"] == 0
    for op in snapshot["operations"].values():
        assert op["overlap_calls"] == 1 and not op["exclusive_read_bytes"]


def test_no_dynamic_labels_or_payloads_and_missing_counter(monkeypatch):
    def unavailable():
        raise OSError("sensitive")

    monkeypatch.setattr(reads, "_reader", unavailable)
    for i in range(200):
        with reads.track_read_op(f"sensitive-{i}"):
            pass
    with reads.track_read_op("ui_logs_read") as span:
        span.rows = "sensitive"
    snapshot = reads.requested_read_stats()
    assert set(snapshot) == {"uptime_s", "active_count", "counter_available", "total_process_read_bytes",
                             "unattributed_read_bytes", "operations"}
    assert snapshot["counter_available"] == snapshot["total_process_read_bytes"] == 0
    assert list(snapshot["operations"]) == ["ui_logs_read"]
    stats = snapshot["operations"]["ui_logs_read"]
    assert set(stats) == {"calls", "overlap_calls", "total_ms", "max_ms", "read_bytes", "exclusive_read_bytes",
                          "max_read_bytes", "rows_returned", "last_at_monotonic"}
    assert all(type(v) in (int, float) for v in stats.values())
    assert stats["calls"] == 1 and stats["read_bytes"] == stats["rows_returned"] == 0


def test_ui_read_stats_requires_direct_loopback_and_local_proof(monkeypatch, tmp_path):
    from tests.ui_server_test_helpers import csrf_headers, save_config
    from vibe import ui_server

    save_config(tmp_path)
    monkeypatch.setattr(ui_server, "show_cli_event_token", lambda: "test-proof")
    client = ui_server.app.test_client()
    url = "/api/internal/read-stats"
    assert client.post(url, json={}, headers=csrf_headers(client)).status_code == 403
    headers = {"X-Vibe-Show-Client": "cli", ui_server.SHOW_CLI_EVENT_TOKEN_HEADER: "test-proof"}
    with monkeypatch.context() as remote:
        remote.setattr(ui_server, "_is_direct_loopback_connection", lambda: False)
        denied = client.post(url, json={}, headers={**csrf_headers(client), **headers})
        assert denied.status_code == 403
    response = client.post(url, json={}, headers=headers)
    assert response.status_code == 200
    assert "operations" in response.get_json()
    assert "operations" not in client.get("/health").get_json()
