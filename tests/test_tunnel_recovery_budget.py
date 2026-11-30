"""Hermetic recovery timing: fake clocks, DNS and connector processes only."""
from __future__ import annotations

from dataclasses import replace
import socket
import threading
from types import SimpleNamespace

import pytest

from tests.test_remote_access_vibe_cloud import _config
from tests.test_tunnel_recovery import _metrics_sample, _quality, _setup_recovery, _StopMonitor
from tests.test_tunnel_recovery import isolated_recovery as isolated_recovery
from vibe import remote_access, tunnel_quality


class Clock:
    def __init__(self):
        self.now = 2_000_000_000.0

    def monotonic(self):
        return self.now

    time = monotonic
    perf_counter = monotonic


class Response:
    status_code = 200

    def close(self):
        pass


def test_dns_budget_never_blocks_poll_or_accumulates_workers(monkeypatch, caplog):
    clock = Clock()
    entered, release = threading.Event(), threading.Event()
    calls, closed = [], []

    def slow_dns(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return []

    class Session:
        def get(self, url, **kwargs):
            calls.append((url, kwargs))
            socket.getaddrinfo("fake.invalid", 443)
            return Response()

        def close(self):
            closed.append(True)

    monkeypatch.setattr(socket, "getaddrinfo", slow_dns)
    monkeypatch.setattr(tunnel_quality, "time", clock)
    probe = tunnel_quality.BackgroundRequestPathProbe(Session)
    caplog.set_level("INFO")
    assert probe.poll("active", "https://fake.invalid/health") is None
    worker = probe._thread
    try:
        assert entered.wait(1)
        clock.now += 10.49
        assert probe.poll("active", "https://fake.invalid/health") is None
        clock.now += 0.01
        sample = probe.poll("active", "https://fake.invalid/health")
        assert sample.successes == (False, False, False)
        assert sample.diagnostic_only  # Never count a stalled DNS lookup as three transport failures.
        assert "duration_seconds=10.500 result=timeout" in caplog.text
        for _ in range(10):
            clock.now += 15
            assert probe.poll("active", "https://fake.invalid/health") is None
            assert probe._thread is worker
        assert len(calls) == 1
        probe.close()  # Closing the monitor is nonblocking too.
        assert closed == []  # Never close a session in use by the DNS worker.
    finally:
        release.set()
        worker.join(2)
    assert not worker.is_alive()
    assert closed == [True]
    assert len(calls) == 1  # No second/third request after the deadline.
    assert probe.poll("active", None) is None  # Late success is discarded.


def _controlled_probe(monkeypatch, clock, statuses=(200, 503, 204)):
    workers, requests = [], []

    class Thread:
        def __init__(self, target, args, **kwargs):
            self.target, self.args, self.alive = target, args, True
            workers.append(self)

        def start(self):
            pass

        def is_alive(self):
            return self.alive

        def complete(self):
            self.target(*self.args)
            self.alive = False

    class Session:
        def get(self, url, **kwargs):
            status = statuses[len(requests) % len(statuses)]
            requests.append((url, kwargs))
            clock.now += 0.1
            return SimpleNamespace(status_code=status, close=lambda: None)

        def close(self):
            pass

    monkeypatch.setattr(tunnel_quality, "time", clock)
    monkeypatch.setattr(tunnel_quality, "threading", SimpleNamespace(Thread=Thread, Lock=threading.Lock))
    return tunnel_quality.BackgroundRequestPathProbe(Session), workers, requests


def test_probe_preserves_target_attempts_and_2xx_criteria(monkeypatch, caplog):
    clock = Clock()
    probe, workers, requests = _controlled_probe(monkeypatch, clock)
    caplog.set_level("INFO")
    url = "https://fake.invalid/health"
    assert probe.poll((111, url), url) is None
    workers[0].complete()
    sample = probe.poll((111, url), url)
    assert sample.successes == (True, False, True)
    assert sample.latency_ms == (100, 100, 100)
    assert len(requests) == 3
    assert all(target == url and kwargs["allow_redirects"] is False for target, kwargs in requests)
    assert "duration_seconds=0.300 result=failed successes=2 attempts=3" in caplog.text
    # The next window reuses the same persistent session and sampling criteria.
    workers[1].complete()
    assert probe.poll((111, url), url).successes == (True, False, True)
    assert len(requests) == 6
    probe.close()


def test_probe_timeout_preserves_completed_successes(monkeypatch):
    clock = Clock()
    probe, workers, _ = _controlled_probe(monkeypatch, clock)
    url = "https://fake.invalid/health"
    probe.poll("active", url)
    # One successful attempt completed; the second remains in DNS at budget end.
    with probe._lock:
        probe._samples.append(tunnel_quality.RequestPathSample(clock.now, (100,), (True,)))
    clock.now += 10.5
    sample = probe.poll("active", url)
    assert sample.successes == (True, False, False)
    assert sample.diagnostic_only  # Unattempted or unfinished requests are for display only.
    assert probe._thread is workers[0]
    probe.close()


@pytest.mark.parametrize("invalidate", ["connector", "disabled", "protocol", "hostname"])
def test_probe_discards_stale_and_aba_results(monkeypatch, invalidate):
    clock = Clock()
    probe, workers, _ = _controlled_probe(monkeypatch, clock)
    original = (111, "quic", "https://fake.invalid/health")
    probe.poll(original, original[2])
    changed = {
        "connector": (222, original[1], original[2]),
        "disabled": original,
        "protocol": (111, "http2", original[2]),
        "hostname": (111, "quic", "https://other.invalid/health"),
    }[invalidate]
    assert probe.poll(changed, None if invalidate == "disabled" else changed[2]) is None
    workers[0].complete()
    assert probe.poll(original, original[2]) is None


@pytest.mark.parametrize("trigger,state,clears", [
    ("availability", "cooldown", True),
    ("latency", "cooldown", False),
    ("availability", "evaluating", False),
    ("availability", "draining", False),
])
def test_success_clears_only_availability_cooldown(monkeypatch, caplog, trigger, state, clears):
    deadline = tunnel_quality.utc_timestamp(2_000_000_060)
    remote_access._RECOVERY_STATE.update(
        state=state, last_trigger=trigger, next_attempt_at=deadline, attempt_count_window=5,
    )
    before = remote_access._recovery_payload()
    caplog.set_level("INFO")
    remote_access._clear_availability_cooldown(source="public_health_probe")
    if clears:
        assert remote_access._RECOVERY_STATE["next_attempt_at"] is None
        assert remote_access._RECOVERY_STATE["attempt_count_window"] == 0
        assert f"previous_cooldown_deadline={deadline}" in caplog.text
        assert "source=public_health_probe" in caplog.text
    else:
        assert remote_access._recovery_payload() == before


@pytest.mark.parametrize("success", [True, False])
def test_runtime_status_response_is_existing_recovery_signal(monkeypatch, success):
    config = _config()
    config.remote_access.vibe_cloud.backend_url = "https://backend.test"
    config.remote_access.vibe_cloud.instance_secret = "fake-instance-secret"
    monkeypatch.setattr(remote_access, "runtime_status_payload", lambda *a, **kw: {})
    monkeypatch.setattr(remote_access, "_replace_active_hostnames", lambda *a: None)
    remote_access._RECOVERY_STATE.update(
        state="cooldown", last_trigger="availability", attempt_count_window=5,
        next_attempt_at=tunnel_quality.utc_timestamp(2_000_000_060),
    )

    def request(*args, **kwargs):
        if not success:
            raise OSError("fake offline")
        return {}

    monkeypatch.setattr(remote_access, "_json_request", request)
    result = remote_access.report_runtime_status(config)
    assert result["ok"] is success
    assert (remote_access._RECOVERY_STATE["next_attempt_at"] is None) is success


@pytest.mark.parametrize("manual", [True, False])
def test_recovery_finish_logs_mode_and_deadline(monkeypatch, caplog, manual):
    monkeypatch.setattr(remote_access, "_observe_quality_context", lambda *a, **kw: True)
    caplog.set_level("INFO")
    remote_access._finish_recovery(
        trigger="availability", result="failed", previous_median=None, result_median=None, manual=manual,
    )
    deadline = remote_access._RECOVERY_STATE["next_attempt_at"]
    assert f"mode={'manual' if manual else 'automatic'} trigger=availability result=failed cooldown_deadline={deadline}" in caplog.text


@pytest.mark.parametrize("manual", [True, False])
def test_recovery_start_logs_intent_even_for_availability(monkeypatch, caplog, manual):
    started = []

    class Thread:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

        def start(self):
            started.append(self.kwargs)

    monkeypatch.setattr(remote_access, "threading", SimpleNamespace(Thread=Thread))
    monkeypatch.setattr(remote_access, "status", lambda *a, **kw: {"running": True})
    monkeypatch.setattr(remote_access, "_fresh_active_comparison_snapshot", lambda *a, **kw: {"ha_connections": 0})
    caplog.set_level("INFO")
    result = remote_access.optimize_route(trigger="manual" if manual else "availability", automatic_snapshot={"ha_connections": 0})
    assert result["ok"]
    assert started[0]["kwargs"]["manual"] is manual
    assert f"mode={'manual' if manual else 'automatic'} trigger=availability cooldown_deadline=None" in caplog.text


@pytest.mark.parametrize("signal", [None, "public_health_probe", "runtime_status"])
def test_network_return_starts_candidate_within_cap_plus_tick(monkeypatch, tmp_path, signal):
    """Drive the real monitor/admission/worker path; only external IO is fake."""
    real_set = remote_access._set_recovery_state
    config, active_pid, candidate_pid, alive = _setup_recovery(monkeypatch, tmp_path, _quality(180))
    monkeypatch.setattr(remote_access, "_set_recovery_state", real_set)
    clock = Clock()
    started, probes = [], []
    network_back = clock.now + 1
    remote_access._observe_quality_context("quic")
    remote_access._RECOVERY_STATE.update(last_trigger="availability", attempt_count_window=9)
    monkeypatch.setattr(remote_access, "time", clock)
    remote_access._finish_recovery(trigger="availability", result="failed", previous_median=None, result_median=None)

    class Probe:
        def __init__(self, session_factory, *args, **kwargs):
            self.local = session_factory is remote_access._origin_probe_session
            self.previous = None

        def close(self):
            pass

        def poll(self, context, url, *, window_start):
            probes.append(clock.now)
            previous, self.previous = self.previous, window_start
            if previous is None or (not self.local and signal != 'public_health_probe'):
                return None  # Includes a wedged public resolver; direct control is independent.
            success = self.local or (clock.now >= network_back and signal == "public_health_probe")
            return tunnel_quality.RequestPathSample(clock.now, (10,), (success,), previous)

    class Thread:
        def __init__(self, target, args, kwargs, **other):
            self.target, self.args, self.kwargs = target, args, kwargs

        def start(self):
            self.target(*self.args, **self.kwargs)

    def candidate(*args):
        started.append(clock.now)
        raise RuntimeError("fake candidate reached; no process spawned")

    def sleep(seconds):
        clock.now += seconds
        if signal == "runtime_status" and clock.now >= network_back:
            remote_access._clear_availability_cooldown(source="runtime_status")
        if started or clock.now > network_back + 75:
            raise _StopMonitor

    clock.sleep = sleep
    monkeypatch.setattr(remote_access, "threading", SimpleNamespace(Thread=Thread, current_thread=threading.current_thread))
    monkeypatch.setattr(tunnel_quality, "BackgroundRequestPathProbe", Probe)
    monkeypatch.setattr(tunnel_quality, "BackgroundOriginControl", Probe)
    monkeypatch.setattr(tunnel_quality, "scrape_metrics", lambda url: replace(_metrics_sample(connections=0), registered_connections=0))
    monkeypatch.setattr(remote_access, "_effective_protocol", lambda *a: "quic")
    monkeypatch.setattr(remote_access, "_start_candidate_connector", candidate)
    monkeypatch.setattr(remote_access, "_fresh_active_comparison_snapshot", lambda *a, **kw: {**_quality(250), "ha_connections": 0})
    monkeypatch.setattr(remote_access, "status", lambda *a, **kw: {"running": True, "enabled": True})
    monkeypatch.setattr(remote_access, "_reconcile_connector_lifecycle", lambda: None)
    monkeypatch.setattr(remote_access, "_persist_quality_snapshot", lambda *a, **kw: True)
    with pytest.raises(_StopMonitor):
        remote_access._quality_monitor_loop(15, remote_access._quality_state_path())
    assert len(started) == 1
    assert started[0] - network_back <= (15 if signal else 60 + 15)
    assert len(probes) >= 2  # Monitor keeps ticking even with no probe result.
    assert alive == {active_pid, candidate_pid}


@pytest.mark.parametrize(('origin_ms', 'remote_mode', 'expected'), [
    (1200, 'slow', None), (1200, 'outage', None), (None, 'outage', None),
    (8, 'transient', None), (8, 'slow', 'tail_latency'), (8, 'outage', 'availability'),
    (8, 'outage_without_metrics', 'availability'), (8, 'mismatched_origin', None),
    (8, 'http_rejected', None), (8, 'past_origin_errors', None), (8, 'unknown_registration', None),
    (8, 'automatic_off', None), (8, 'dns_failure', None), (8, 'slow_setup', None), (8, 'unwitnessed_200', None),
])
def test_busy_origin_vs_bad_route(monkeypatch, tmp_path, origin_ms, remote_mode, expected):
    """Drive the real monitor, both probe workers and admission; no sockets or processes."""
    real_set = remote_access._set_recovery_state
    config, *unused = _setup_recovery(monkeypatch, tmp_path, _quality(180))
    monkeypatch.setattr(remote_access, '_set_recovery_state', real_set)
    config.ui.setup_host = '::'
    config.save()
    monkeypatch.setenv('VIBE_UI_PORT', '23456')
    monkeypatch.setenv('HTTP_PROXY', 'http://proxy.invalid')
    clock = Clock()
    epoch = clock.now
    monkeypatch.setattr(tunnel_quality, 'scrape_metrics', lambda url: replace(_metrics_sample(), registered_connections=4))
    if remote_mode == 'outage_without_metrics':
        monkeypatch.setattr(tunnel_quality, 'scrape_metrics', lambda url: None)
    if remote_mode == 'automatic_off':
        monkeypatch.setenv('AVIBE_TUNNEL_AUTO_RECOVERY', 'off')
    if remote_mode == 'unknown_registration':
        monkeypatch.setattr(tunnel_quality, 'scrape_metrics', lambda url: tunnel_quality.parse_metrics('', ready=True))
    if remote_mode == 'past_origin_errors':
        def scrape(_url):
            return replace(_metrics_sample(), registered_connections=4, sampled_at=clock.now,
                           request_errors_total=min(10, int((clock.now - epoch) / 15) * 5))
        monkeypatch.setattr(tunnel_quality, 'scrape_metrics', scrape)
    if remote_mode == 'mismatched_origin':
        logs = iter(['http://[::1]:23457'])
        monkeypatch.setattr(remote_access, '_observed_cloudflared_origin_service', lambda: next(logs, None))
    workers, starts, urls, controls, clients = [], [], set(), [], []
    clock.perf_counter = lambda: clock.duration
    clock.duration = 0.

    def get(session, url, **kwargs):
        urls.add(url)
        clients.append((url, session.trust_env, session.headers.get('Host'), session.headers.get('X-Forwarded-Proto')))
        if url == 'http://[::1]:23456/health':
            assert not session.trust_env and session.headers['Host'] == 'alex.avibe.bot'
            if origin_ms is None or (remote_mode == 'past_origin_errors' and clock.now < epoch + 30):
                raise remote_access.requests.Timeout()
            clock.duration += origin_ms / 1000
        else:
            assert url == 'https://alex.avibe.bot/health' and session.trust_env
            if remote_mode == 'http_rejected' or (remote_mode == 'past_origin_errors' and clock.now < epoch + 30):
                return SimpleNamespace(status_code=503, close=lambda: None)
            if remote_mode == 'dns_failure':
                raise remote_access.requests.ConnectionError('could not resolve') from socket.gaierror()
            if remote_mode in {'outage', 'outage_without_metrics', 'mismatched_origin', 'automatic_off'}:
                raise tunnel_quality._HealthResponseTimeout(3150)
            slow = remote_mode == 'slow' or (remote_mode == 'transient' and clock.now == epoch + 150)
            response_ms = 1200 if slow else 5
            clock.duration += response_ms / 1000 + (1.2 if remote_mode in {'slow_setup', 'unwitnessed_200'} else 0)
            if remote_mode != 'unwitnessed_200':
                return SimpleNamespace(status_code=200, close=lambda: None, raw=SimpleNamespace(_avibe_health_response_ms=response_ms))
        return Response()

    class Worker:
        def __init__(self, target, args, **kwargs):
            self.target, self.args, self.live = target, args, True

        def start(self):
            workers.append(self)

        def is_alive(self):
            return self.live

    class Recovery:
        def __init__(self, target, args, kwargs, **other):
            self.trigger = args[1]
            self.run = lambda: target(*args, **kwargs)

        def start(self):
            self.run()

    def start_candidate(*args, **kwargs):
        starts.append((clock.now, remote_access._RECOVERY_THREAD.trigger))
        raise RuntimeError('controlled candidate start; no process spawned')

    def sleep(seconds):
        for worker in workers:
            worker.target(*worker.args)
            worker.live = False
        workers.clear()
        clock.now += seconds
        if clock.now > epoch + 240:
            raise _StopMonitor

    clock.sleep = sleep
    monkeypatch.setattr(remote_access, 'time', clock)
    monkeypatch.setattr(tunnel_quality, 'time', clock)
    monkeypatch.setattr(tunnel_quality, 'threading', SimpleNamespace(Thread=Worker, Lock=threading.Lock))
    monkeypatch.setattr(remote_access, 'threading', SimpleNamespace(Thread=Recovery, current_thread=lambda: remote_access._RECOVERY_THREAD))
    monkeypatch.setattr(remote_access, '_start_candidate_connector', start_candidate)
    original_resolve = remote_access._OriginControlTarget.resolve
    def resolve(target, generation, cfg, url, cover):
        controls.append(cover)
        return original_resolve(target, generation, cfg, url, cover)
    monkeypatch.setattr(remote_access._OriginControlTarget, 'resolve', resolve)
    monkeypatch.setattr(remote_access.requests.Session, 'get', get)
    monkeypatch.setattr(remote_access, 'status', lambda *a: {'running': True, 'enabled': True})
    monkeypatch.setattr(remote_access, '_persist_quality_snapshot', lambda *a, **kw: True)
    with pytest.raises(_StopMonitor):
        remote_access._quality_monitor_loop(15, remote_access._quality_state_path())
    assert len(urls) == (1 if remote_mode == 'mismatched_origin' else 2)
    assert set(clients) <= {('https://alex.avibe.bot/health', True, None, None),
                            ('http://[::1]:23456/health', False, 'alex.avibe.bot', 'https')}
    if remote_mode == 'automatic_off':
        assert controls and not any(controls)
    if expected is None:
        assert starts == []
    else:
        assert 1 <= len(starts) <= 4
        assert all(trigger == expected for _, trigger in starts)
        assert all(b[0] - a[0] >= 15 for a, b in zip(starts, starts[1:]))


@pytest.mark.parametrize('phase', ['tls', 'headers', 'slow_setup', 'slow_response'])
def test_https_adapter_requires_completed_http_write(monkeypatch, phase):
    """The real Requests adapter calls both a TLS and a response wait ReadTimeout."""
    from io import BytesIO
    from urllib3.response import HTTPResponse
    writes = []
    clock = Clock()
    monkeypatch.setattr(tunnel_quality, 'time', clock)
    def connect(conn):
        if phase == 'tls':
            raise TimeoutError('handshake')
        clock.now += 1.2 if phase == 'slow_setup' else .005
        conn.is_verified = True
        conn.sock = SimpleNamespace(settimeout=lambda _: None, sendall=writes.append,
                                    gettimeout=lambda: 1, close=lambda: None)

    def receive_headers(*args, **kwargs):
        clock.now += 1.2 if phase == 'slow_response' else .005
        if phase == 'headers':
            raise TimeoutError('response headers')
        return HTTPResponse(body=BytesIO(b'{}'), status=200, preload_content=False)

    monkeypatch.setattr(socket, 'getaddrinfo', lambda *a: pytest.fail('unexpected DNS'))
    monkeypatch.setattr(socket, 'socket', lambda *a: pytest.fail('unexpected socket'))
    monkeypatch.setattr(tunnel_quality.HTTPSConnection, 'connect', connect)
    monkeypatch.setattr(tunnel_quality.HTTPSConnection, 'getresponse', receive_headers)
    with remote_access._public_probe_session() as session:
        session.trust_env = False
        sample = tunnel_quality.probe_request_path(session, 'https://fixture.invalid/health', attempts=1)
    assert sample.successes == (phase.startswith('slow_'),)
    assert sample.diagnostic_only is (phase == 'tls')
    assert (b'GET /health HTTP/1.1' in b''.join(writes)) is (phase != 'tls')
    if phase.startswith('slow_'):
        assert sample.latency_ms == (1205,)
        assert sample.response_ms == pytest.approx((5 if phase == 'slow_setup' else 1200,), abs=.01)


@pytest.mark.parametrize('setup', [.005, 9.6])
def test_previous_setup_cannot_shorten_an_actionable_response_wait(monkeypatch, setup):
    # Identical 350 ms server responses. Only first-request DNS/setup varies.
    clock = Clock()
    probe, workers, _ = _controlled_probe(monkeypatch, clock)
    attempts = 0
    def get(url, *, timeout, **kwargs):
        nonlocal attempts
        if attempts % 3 == 0:
            clock.now += setup
        attempts += 1
        elapsed = min(.350, timeout)
        clock.now += elapsed
        if elapsed < .350:
            raise tunnel_quality._HealthResponseTimeout(elapsed * 1000)
        return SimpleNamespace(status_code=200, close=lambda: None, raw=SimpleNamespace(_avibe_health_response_ms=350))
    monkeypatch.setattr(probe._session, 'get', get)
    matched = tunnel_quality.MatchedRouteWindow()
    start = clock.now
    probe.poll('active', 'fake', window_start=start)
    for index in range(11):
        tick = start + index * 15
        workers[-1].complete()
        end = clock.now
        clock.now = tick + 15
        public = probe.poll('active', 'fake', window_start=clock.now)
        assert public.successes == ((True, True, True) if setup < 1 else (True, False, False))
        origin = tunnel_quality.RequestPathSample(tick, (5,), (True,), tick, end)
        matched.observe('active', public, origin, now=clock.now)
        assert matched.recovery_path(baseline=None, profile='balanced') is None


def test_relative_tail_explained_by_origin_is_not_route_evidence():
    window = tunnel_quality.MatchedRouteWindow()
    for tick in range(0, 180, 15):
        public = tunnel_quality.RequestPathSample(tick, (285,) * 3, (True,) * 3, tick, tick + 1, response_ms=(285,) * 3)
        origin = tunnel_quality.RequestPathSample(tick, (225,) * 4, (True,) * 4, tick, tick + 1.1)
        assert window.observe('active', public, origin, now=tick + 15)
    # 65 ms baseline = 60 ms route + 5 ms origin. Only the origin changed.
    assert window.recovery_path(baseline=65, profile='balanced') is None


def test_control_covers_stall_after_initial_fast_local_response(monkeypatch):
    clock = Clock()
    start = clock.now
    times = []

    class Session:
        headers = {}

        def get(self, url, **kwargs):
            times.append(clock.now - start)
            clock.now += .005 if clock.now < start + .05 else 1.5
            return Response()

    clock.sleep = lambda n: setattr(clock, 'now', clock.now + n)
    monkeypatch.setattr(tunnel_quality, 'time', clock)
    public = SimpleNamespace(_budget=10.5, pending=lambda t: clock.now < start + 2)
    probe = tunnel_quality.BackgroundOriginControl(Session, public)
    probe._started_at = probe._window_start = start
    probe._run(lambda: ('http://127.0.0.1/health', 'paired.invalid', True))
    result = probe._collect(clock.now - start)
    assert times == pytest.approx([0, .205])
    assert not tunnel_quality.fast_origin(result, clock.now)


def test_trigger_change_and_cooldown_clear_cannot_bypass_common_floor():
    now = 2_000_000_000.
    for previous, emergency in [('tail_latency', True), ('availability', False)]:
        remote_access._RECOVERY_STATE.update(last_attempt_at=tunnel_quality.utc_timestamp(now),
                                             last_trigger=previous, state='cooldown')
        remote_access._clear_availability_cooldown(source='runtime_status')
        assert remote_access._reserve_recovery(object(), manual=False, emergency=emergency, now=now + 14) == 'route_optimization_auto_wait'
        assert remote_access._reserve_recovery(object(), manual=False, emergency=emergency, now=now + 15) is None
        remote_access._RECOVERY_THREAD = None
