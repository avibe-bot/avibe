"""Tests for unprompted PyPI/release-index caching, single-flight dedup, and /api/version overlap."""

from __future__ import annotations

import asyncio
import json
import threading
import urllib.error
from concurrent.futures import ThreadPoolExecutor

import pytest

from core import device_channel_release
from vibe import api, ui_server, upgrade as vibe_upgrade


class _FakeResponse:
    def __init__(self, payload: object) -> None:
        self._body = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> _FakeResponse:
        return self

    def __exit__(self, *_exc: object) -> bool:
        return False


def _release_index(announced: tuple[str, ...]) -> dict[str, object]:
    return {
        "schema_version": 1,
        "repository": "avibe-bot/avibe",
        "releases": [
            {"tag": f"v{version}", "prerelease": False, "commit": "0" * 40, "assets": []}
            for version in announced
        ],
    }


def _pypi_metadata(versions: tuple[str, ...]) -> dict[str, object]:
    return {"releases": {version: [{}] for version in versions}}


@pytest.fixture(autouse=True)
def _isolated_feed_caches(monkeypatch):
    monkeypatch.setattr(vibe_upgrade, "_release_index_reads", {})
    monkeypatch.setattr(vibe_upgrade, "_update_metadata_reads", {})
    monkeypatch.setattr(vibe_upgrade, "_remote_feed_inflight", {})
    monkeypatch.setattr(vibe_upgrade, "_remote_feed_written_seq", {})


def test_unprompted_version_read_caches_pypi_metadata_within_ttl_and_expires(monkeypatch):
    index_url = "https://example.test/releases.json"
    pypi_url = "https://example.test/pypi.json"
    monkeypatch.setenv("AVIBE_RELEASE_INDEX_URL", index_url)
    monkeypatch.setenv("AVIBE_UPDATE_METADATA_URL", pypi_url)

    now = [1000.0]
    monkeypatch.setattr(vibe_upgrade.time, "monotonic", lambda: now[0])

    calls: list[str] = []
    version_state = {"announced": ("3.2.6",), "stable": ("3.2.6",)}

    def fake_urlopen(req, timeout=10):
        url = req.full_url
        calls.append(url)
        if url == index_url:
            return _FakeResponse(_release_index(version_state["announced"]))
        if url == pypi_url:
            return _FakeResponse(_pypi_metadata(version_state["stable"]))
        raise AssertionError(f"unexpected url: {url}")

    monkeypatch.setattr(vibe_upgrade.urllib.request, "urlopen", fake_urlopen)

    first = vibe_upgrade.get_latest_version_info("3.2.5", announced_only=True, listed_only=True)
    assert first == {
        "current": "3.2.5",
        "latest": "3.2.6",
        "has_update": True,
        "error": None,
        "announced": True,
    }
    assert calls == [index_url, pypi_url]

    # Advance within the 300s success TTL and publish a new upstream release:
    # unprompted reads must reuse both caches without issuing network calls.
    now[0] += 299.0
    version_state["announced"] = ("3.2.6", "3.2.7")
    version_state["stable"] = ("3.2.6", "3.2.7")
    second = vibe_upgrade.get_latest_version_info("3.2.5", announced_only=True, listed_only=True)
    assert second == first
    assert calls == [index_url, pypi_url]

    # Once the 300s TTL expires, unprompted reads fetch fresh feeds once more.
    now[0] += 2.0
    third = vibe_upgrade.get_latest_version_info("3.2.5", announced_only=True, listed_only=True)
    assert third["latest"] == "3.2.7"
    assert third["has_update"] is True
    assert third["error"] is None
    assert calls == [index_url, pypi_url, index_url, pypi_url]


def test_explicit_version_check_reads_fresh_and_refreshes_cache(monkeypatch):
    index_url = "https://example.test/releases.json"
    pypi_url = "https://example.test/pypi.json"
    monkeypatch.setenv("AVIBE_RELEASE_INDEX_URL", index_url)
    monkeypatch.setenv("AVIBE_UPDATE_METADATA_URL", pypi_url)

    now = [2000.0]
    monkeypatch.setattr(vibe_upgrade.time, "monotonic", lambda: now[0])

    calls: list[str] = []
    version_state = {"announced": ("3.2.6",), "stable": ("3.2.6",)}

    def fake_urlopen(req, timeout=10):
        url = req.full_url
        calls.append(url)
        if url == index_url:
            return _FakeResponse(_release_index(version_state["announced"]))
        if url == pypi_url:
            return _FakeResponse(_pypi_metadata(version_state["stable"]))
        raise AssertionError(f"unexpected url: {url}")

    monkeypatch.setattr(vibe_upgrade.urllib.request, "urlopen", fake_urlopen)

    warm = vibe_upgrade.get_latest_version_info("3.2.5", announced_only=True, listed_only=True)
    assert warm["latest"] == "3.2.6"
    assert calls == [index_url, pypi_url]

    # Upstream publishes 3.2.7; explicit check bypasses cache and refreshes it.
    now[0] += 10.0
    version_state["announced"] = ("3.2.6", "3.2.7")
    version_state["stable"] = ("3.2.6", "3.2.7")
    explicit = vibe_upgrade.get_latest_version_info("3.2.5", prereleases=True, announced_only=False, listed_only=False)
    assert explicit["latest"] == "3.2.7"
    assert calls == [index_url, pypi_url, index_url, pypi_url]

    # Next unprompted read hits the refreshed cache with zero extra network calls.
    after = vibe_upgrade.get_latest_version_info("3.2.5", announced_only=True, listed_only=True)
    assert after["latest"] == "3.2.7"
    assert after["has_update"] is True
    assert calls == [index_url, pypi_url, index_url, pypi_url]


def test_unprompted_pypi_failure_cached_for_error_ttl_and_cleared_by_explicit_success(monkeypatch):
    index_url = "https://example.test/releases.json"
    pypi_url = "https://example.test/pypi.json"
    monkeypatch.setenv("AVIBE_RELEASE_INDEX_URL", index_url)
    monkeypatch.setenv("AVIBE_UPDATE_METADATA_URL", pypi_url)

    now = [3000.0]
    monkeypatch.setattr(vibe_upgrade.time, "monotonic", lambda: now[0])

    pypi_calls = 0
    mode = {"pypi": "fail"}

    def fake_urlopen(req, timeout=10):
        nonlocal pypi_calls
        url = req.full_url
        if url == index_url:
            return _FakeResponse(_release_index(("3.2.6",)))
        if url == pypi_url:
            pypi_calls += 1
            if mode["pypi"] == "fail":
                raise urllib.error.URLError("pypi offline")
            if mode["pypi"] == "invalid":
                return _FakeResponse(["not", "a", "mapping"])
            return _FakeResponse(_pypi_metadata(("3.2.6",)))
        raise AssertionError(f"unexpected url: {url}")

    monkeypatch.setattr(vibe_upgrade.urllib.request, "urlopen", fake_urlopen)

    first = vibe_upgrade.get_latest_version_info("3.2.5", announced_only=True, listed_only=True)
    assert first["latest"] is None
    assert first["has_update"] is False
    assert "pypi offline" in str(first["error"])
    assert pypi_calls == 1

    # Within the 60s error TTL, unprompted reads return the identical error without retrying.
    now[0] += 30.0
    second = vibe_upgrade.get_latest_version_info("3.2.5", announced_only=True, listed_only=True)
    assert second == first
    assert pypi_calls == 1

    # After the 60s error TTL expires, unprompted reads retry (here hitting non-mapping JSON).
    now[0] += 31.0
    mode["pypi"] = "invalid"
    third = vibe_upgrade.get_latest_version_info("3.2.5", announced_only=True, listed_only=True)
    assert third["error"] == "invalid update metadata"
    assert pypi_calls == 2

    # Explicit check succeeds immediately and replaces the cached error.
    mode["pypi"] = "ok"
    explicit = vibe_upgrade.get_latest_version_info("3.2.5", announced_only=False, listed_only=False)
    assert explicit == {"current": "3.2.5", "latest": "3.2.6", "has_update": True, "error": None}
    assert pypi_calls == 3

    # Subsequent unprompted read hits the freshly populated cache with 0 network calls.
    recovered = vibe_upgrade.get_latest_version_info("3.2.5", announced_only=True, listed_only=True)
    assert recovered == {
        "current": "3.2.5",
        "latest": "3.2.6",
        "has_update": True,
        "error": None,
        "announced": True,
    }
    assert pypi_calls == 3


def test_concurrent_unprompted_misses_deduplicate_to_single_network_fetch(monkeypatch):
    index_url = "https://example.test/releases.json"
    pypi_url = "https://example.test/pypi.json"
    monkeypatch.setenv("AVIBE_RELEASE_INDEX_URL", index_url)
    monkeypatch.setenv("AVIBE_UPDATE_METADATA_URL", pypi_url)

    counts = {index_url: 0, pypi_url: 0}
    counts_lock = threading.Lock()
    entered_index = threading.Event()
    release_index = threading.Event()
    entered_pypi = threading.Event()
    release_pypi = threading.Event()
    workers = 6

    def fake_urlopen(req, timeout=10):
        url = req.full_url
        with counts_lock:
            counts[url] += 1
        if url == index_url:
            entered_index.set()
            assert release_index.wait(timeout=5.0)
            return _FakeResponse(_release_index(("3.2.6",)))
        if url == pypi_url:
            entered_pypi.set()
            assert release_pypi.wait(timeout=5.0)
            return _FakeResponse(_pypi_metadata(("3.2.6",)))
        raise AssertionError(f"unexpected url: {url}")

    monkeypatch.setattr(vibe_upgrade.urllib.request, "urlopen", fake_urlopen)

    start_barrier = threading.Barrier(workers)

    def run_one() -> dict:
        start_barrier.wait(timeout=5.0)
        return vibe_upgrade.get_latest_version_info("3.2.5", announced_only=True, listed_only=True)

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(run_one) for _ in range(workers)]
        assert entered_index.wait(timeout=5.0)
        release_index.set()
        assert entered_pypi.wait(timeout=5.0)
        release_pypi.set()
        results = [future.result(timeout=5.0) for future in futures]

    assert counts == {index_url: 1, pypi_url: 1}
    assert all(
        item == {
            "current": "3.2.5",
            "latest": "3.2.6",
            "has_update": True,
            "error": None,
            "announced": True,
        }
        for item in results
    )


def test_concurrent_unprompted_error_wakes_all_waiters_with_same_error(monkeypatch):
    pypi_url = "https://example.test/pypi-fail.json"
    monkeypatch.setenv("AVIBE_UPDATE_METADATA_URL", pypi_url)

    calls = 0
    entered = threading.Event()
    release = threading.Event()
    workers = 4

    def fake_urlopen(req, timeout=10):
        nonlocal calls
        calls += 1
        entered.set()
        assert release.wait(timeout=5.0)
        raise urllib.error.URLError("transient dns failure")

    monkeypatch.setattr(vibe_upgrade.urllib.request, "urlopen", fake_urlopen)

    start_barrier = threading.Barrier(workers)

    def run_one() -> dict:
        start_barrier.wait(timeout=5.0)
        return vibe_upgrade.get_latest_version_info("3.2.5", announced_only=False, listed_only=True)

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(run_one) for _ in range(workers)]
        assert entered.wait(timeout=5.0)
        release.set()
        results = [future.result(timeout=5.0) for future in futures]

    assert calls == 1
    assert len({item["error"] for item in results}) == 1
    assert "transient dns failure" in str(results[0]["error"])


def test_cached_and_inflight_errors_raise_distinct_instances_without_shared_traceback(monkeypatch):
    pypi_url = "https://example.test/pypi-distinct-exc.json"
    monkeypatch.setenv("AVIBE_UPDATE_METADATA_URL", pypi_url)

    entered = threading.Event()
    release = threading.Event()
    workers = 4

    def fake_urlopen(req, timeout=10):
        entered.set()
        assert release.wait(timeout=5.0)
        raise urllib.error.URLError("isolated failure")

    monkeypatch.setattr(vibe_upgrade.urllib.request, "urlopen", fake_urlopen)

    start_barrier = threading.Barrier(workers)

    def fetch_exc() -> Exception:
        start_barrier.wait(timeout=5.0)
        try:
            vibe_upgrade._fetch_update_metadata(cached=True)
        except Exception as exc:
            return exc
        raise AssertionError("expected exception")

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(fetch_exc) for _ in range(workers)]
        assert entered.wait(timeout=5.0)
        release.set()
        inflight_excs = [future.result(timeout=5.0) for future in futures]

    # Repeated cache hits must also raise fresh, distinct Exception instances.
    cached_excs: list[Exception] = []
    for _ in range(3):
        with pytest.raises(RuntimeError) as exc_info:
            vibe_upgrade._fetch_update_metadata(cached=True)
        cached_excs.append(exc_info.value)

    all_excs = inflight_excs + cached_excs
    assert len({id(exc) for exc in all_excs}) == len(all_excs)
    assert len({str(exc) for exc in all_excs}) == 1
    assert "isolated failure" in str(all_excs[0])
    # Cache stores an immutable _CachedFeedError, never the live Exception instance.
    stored = vibe_upgrade._update_metadata_reads[pypi_url][1]
    assert isinstance(stored, vibe_upgrade._CachedFeedError)

    # Pre-seeded raw Exception entries are also wrapped into fresh RuntimeError instances.
    seeded = ValueError("pre-seeded")
    vibe_upgrade._release_index_reads["https://example.test/seeded.json"] = (
        vibe_upgrade.time.monotonic() + 60.0,
        seeded,
    )
    monkeypatch.setenv("AVIBE_RELEASE_INDEX_URL", "https://example.test/seeded.json")
    with pytest.raises(RuntimeError, match="pre-seeded") as seeded_hit:
        vibe_upgrade._fetch_release_index(cached=True)
    assert seeded_hit.value is not seeded
    assert seeded.__traceback__ is None


def test_slower_unprompted_fetch_does_not_overwrite_newer_explicit_check(monkeypatch):
    index_url = "https://example.test/releases-race.json"
    pypi_url = "https://example.test/pypi-race.json"
    monkeypatch.setenv("AVIBE_RELEASE_INDEX_URL", index_url)
    monkeypatch.setenv("AVIBE_UPDATE_METADATA_URL", pypi_url)

    slow_entered = threading.Event()
    release_slow = threading.Event()
    pypi_calls = 0
    lock = threading.Lock()

    def fake_urlopen(req, timeout=10):
        nonlocal pypi_calls
        url = req.full_url
        if url == index_url:
            return _FakeResponse(_release_index(("3.2.6", "3.2.7")))
        if url == pypi_url:
            with lock:
                pypi_calls += 1
                call_no = pypi_calls
            if call_no == 1:
                slow_entered.set()
                assert release_slow.wait(timeout=5.0)
                return _FakeResponse(_pypi_metadata(("3.2.6",)))
            return _FakeResponse(_pypi_metadata(("3.2.7",)))
        raise AssertionError(f"unexpected url: {url}")

    monkeypatch.setattr(vibe_upgrade.urllib.request, "urlopen", fake_urlopen)

    with ThreadPoolExecutor(max_workers=2) as pool:
        slow_future = pool.submit(
            vibe_upgrade.get_latest_version_info,
            "3.2.5",
            announced_only=True,
            listed_only=True,
        )
        assert slow_entered.wait(timeout=5.0)

        # Explicit check runs while slow unprompted read is in flight and finishes first.
        explicit = vibe_upgrade.get_latest_version_info("3.2.5", announced_only=False, listed_only=False)
        assert explicit["latest"] == "3.2.7"

        # Now let the slower unprompted read finish; it must NOT clobber 3.2.7 in the cache.
        release_slow.set()
        slow_result = slow_future.result(timeout=5.0)
        assert slow_result["latest"] == "3.2.6"

    assert pypi_calls == 2
    cached_after = vibe_upgrade.get_latest_version_info("3.2.5", announced_only=True, listed_only=True)
    assert cached_after["latest"] == "3.2.7"
    assert pypi_calls == 2


def test_remote_feed_caches_stay_bounded(monkeypatch):
    monkeypatch.setattr(
        vibe_upgrade.urllib.request,
        "urlopen",
        lambda req, timeout=10: _FakeResponse(_pypi_metadata(("3.2.6",))),
    )
    total = vibe_upgrade._REMOTE_FEED_CACHE_MAX_ENTRIES + 8
    for idx in range(total):
        monkeypatch.setenv("AVIBE_UPDATE_METADATA_URL", f"https://example.test/pypi-{idx}.json")
        vibe_upgrade.get_latest_version_info("3.2.5", announced_only=False, listed_only=True)

    assert len(vibe_upgrade._update_metadata_reads) <= vibe_upgrade._REMOTE_FEED_CACHE_MAX_ENTRIES
    assert len(vibe_upgrade._remote_feed_written_seq) <= vibe_upgrade._REMOTE_FEED_CACHE_MAX_ENTRIES


def test_version_endpoint_overlaps_version_info_and_device_listener_ready_without_caching_proof(monkeypatch):
    monkeypatch.setattr(device_channel_release, "SHIPS_V1", True)

    info_started = threading.Event()
    ready_started = threading.Event()
    ready_calls = 0

    def slow_version_info():
        info_started.set()
        # Deterministic concurrency proof: would time out if /api/version ran sequentially.
        assert ready_started.wait(timeout=2.0), "device_listener_ready did not overlap get_version_info"
        return {"current": "3.2.13", "latest": "3.2.13", "has_update": False, "error": None}

    async def fake_ready():
        nonlocal ready_calls
        ready_calls += 1
        ready_started.set()
        await asyncio.to_thread(info_started.wait, 2.0)
        assert info_started.is_set(), "get_version_info did not overlap device_listener_ready"
        return ready_calls == 1

    monkeypatch.setattr(api, "get_version_info", slow_version_info)
    monkeypatch.setattr(ui_server, "device_listener_ready", fake_ready)
    monkeypatch.setattr("vibe.device_quiet_home.restart_hint", lambda: "Restart Avibe to finish.")

    client = ui_server.app.test_client()

    # First request: proved=True, no-store header, no Retry-After.
    first = client.get("/api/version", base_url="http://127.0.0.1")
    assert first.status_code == 200
    assert first.headers["Cache-Control"] == "no-store"
    assert "Retry-After" not in first.headers
    assert first.get_json() == {
        "current": "3.2.13",
        "latest": "3.2.13",
        "has_update": False,
        "error": None,
        "device_channel": 1,
    }

    # Second request: device_listener_ready MUST be called fresh again (never cached),
    # here flipping to proved=False and producing Retry-After: 2 + restart_hint.
    info_started.clear()
    ready_started.clear()
    second = client.get("/api/version", base_url="http://127.0.0.1")
    assert second.status_code == 200
    assert second.headers["Cache-Control"] == "no-store"
    assert second.headers["Retry-After"] == "2"
    assert second.get_json() == {
        "current": "3.2.13",
        "latest": "3.2.13",
        "has_update": False,
        "error": None,
        "device_channel": 0,
        "hint": "Restart Avibe to finish.",
    }
    assert ready_calls == 2


def test_version_endpoint_skips_device_listener_ready_when_channel_not_shipped(monkeypatch):
    monkeypatch.setattr(device_channel_release, "SHIPS_V1", False)
    monkeypatch.setattr(
        api,
        "get_version_info",
        lambda: {"current": "3.2.13", "latest": None, "has_update": False, "error": None},
    )

    async def unexpected_ready():
        raise AssertionError("device_listener_ready must not run when SHIPS_V1 is False")

    monkeypatch.setattr(ui_server, "device_listener_ready", unexpected_ready)

    response = ui_server.app.test_client().get("/api/version", base_url="http://127.0.0.1")
    assert response.status_code == 200
    assert response.get_json() == {
        "current": "3.2.13",
        "latest": None,
        "has_update": False,
        "error": None,
    }
