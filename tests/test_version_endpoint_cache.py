"""Tests for unprompted PyPI/release-index caching, single-flight dedup, and /api/version overlap."""

from __future__ import annotations

import asyncio
import json
import threading
import time
import urllib.error
from collections import Counter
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
    inflight: dict[tuple[str, str], vibe_upgrade._InFlightFeedRead] = {}
    monkeypatch.setattr(vibe_upgrade, "_release_index_reads", {})
    monkeypatch.setattr(vibe_upgrade, "_update_metadata_reads", {})
    monkeypatch.setattr(vibe_upgrade, "_remote_feed_inflight", inflight)
    monkeypatch.setattr(vibe_upgrade, "_remote_feed_written_seq", {})
    monkeypatch.setattr(vibe_upgrade, "_remote_feed_retry_after", {})
    yield
    for flight in list(inflight.values()):
        flight.event.wait(timeout=2.0)
    for thread in list(threading.enumerate()):
        if thread.name.startswith("avibe-feed-refresh-"):
            thread.join(timeout=2.0)
            assert not thread.is_alive(), f"leaked background refresh thread: {thread.name}"


def _wait_for_inflight_drain(timeout: float = 2.0) -> None:
    deadline = time.perf_counter() + timeout
    while True:
        with vibe_upgrade._remote_feed_lock:
            pending = list(vibe_upgrade._remote_feed_inflight.values())
        if not pending:
            break
        remaining = deadline - time.perf_counter()
        assert remaining > 0, "background feed refreshes did not finish in time"
        for flight in pending:
            assert flight.event.wait(timeout=remaining)
    for thread in list(threading.enumerate()):
        if thread.name.startswith("avibe-feed-refresh-"):
            remaining = max(0.0, deadline - time.perf_counter())
            thread.join(timeout=remaining)
            assert not thread.is_alive(), f"background refresh thread did not exit: {thread.name}"


@pytest.mark.parametrize("startup", [False, True])
def test_version_poll_waits_for_real_feeds_and_reuses_startup_reads(monkeypatch, startup):
    index_url = "https://example.test/releases.json"
    metadata_url = "https://example.test/pypi.json"
    monkeypatch.setenv("AVIBE_RELEASE_INDEX_URL", index_url)
    monkeypatch.setenv("AVIBE_UPDATE_METADATA_URL", metadata_url)
    monkeypatch.delenv("VIBE_BUILD_METADATA_PATH", raising=False)
    monkeypatch.delenv("AVIBE_DESKTOP_MANAGED_RUNTIME", raising=False)
    monkeypatch.setattr("vibe.__version__", "3.2.5")
    monkeypatch.setattr(device_channel_release, "SHIPS_V1", False)
    started = {url: threading.Event() for url in (index_url, metadata_url)}
    release = threading.Event()
    calls = []

    def fetch(req, timeout):
        url = req.full_url
        calls.append(url)
        started[url].set()
        assert release.wait(20)
        return _FakeResponse((_release_index if url == index_url else _pypi_metadata)(("3.2.6",)))

    monkeypatch.setattr(vibe_upgrade.urllib.request, "urlopen", fetch)
    client = ui_server.app.test_client()

    def poll():
        return client.get("/api/version", base_url="http://127.0.0.1").get_json()

    async def start():
        await ui_server._start_startup_dependency_reconcile()
        await ui_server._startup_dependency_reconcile_task

    monkeypatch.setattr(ui_server, "_startup_dependency_reconcile_task", None)
    monkeypatch.setattr(ui_server, "_UI_RUNTIME_ACTIVE", startup)
    monkeypatch.setattr(ui_server, "_wait_for_ui_host_ready", lambda: asyncio.sleep(0))
    monkeypatch.setattr(api, "reconcile_startup_dependencies", lambda: {"ok": True})
    joined = threading.Event()
    with ThreadPoolExecutor(max_workers=1) as pool:
        try:
            # Neither constructing the app client nor ASGI startup alone should
            # check for updates. A serving Runtime schedules both feeds and exits.
            pool.submit(asyncio.run, start()).result(timeout=3)
            if startup:
                assert all(event.wait(3) for event in started.values()), calls
                flight = vibe_upgrade._remote_feed_inflight[("release_index", index_url)]
                wait = flight.event.wait

                def observe_wait(*args, **kwargs):
                    joined.set()
                    return wait(*args, **kwargs)

                monkeypatch.setattr(flight.event, "wait", observe_wait)
            else:
                assert not calls
            first = pool.submit(poll)
            if startup:
                assert joined.wait(10), "poll did not join the in-flight release index"
            assert all(event.wait(10) for event in started.values()), calls
            assert not first.done()
        finally:
            release.set()
        cold = first.result(timeout=3)
    _wait_for_inflight_drain()
    for result in (cold, poll()):
        assert result["latest"] == "3.2.6" and result["has_update"] and result["error"] is None
    assert Counter(calls) == {index_url: 1, metadata_url: 1}


@pytest.mark.parametrize("failure", ["network", "thread"])
def test_failed_startup_warmup_is_quiet_and_immediately_retryable(monkeypatch, caplog, failure):
    monkeypatch.delenv("VIBE_BUILD_METADATA_PATH", raising=False)
    monkeypatch.delenv("AVIBE_DESKTOP_MANAGED_RUNTIME", raising=False)
    attempts = []

    def offline(req, timeout):
        attempts.append(req.full_url)
        raise urllib.error.URLError("offline")

    def cannot_start(thread):
        attempts.append(thread.name)
        raise RuntimeError("no thread")

    with monkeypatch.context() as patch:
        patch.setattr(vibe_upgrade.urllib.request, "urlopen", offline)
        if failure == "thread":
            patch.setattr(threading.Thread, "start", cannot_start)
        vibe_upgrade.warm_version_feeds()
        _wait_for_inflight_drain()
    assert len(attempts) == 2
    assert not vibe_upgrade._remote_feed_inflight
    assert not [record for record in caplog.records if record.name == vibe_upgrade.logger.name and record.levelno > 10]

    def recovered(req, timeout):
        feed = _release_index if req.full_url == vibe_upgrade.get_release_index_url() else _pypi_metadata
        return _FakeResponse(feed(("3.2.6",)))

    monkeypatch.setattr(vibe_upgrade.urllib.request, "urlopen", recovered)
    result = vibe_upgrade.get_latest_version_info("3.2.5", announced_only=True, listed_only=True)
    assert result["latest"] == "3.2.6" and result["error"] is None


@pytest.mark.parametrize("variable", ["VIBE_BUILD_METADATA_PATH", "AVIBE_DESKTOP_MANAGED_RUNTIME"])
def test_startup_warmup_skips_source_and_desktop(monkeypatch, variable):
    monkeypatch.setenv(variable, "1")
    monkeypatch.setattr(threading.Thread, "start", lambda _: pytest.fail("unexpected feed thread"))
    vibe_upgrade.warm_version_feeds()


def test_unprompted_version_read_caches_pypi_metadata_within_ttl_and_expires(monkeypatch):
    assert vibe_upgrade._REMOTE_FEED_STALE_WINDOW_SECONDS == 3600.0
    index_url = "https://example.test/releases.json"
    pypi_url = "https://example.test/pypi.json"
    monkeypatch.setenv("AVIBE_RELEASE_INDEX_URL", index_url)
    monkeypatch.setenv("AVIBE_UPDATE_METADATA_URL", pypi_url)

    now = [1000.0]
    monkeypatch.setattr(vibe_upgrade.time, "monotonic", lambda: now[0])

    calls: list[str] = []
    calls_lock = threading.Lock()
    version_state = {"announced": ("3.2.6",), "stable": ("3.2.6",)}

    def fake_urlopen(req, timeout=10):
        url = req.full_url
        with calls_lock:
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
    assert Counter(calls) == {index_url: 1, pypi_url: 1}

    # Advance within the 300s success TTL and publish a new upstream release:
    # unprompted reads must reuse both caches without issuing network calls.
    now[0] += 299.0
    version_state["announced"] = ("3.2.6", "3.2.7")
    version_state["stable"] = ("3.2.6", "3.2.7")
    second = vibe_upgrade.get_latest_version_info("3.2.5", announced_only=True, listed_only=True)
    assert second == first
    assert Counter(calls) == {index_url: 1, pypi_url: 1}

    # Once the 300s fresh TTL expires (within the bounded stale window),
    # unprompted reads serve stale immediately and refresh in the background.
    now[0] += 2.0
    third = vibe_upgrade.get_latest_version_info("3.2.5", announced_only=True, listed_only=True)
    assert third == first
    _wait_for_inflight_drain()
    assert Counter(calls) == {index_url: 2, pypi_url: 2}

    # Subsequent unprompted read sees the refreshed payload with zero extra calls.
    fourth = vibe_upgrade.get_latest_version_info("3.2.5", announced_only=True, listed_only=True)
    assert fourth["latest"] == "3.2.7"
    assert fourth["has_update"] is True
    assert fourth["error"] is None
    assert Counter(calls) == {index_url: 2, pypi_url: 2}

    # Past the stale window, unprompted reads fetch synchronously instead of serving stale.
    now[0] += 300.0 + vibe_upgrade._REMOTE_FEED_STALE_WINDOW_SECONDS + 1.0
    version_state["announced"] = ("3.2.6", "3.2.7", "3.2.8")
    version_state["stable"] = ("3.2.6", "3.2.7", "3.2.8")
    fifth = vibe_upgrade.get_latest_version_info("3.2.5", announced_only=True, listed_only=True)
    assert fifth["latest"] == "3.2.8"
    assert fifth["has_update"] is True
    assert fifth["error"] is None
    assert Counter(calls) == {index_url: 3, pypi_url: 3}


def test_explicit_version_check_reads_fresh_and_refreshes_cache(monkeypatch):
    index_url = "https://example.test/releases.json"
    pypi_url = "https://example.test/pypi.json"
    monkeypatch.setenv("AVIBE_RELEASE_INDEX_URL", index_url)
    monkeypatch.setenv("AVIBE_UPDATE_METADATA_URL", pypi_url)

    now = [2000.0]
    monkeypatch.setattr(vibe_upgrade.time, "monotonic", lambda: now[0])

    calls: list[str] = []
    calls_lock = threading.Lock()
    version_state = {"announced": ("3.2.6",), "stable": ("3.2.6",)}

    def fake_urlopen(req, timeout=10):
        url = req.full_url
        with calls_lock:
            calls.append(url)
        if url == index_url:
            return _FakeResponse(_release_index(version_state["announced"]))
        if url == pypi_url:
            return _FakeResponse(_pypi_metadata(version_state["stable"]))
        raise AssertionError(f"unexpected url: {url}")

    monkeypatch.setattr(vibe_upgrade.urllib.request, "urlopen", fake_urlopen)

    warm = vibe_upgrade.get_latest_version_info("3.2.5", announced_only=True, listed_only=True)
    assert warm["latest"] == "3.2.6"
    assert Counter(calls) == {index_url: 1, pypi_url: 1}

    # Upstream publishes 3.2.7; explicit check bypasses cache and refreshes it.
    now[0] += 10.0
    version_state["announced"] = ("3.2.6", "3.2.7")
    version_state["stable"] = ("3.2.6", "3.2.7")
    explicit = vibe_upgrade.get_latest_version_info("3.2.5", prereleases=True, announced_only=False, listed_only=False)
    assert explicit["latest"] == "3.2.7"
    assert Counter(calls) == {index_url: 2, pypi_url: 2}

    # Next unprompted read hits the refreshed cache with zero extra network calls.
    after = vibe_upgrade.get_latest_version_info("3.2.5", announced_only=True, listed_only=True)
    assert after["latest"] == "3.2.7"
    assert after["has_update"] is True
    assert Counter(calls) == {index_url: 2, pypi_url: 2}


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
    assert len(vibe_upgrade._remote_feed_retry_after) <= vibe_upgrade._REMOTE_FEED_CACHE_MAX_ENTRIES


def test_swr_returns_stale_immediately_coalesces_background_refresh_and_updates_cache(monkeypatch):
    index_url = "https://example.test/releases-swr.json"
    pypi_url = "https://example.test/pypi-swr.json"
    monkeypatch.setenv("AVIBE_RELEASE_INDEX_URL", index_url)
    monkeypatch.setenv("AVIBE_UPDATE_METADATA_URL", pypi_url)

    now = [4000.0]
    monkeypatch.setattr(vibe_upgrade.time, "monotonic", lambda: now[0])

    counts = {index_url: 0, pypi_url: 0}
    counts_lock = threading.Lock()
    version_state = {"announced": ("3.2.6",), "stable": ("3.2.6",)}
    slow_refresh = {"enabled": False}
    refresh_entered = {index_url: threading.Event(), pypi_url: threading.Event()}
    release_refresh = threading.Event()

    def fake_urlopen(req, timeout=10):
        url = req.full_url
        with counts_lock:
            counts[url] += 1
        if slow_refresh["enabled"]:
            refresh_entered[url].set()
            time.sleep(0.3)
            assert release_refresh.wait(timeout=5.0)
        if url == index_url:
            return _FakeResponse(_release_index(version_state["announced"]))
        if url == pypi_url:
            return _FakeResponse(_pypi_metadata(version_state["stable"]))
        raise AssertionError(f"unexpected url: {url}")

    monkeypatch.setattr(vibe_upgrade.urllib.request, "urlopen", fake_urlopen)

    initial = vibe_upgrade.get_latest_version_info("3.2.5", announced_only=True, listed_only=True)
    assert initial["latest"] == "3.2.6"
    assert counts == {index_url: 1, pypi_url: 1}

    # Move past 300s fresh TTL into SWR window and make upstream slow (0.3s + gate).
    now[0] += 301.0
    version_state["announced"] = ("3.2.6", "3.2.7")
    version_state["stable"] = ("3.2.6", "3.2.7")
    slow_refresh["enabled"] = True

    # Multiple concurrent callers all receive the stale payload in < 50ms and coalesce
    # onto a single background refresh per feed.
    workers = 5
    barrier = threading.Barrier(workers)

    def call_swr() -> tuple[float, dict]:
        barrier.wait(timeout=5.0)
        started = time.perf_counter()
        info = vibe_upgrade.get_latest_version_info("3.2.5", announced_only=True, listed_only=True)
        return time.perf_counter() - started, info

    with ThreadPoolExecutor(max_workers=workers) as pool:
        outcomes = [future.result(timeout=5.0) for future in [pool.submit(call_swr) for _ in range(workers)]]

    for elapsed, info in outcomes:
        assert elapsed < 0.05, f"SWR call blocked for {elapsed:.3f}s"
        assert info == initial

    assert refresh_entered[index_url].wait(timeout=2.0)
    assert refresh_entered[pypi_url].wait(timeout=2.0)
    assert counts == {index_url: 2, pypi_url: 2}

    # Release the background refreshes and verify subsequent reads see 3.2.7 with 0 new calls.
    release_refresh.set()
    _wait_for_inflight_drain()

    refreshed = vibe_upgrade.get_latest_version_info("3.2.5", announced_only=True, listed_only=True)
    assert refreshed["latest"] == "3.2.7"
    assert refreshed["has_update"] is True
    assert refreshed["error"] is None
    assert counts == {index_url: 2, pypi_url: 2}


def test_explicit_check_bypasses_swr_and_is_not_clobbered_by_inflight_background_refresh(monkeypatch):
    index_url = "https://example.test/releases-swr-explicit.json"
    pypi_url = "https://example.test/pypi-swr-explicit.json"
    monkeypatch.setenv("AVIBE_RELEASE_INDEX_URL", index_url)
    monkeypatch.setenv("AVIBE_UPDATE_METADATA_URL", pypi_url)

    now = [5000.0]
    monkeypatch.setattr(vibe_upgrade.time, "monotonic", lambda: now[0])

    pypi_calls = 0
    lock = threading.Lock()
    bg_entered = threading.Event()
    release_bg = threading.Event()

    def fake_urlopen(req, timeout=10):
        nonlocal pypi_calls
        url = req.full_url
        if url == index_url:
            return _FakeResponse(_release_index(("3.2.6", "3.2.7", "3.2.8")))
        if url == pypi_url:
            with lock:
                pypi_calls += 1
                call_no = pypi_calls
            if call_no == 1:
                return _FakeResponse(_pypi_metadata(("3.2.6",)))
            if call_no == 2:
                # Slow background SWR refresh returning older 3.2.7.
                bg_entered.set()
                assert release_bg.wait(timeout=5.0)
                return _FakeResponse(_pypi_metadata(("3.2.7",)))
            # Explicit check returns newest 3.2.8.
            return _FakeResponse(_pypi_metadata(("3.2.8",)))
        raise AssertionError(f"unexpected url: {url}")

    monkeypatch.setattr(vibe_upgrade.urllib.request, "urlopen", fake_urlopen)

    warm = vibe_upgrade.get_latest_version_info("3.2.5", announced_only=True, listed_only=True)
    assert warm["latest"] == "3.2.6"

    # Trigger SWR background refresh (call_no == 2) while returning stale 3.2.6.
    now[0] += 305.0
    stale = vibe_upgrade.get_latest_version_info("3.2.5", announced_only=True, listed_only=True)
    assert stale["latest"] == "3.2.6"
    assert bg_entered.wait(timeout=2.0)

    # Explicit check bypasses SWR and blocks for live 3.2.8.
    explicit = vibe_upgrade.get_latest_version_info("3.2.5", announced_only=False, listed_only=False)
    assert explicit["latest"] == "3.2.8"
    assert pypi_calls == 3

    # Letting the older background SWR refresh complete must NOT overwrite 3.2.8.
    release_bg.set()
    _wait_for_inflight_drain()

    after = vibe_upgrade.get_latest_version_info("3.2.5", announced_only=True, listed_only=True)
    assert after["latest"] == "3.2.8"
    assert pypi_calls == 3


def test_swr_background_failure_preserves_stale_entry_with_retry_backoff_until_stale_expiry(monkeypatch):
    index_url = "https://example.test/releases-swr-err.json"
    pypi_url = "https://example.test/pypi-swr-err.json"
    monkeypatch.setenv("AVIBE_RELEASE_INDEX_URL", index_url)
    monkeypatch.setenv("AVIBE_UPDATE_METADATA_URL", pypi_url)

    now = [6000.0]
    monkeypatch.setattr(vibe_upgrade.time, "monotonic", lambda: now[0])

    pypi_calls = 0
    calls_lock = threading.Lock()
    mode = {"pypi": "ok_v1"}

    def fake_urlopen(req, timeout=10):
        nonlocal pypi_calls
        url = req.full_url
        if url == index_url:
            return _FakeResponse(_release_index(("3.2.6", "3.2.7")))
        if url == pypi_url:
            with calls_lock:
                pypi_calls += 1
            if mode["pypi"] == "ok_v1":
                return _FakeResponse(_pypi_metadata(("3.2.6",)))
            if mode["pypi"] == "fail":
                raise urllib.error.URLError("temporary upstream 503")
            return _FakeResponse(_pypi_metadata(("3.2.7",)))
        raise AssertionError(f"unexpected url: {url}")

    monkeypatch.setattr(vibe_upgrade.urllib.request, "urlopen", fake_urlopen)

    initial = vibe_upgrade.get_latest_version_info("3.2.5", announced_only=True, listed_only=True)
    assert initial["latest"] == "3.2.6"
    assert pypi_calls == 1

    # Enter SWR window with failing upstream: returns stale payload without crashing or poisoning cache.
    now[0] += 305.0
    mode["pypi"] = "fail"
    swr_hit = vibe_upgrade.get_latest_version_info("3.2.5", announced_only=True, listed_only=True)
    assert swr_hit["latest"] == "3.2.6"
    assert swr_hit["error"] is None
    _wait_for_inflight_drain()
    assert pypi_calls == 2

    # Within the 60s error backoff, polls keep serving stale without hammering upstream.
    now[0] += 30.0
    during_backoff = vibe_upgrade.get_latest_version_info("3.2.5", announced_only=True, listed_only=True)
    assert during_backoff["latest"] == "3.2.6"
    assert during_backoff["error"] is None
    assert pypi_calls == 2

    # After 60s error backoff (still within stale window), next poll retries in background and recovers.
    now[0] += 31.0
    mode["pypi"] = "ok_v2"
    retry_trigger = vibe_upgrade.get_latest_version_info("3.2.5", announced_only=True, listed_only=True)
    assert retry_trigger["latest"] == "3.2.6"
    _wait_for_inflight_drain()
    assert pypi_calls == 3

    recovered = vibe_upgrade.get_latest_version_info("3.2.5", announced_only=True, listed_only=True)
    assert recovered["latest"] == "3.2.7"
    assert recovered["error"] is None
    assert pypi_calls == 3

    # Once past the stale window with failing upstream, synchronous fetch surfaces the error.
    now[0] += 300.0 + vibe_upgrade._REMOTE_FEED_STALE_WINDOW_SECONDS + 1.0
    mode["pypi"] = "fail"
    expired_err = vibe_upgrade.get_latest_version_info("3.2.5", announced_only=True, listed_only=True)
    assert expired_err["latest"] is None
    assert expired_err["has_update"] is False
    assert "temporary upstream 503" in str(expired_err["error"])
    assert pypi_calls == 4


def test_cold_get_latest_version_info_overlaps_release_index_and_update_metadata(monkeypatch):
    index_url = "https://example.test/releases-parallel.json"
    pypi_url = "https://example.test/pypi-parallel.json"
    monkeypatch.setenv("AVIBE_RELEASE_INDEX_URL", index_url)
    monkeypatch.setenv("AVIBE_UPDATE_METADATA_URL", pypi_url)

    index_started = threading.Event()
    pypi_started = threading.Event()

    def fake_urlopen(req, timeout=10):
        url = req.full_url
        if url == index_url:
            index_started.set()
            assert pypi_started.wait(timeout=2.0), "update_metadata did not start concurrently"
            time.sleep(0.15)
            return _FakeResponse(_release_index(("3.2.6",)))
        if url == pypi_url:
            pypi_started.set()
            assert index_started.wait(timeout=2.0), "release_index did not start concurrently"
            time.sleep(0.15)
            return _FakeResponse(_pypi_metadata(("3.2.6",)))
        raise AssertionError(f"unexpected url: {url}")

    monkeypatch.setattr(vibe_upgrade.urllib.request, "urlopen", fake_urlopen)

    started = time.perf_counter()
    info = vibe_upgrade.get_latest_version_info("3.2.5", announced_only=True, listed_only=True)
    elapsed = time.perf_counter() - started

    assert info == {
        "current": "3.2.5",
        "latest": "3.2.6",
        "has_update": True,
        "error": None,
        "announced": True,
    }
    assert elapsed < 0.25, f"expected parallel fetches (<0.25s), took {elapsed:.3f}s"

    # Warm reads must not spin up a ThreadPoolExecutor.
    def fail_executor(*_args, **_kwargs):
        raise AssertionError("warm version reads must not spawn ThreadPoolExecutor")

    monkeypatch.setattr(vibe_upgrade, "ThreadPoolExecutor", fail_executor)
    warm = vibe_upgrade.get_latest_version_info("3.2.5", announced_only=True, listed_only=True)
    assert warm == info


def test_parallel_cold_fetch_preserves_error_fallback_semantics(monkeypatch):
    index_url = "https://example.test/releases-fallback.json"
    pypi_url = "https://example.test/pypi-fallback.json"
    monkeypatch.setenv("AVIBE_RELEASE_INDEX_URL", index_url)
    monkeypatch.setenv("AVIBE_UPDATE_METADATA_URL", pypi_url)

    mode = {"index": "fail", "pypi": "ok"}

    def fake_urlopen(req, timeout=10):
        url = req.full_url
        if url == index_url:
            if mode["index"] == "fail":
                raise urllib.error.URLError("index down")
            return _FakeResponse(_release_index(("3.2.6",)))
        if url == pypi_url:
            if mode["pypi"] == "fail":
                raise urllib.error.URLError("pypi down")
            return _FakeResponse(_pypi_metadata(("3.2.6",)))
        raise AssertionError(f"unexpected url: {url}")

    monkeypatch.setattr(vibe_upgrade.urllib.request, "urlopen", fake_urlopen)

    # Explicit prerelease check falls back to stable PyPI offer when release index fails.
    fallback = vibe_upgrade.get_latest_version_info("3.2.5", prereleases=True, announced_only=False, listed_only=False)
    assert fallback == {"current": "3.2.5", "latest": "3.2.6", "has_update": True, "error": None}

    # Unprompted read offers nothing (and no error) when release index is unreachable.
    vibe_upgrade._release_index_reads.clear()
    vibe_upgrade._update_metadata_reads.clear()
    unprompted = vibe_upgrade.get_latest_version_info("3.2.5", announced_only=True, listed_only=True)
    assert unprompted == {
        "current": "3.2.5",
        "latest": "",
        "has_update": False,
        "error": None,
        "announced": False,
    }

    # Update-metadata failure still reports error and returns cleanly.
    vibe_upgrade._release_index_reads.clear()
    vibe_upgrade._update_metadata_reads.clear()
    mode["index"] = "ok"
    mode["pypi"] = "fail"
    failed = vibe_upgrade.get_latest_version_info("3.2.5", announced_only=True, listed_only=True)
    assert failed["latest"] is None
    assert failed["has_update"] is False
    assert "pypi down" in str(failed["error"])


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
