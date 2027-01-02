from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import psutil
import pytest

from config.v2_config import V2Config
from tests import process_reaper
from tests.fixtures.control_files import wait_for_file
from tests.test_remote_access_vibe_cloud import _config
from vibe import remote_access, runtime

# Real fake-cloudflared connectors and log sinks, some started by child Pythons.
pytestmark = [pytest.mark.reap_processes, pytest.mark.usefixtures("reap_helper_spawns")]


@pytest.fixture(autouse=True)
def isolated_recovery(monkeypatch):
    monkeypatch.setattr(remote_access, "_RECOVERY_STATE", remote_access.tunnel_quality.empty_recovery())
    monkeypatch.setattr(remote_access, "_RECOVERY_THREAD", None)
    monkeypatch.setattr(remote_access, "_RECOVERY_ADMISSION_RETRY_AT", 0.0)
    monkeypatch.setattr(remote_access, "_RECOVERY_CANCEL_EVENT", threading.Event())
    monkeypatch.setattr(remote_access, "_QUALITY_CONTEXT", None)
    monkeypatch.setattr(remote_access, "_PREFERRED_PROTOCOL", None)
    monkeypatch.setattr(remote_access, "_PREFERRED_PROTOCOL_RECORD", None)
    monkeypatch.setattr(remote_access, "_QUALITY_EVALUATOR", remote_access.tunnel_quality.QualityEvaluator())
    monkeypatch.setattr(remote_access, "_QUALITY_MONITOR_STARTED", False)
    monkeypatch.setattr(remote_access, "_report_runtime_status_async", lambda *args, **kwargs: None)


def _quality(median: float) -> dict:
    return {
        "ha_connections": 4,
        "rtt_ms": {"min": median - 20, "median": median, "max": median + 40},
        "request_errors_per_minute": 0,
        "packet_loss_per_minute": 0,
    }


def _request_path(
    p50: float,
    p95: float,
    p99: float,
    *,
    slow_rate: float = 0.0,
    failure_rate: float = 0.0,
) -> dict:
    return {
        "source": "synthetic_local",
        "status": "degraded" if p95 >= 750 or slow_rate >= 0.05 else "healthy",
        "confidence": "high",
        "window_seconds": 180,
        "sample_count": 100,
        "success_count": round(100 * (1 - failure_rate)),
        "latency_ms": {"p50": p50, "p95": p95, "p99": p99, "max": p99},
        "failure_rate": failure_rate,
        "slow_request_rate": {
            "over_500_ms": slow_rate,
            "over_1000_ms": slow_rate,
            "over_2000_ms": 0.0,
        },
        "baseline_p95_ms": 250.0,
    }


def _metrics_sample(*, connections: int = 4) -> remote_access.tunnel_quality.MetricsSample:
    return remote_access.tunnel_quality.MetricsSample(
        sampled_at=time.time(),
        ready=connections > 0,
        ha_connections=connections,
        edge_locations=("sin01", "sin02"),
        smoothed_rtt_ms=(70, 75, 80, 85),
        request_errors_total=0,
        packet_loss_total=0,
        closed_connections_total=0,
    )


def _setup_recovery(monkeypatch, tmp_path, candidate_quality: dict):
    from vibe import connection_runtime
    monkeypatch.setattr(connection_runtime, '_handoff_owner', lambda *args: None)
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    config = _config()
    config.remote_access.vibe_cloud.tunnel_token = "tunnel-token"
    config.save()
    binary = "/usr/local/bin/cloudflared"
    active_pid = 111
    candidate_pid = 222
    alive = {active_pid, candidate_pid}
    remote_access._RECOVERY_CANCEL_EVENT.clear()
    remote_access._pid_path().parent.mkdir(parents=True, exist_ok=True)
    remote_access._pid_path().write_text(str(active_pid), encoding="utf-8")
    remote_access._write_state(active_pid, config, binary, "http://127.0.0.1:29001")

    monkeypatch.setattr(remote_access, "tunnel_quality_snapshot", lambda: _quality(250))
    monkeypatch.setattr(remote_access, "_set_recovery_state", lambda **changes: changes)
    monkeypatch.setattr(remote_access, "_report_runtime_status_async", lambda *args, **kwargs: None)
    monkeypatch.setattr(remote_access, "_resolve_binary", lambda loaded: binary)
    monkeypatch.setattr(remote_access, "_allocate_metrics_url", lambda: "http://127.0.0.1:29002")
    monkeypatch.setattr(remote_access, "_wait_candidate_ready", lambda pid, url: True)
    monkeypatch.setattr(remote_access, "_candidate_average_snapshot", lambda url, **kw: candidate_quality)
    monkeypatch.setattr(remote_access.tunnel_quality, "scrape_metrics", lambda url: _metrics_sample())
    monkeypatch.setattr(remote_access, "pid_belongs_to_another_home", lambda pid: False)
    monkeypatch.setattr(runtime, "pid_alive", lambda pid: pid in alive)
    monkeypatch.setattr(runtime, 'process_create_time', lambda pid: None)
    monkeypatch.setattr(runtime, "get_process_command", lambda pid: f"{binary} tunnel run")

    class ReadyResponse:
        ok = True

    monkeypatch.setattr(remote_access.tunnel_quality, "local_get", lambda *args, **kwargs: ReadyResponse())

    def spawn_background(args, pid_path, stdout_name, stderr_name, env=None, *, bind_process_home):
        pid_path.write_text(str(candidate_pid), encoding="utf-8")
        return candidate_pid

    monkeypatch.setattr(runtime, "spawn_background", spawn_background)

    class Child:
        def __init__(self, pid):
            self.pid = pid

        def terminate(self):
            if not runtime.stop_pid(self.pid, timeout=None):
                raise PermissionError

    from types import SimpleNamespace
    monkeypatch.setattr(remote_access, 'psutil', SimpleNamespace(**{**vars(psutil), 'Process': Child}))
    monkeypatch.setattr(remote_access.tunnel_renewal, '_metrics', lambda *a, **kw: b'cloudflared_tunnel_concurrent_requests_per_tunnel 0\n')
    return config, active_pid, candidate_pid, alive


@pytest.mark.parametrize('case', [
    'near_original', 'near_candidate', 'never', 'tie', 'small_gap', 'no_rtt', 'partial',
    'different_token', 'missing_token', 'different_program', 'lost_at_commit', 'noisy', 'changed_edge',
    'stale_quic', 'drain_failed', 'exits_during_drain', 'relative_floor', 'worse_max',
    'connection_closed', 'new_error', 'new_loss',
])
def test_ra_tq_042_recovered_original(monkeypatch, tmp_path, caplog, case):
    """RA-TQ-042: the pre-break sample cannot decide a recovered original's fate.

    RA-TQ-033 covers a dead route, not a second live route returning during evaluation.
    Replay the registration times, not the owner's RTTs (those were not recorded).
    """
    from dataclasses import replace
    from types import SimpleNamespace

    from vibe import connection_runtime
    owner = connection_runtime._handoff_owner
    real_wait = remote_access._wait_candidate_ready
    evaluate = remote_access._candidate_average_snapshot
    set_state = remote_access._set_recovery_state
    config, first, second, alive = _setup_recovery(monkeypatch, tmp_path, _quality(200))
    monkeypatch.setattr(remote_access, '_candidate_average_snapshot', evaluate)
    monkeypatch.setattr(remote_access, '_set_recovery_state', set_state)
    monkeypatch.setattr(remote_access, '_PREFERRED_PROTOCOL', 'quic')
    monkeypatch.setattr(remote_access, '_wait_candidate_ready', real_wait)
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(remote_access, 'time', SimpleNamespace(
        monotonic=lambda: clock.now, time=time.time, sleep=lambda seconds: setattr(clock, 'now', clock.now + seconds),
    ))
    binary = tmp_path / 'cloudflared'
    binary.touch()
    monkeypatch.setattr(remote_access, '_resolve_binary', lambda _: str(binary))
    old_url = 'http://127.0.0.1:29001'
    config.remote_access.vibe_cloud.transport_protocol = 'quic'
    config.save()
    remote_access._write_state(first, config, str(binary), old_url, 'quic')
    state = remote_access._read_state()
    if case == 'different_token':
        state['tunnel_token_sha256'] = 'a' * 64
    if case == 'missing_token':
        del state['tunnel_token_sha256']
    runtime.write_json(remote_access._state_path(), state)
    other = tmp_path / 'other'
    other.touch()
    fake_process = lambda pid: SimpleNamespace(
        exe=lambda: str(other if pid == first and case == 'different_program' else binary),
        create_time=lambda: float(pid),
        net_connections=lambda **kw: [SimpleNamespace(status=psutil.CONN_LISTEN,
            laddr=('127.0.0.1', 29001 if pid == first else 29002))],
    )
    monkeypatch.setattr(connection_runtime, '_handoff_owner', owner)
    monkeypatch.setattr(connection_runtime, 'psutil', SimpleNamespace(
        Process=fake_process, CONN_LISTEN=psutil.CONN_LISTEN, Error=psutil.Error,
    ))
    samples = []

    def scrape(url, **kw):
        original = url == old_url
        samples.append((clock.now, original))
        count = (0 if clock.now < 7 else 1 if clock.now < 17 else 4) if original else (4 if clock.now >= 6 else 1)
        if original and (case == 'never' or case == 'lost_at_commit' and clock.now >= 51):
            count = 0
        if original and case == 'partial':
            count = min(count, 3)
        near = original != (case == 'near_candidate')
        rtt = 70 if near else 210
        if case in ('tie', 'small_gap'):
            rtt = 70 if original or case == 'tie' else 85
        if original and case == 'relative_floor':
            rtt = 160  # >30 ms, but under 25% of the old 210 ms baseline.
        if original and case == 'noisy' and clock.now >= 41:
            rtt = 240
        edges = ('sin24', 'sin16', 'sin12', 'sin06') if near else ('sea08', 'yvr02', 'yvr01', 'sea08')
        if original and case == 'changed_edge' and clock.now >= 41:
            edges = ('hkg01',) * 4
        lines = ['cloudflared_tunnel_ha_connections 4']
        if original and clock.now >= 41:
            counter = {'connection_closed': 'quic_client_closed_connections',
                       'new_error': 'cloudflared_tunnel_request_errors',
                       'new_loss': 'quic_client_lost_packets{conn_index="0",reason="timeout"}'}.get(case)
            if counter:
                lines.append(f'{counter} {clock.now}')
        for i in reversed(range(4)):
            lines.append(f'cloudflared_tunnel_server_locations{{connection_id="{i}",edge_location="{edges[i]}"}} 1')
            if not (original and case == 'no_rtt'):
                value = 245 if original and case == 'worse_max' and i == 3 else rtt + i
                lines.append(f'quic_client_smoothed_rtt{{conn_index="{i}"}} {value}')
                received = 100 if original and case == 'stale_quic' else 100 + clock.now
                lines.append(f'quic_client_receive_bytes{{conn_index="{i}"}} {received}')
        return remote_access.tunnel_quality.parse_metrics('\n'.join(lines), ready=count > 0,
                                                          registered_connections=count, now=clock.now)

    monkeypatch.setattr(remote_access.tunnel_quality, 'scrape_metrics', scrape)
    if case == 'near_original':
        # Same generation after retention: stale partial evidence is not cleared
        # by the normal generation change. It must not admit a third connector.
        assert remote_access._observe_quality_context('quic')
        evaluator = remote_access._QUALITY_EVALUATOR
        matched = remote_access.tunnel_quality.MatchedRouteWindow()
        for tick in range(4):
            outage = replace(_metrics_sample(connections=1), sampled_at=tick * 15, registered_connections=1)
            degraded = evaluator.update(outage)
        assert evaluator.automatic_decision(degraded, outage, matched, 'balanced')[0] == 'availability'
    stopped = []

    def stop(pid, timeout):
        stopped.append((pid, timeout, remote_access._read_pid()))
        if case == 'drain_failed':
            return False
        alive.remove(pid)
        if case == 'exits_during_drain':
            alive.remove(first)
        return True

    monkeypatch.setattr(runtime, 'stop_pid', stop)
    caplog.set_level('INFO')
    remote_access._run_route_optimization(config, 'availability', {**_quality(70), 'ha_connections': 0, 'protocol': 'quic'})
    winner, loser = (first, second) if case in ('near_original', 'drain_failed', 'exits_during_drain') else (second, first)
    assert remote_access._read_pid() == winner
    assert stopped == [(loser, remote_access.RECOVERY_DRAIN_SECONDS, winner)]
    state = remote_access._read_state()
    if case == 'drain_failed':
        assert alive == {first, second}
        assert state['candidate'] is None and not remote_access._candidate_pid_path().exists()
        assert state['draining']['pid'] == second
        assert remote_access._recovery_payload()['last_result'] == 'failed'
        with remote_access._RECOVERY_LOCK:
            assert remote_access._connector_lane_reserved_locked()
        alive.remove(second)  # The graceful stop completed after the worker's timeout.
        remote_access._reconcile_connector_lifecycle()
        assert remote_access._state_connector('draining') is None
        assert alive == {first} and remote_access._read_pid() == first
        with remote_access._RECOVERY_LOCK:
            assert not remote_access._connector_lane_reserved_locked()
        assert stopped == [(second, remote_access.RECOVERY_DRAIN_SECONDS, first)]
        return
    if case == 'exits_during_drain':
        assert not alive and not state['candidate']
        assert remote_access._recovery_payload()['last_result'] == 'failed'
        return
    assert alive == {winner}
    assert state['active']['pid'] == winner and not state['candidate'] and not state['draining']
    assert state['tunnel_token_sha256'] == remote_access._runtime_signature(config, str(binary))['tunnel_token_sha256']
    assert remote_access._recovery_payload()['last_result'] == 'improved'
    assert remote_access._recovery_payload()['attempt_count_window'] == 0
    assert clock.now == 51
    if case == 'near_original':
        assert remote_access._QUALITY_EVALUATOR is evaluator
        assert evaluator.automatic_decision(degraded, outage, matched, 'balanced')[0] is None
        # A later fresh outage still qualifies, without a timer-based retry.
        fresh = replace(outage, sampled_at=outage.sampled_at + 60, ready=False, ha_connections=0, registered_connections=0)
        assert evaluator.automatic_decision(evaluator.update(fresh), fresh, matched, 'balanced')[0] == 'availability'
        assert len([t for t, old in samples if old and t >= 17]) >= 3
        assert 'sin24' in caplog.text and 'sea08' in caplog.text
        assert '127.0.0.1' not in caplog.text and state['tunnel_token_sha256'] not in caplog.text


class _RetirementSignalFault:
    """Delegate OS operations except TERM/KILL for the one recorded child."""

    def __init__(self, loser, before_refusal=lambda: None):
        self.loser = loser
        self.before_refusal = before_refusal
        self.refuse = True
        self.calls = []

    def __getattr__(self, key):
        return getattr(os, key)

    def kill(self, pid, signum):
        import signal

        if signum == 0:
            return os.kill(pid, signum)
        self.calls.append((pid, int(signum)))
        assert pid == self.loser and signum in (signal.SIGTERM, signal.SIGKILL), 'unexpected signal target'
        if self.refuse:
            self.before_refusal()
            raise PermissionError('fixture: refusing the retirement signal')
        return os.kill(pid, signum)


def _finish_retirement_after_restart():
    """Fresh Python: read the actual PID files, run actual status and monitor cleanup."""
    import signal

    winner = remote_access._read_pid()
    drain = remote_access._state_connector('draining')
    loser = drain['pid']
    birth = runtime.process_create_time(loser)
    assert birth is not None
    assert remote_access._cloudflared_pid_state(winner) == 'dead'
    assert remote_access._cloudflared_pid_state(loser) == 'cloudflared'
    fault = _RetirementSignalFault(loser)
    runtime.os = fault
    config = V2Config.load()

    def blocked():
        assert remote_access._state_connector('draining') == drain, 'status erased the real tracked drain'
        assert remote_access._cloudflared_pid_state(loser) == 'cloudflared'
        assert runtime.process_create_time(loser) == birth
        with remote_access._RECOVERY_LOCK:
            assert remote_access._connector_lane_reserved_locked(), 'a tracked drain failed to reserve the lane'
        assert not remote_access._connector_can_start_in_monitor(config)

    blocked()
    status = remote_access.status(config)
    assert status['running'] is False and status['pid_state'] == 'dead'
    assert status['connector_presence'] == 'running'
    assert remote_access._read_pid() is None, 'status did not acquire the cleanup lock'
    blocked()
    remote_access._reconcile_connector_lifecycle()
    assert fault.calls == [(loser, signal.SIGTERM)]
    blocked()
    schedule = remote_access._ConnectorRestartSchedule()
    assert remote_access.connector_requested()
    assert not remote_access._restart_exited_connector(config, schedule, 1000)
    assert not remote_access._restart_exited_connector(config, schedule, 1100)
    assert schedule.due_at is None and schedule.attempts == 0
    assert fault.calls == [(loser, signal.SIGTERM)]
    fault.refuse = False
    remote_access._reconcile_connector_lifecycle()
    assert fault.calls == [(loser, signal.SIGTERM)] * 2
    assert not runtime.pid_alive(loser) and remote_access._state_connector('draining') is None
    with remote_access._RECOVERY_LOCK:
        assert not remote_access._connector_lane_reserved_locked()
    assert remote_access._connector_can_start_in_monitor(config)
    assert not remote_access._restart_exited_connector(config, schedule, 1200)
    assert schedule.due_at == 1200 + schedule.delay_seconds


def _start_fixture_original(monkeypatch, tmp_path, keep_original):
    import shutil
    from urllib.parse import urlsplit

    from core.process_isolation import PROCESS_HOME_ENV

    monkeypatch.setenv('AVIBE_HOME', str(tmp_path))
    monkeypatch.setattr(runtime, 'get_working_dir', lambda: tmp_path)
    binary = tmp_path / 'cloudflared'
    binary.symlink_to(sys.executable)
    shutil.copyfile(Path(__file__).with_name('fixtures') / 'renewal_connector.py', tmp_path / 'tunnel')
    (tmp_path / 'default.rtt').write_text('210')
    config = _config()
    cloud = config.remote_access.vibe_cloud
    cloud.tunnel_token = 'fixture-token'
    cloud.cloudflared_path = str(binary)
    cloud.transport_protocol = 'quic'
    config.save()
    url = remote_access._allocate_metrics_url()
    (tmp_path / f'{urlsplit(url).port}.rtt').write_text('70' if keep_original else '210')
    original = remote_access._spawn_connector(config, 'quic', remote_access._connector_command(str(binary), url))
    remote_access._write_state(original, config, str(binary), url, 'quic')
    remote_access._connector_requested_path().touch()
    assert remote_access._wait_candidate_ready(original, url)
    assert psutil.Process(original).environ()[PROCESS_HOME_ENV] == str(tmp_path.resolve())

    return config, original, url


class _SamplingClock:
    # Real listeners need the full startup deadline. Compress only the phase
    # under test, not the entire optimizer (including spawn and readiness).
    now = 0.0

    def during(self, patch, name):
        original = getattr(remote_access, name)

        def accelerated(*args, **kwargs):
            with patch.context() as scope:
                scope.setattr(remote_access, 'time', self)
                return original(*args, **kwargs)

        patch.setattr(remote_access, name, accelerated)

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        time.sleep(.03)
        self.now += seconds

    def __getattr__(self, key):
        return getattr(time, key)


@pytest.mark.skipif(os.name != 'posix', reason='POSIX process identity and signals')
def test_ra_tq_042_recovered_original_retires_real_candidate(monkeypatch, tmp_path, request):
    """Script line loss and RTTs, not the choice, the signal or either listener's lifetime."""
    from urllib.parse import urlsplit

    config, original, url = _start_fixture_original(monkeypatch, tmp_path, True)

    def cleanup():
        assert remote_access.stop(config)['ok']

    request.addfinalizer(cleanup)
    birth = psutil.Process(original).create_time()
    lines = tmp_path / f'{urlsplit(url).port}.lines'
    scrape = remote_access.tunnel_quality.scrape_metrics
    assert scrape(url, local=True).registered_connections == 4
    lines.write_text('0')
    assert scrape(url, local=True).registered_connections == 0
    candidate = None

    class RecoveryClock(_SamplingClock):
        def sleep(self, seconds):
            nonlocal candidate
            if seconds == 5 and candidate is None:
                # The first evaluation pair has finished while the original was down.
                candidate = remote_access._state_connector('candidate')
                assert candidate['pid'] != original and candidate['metrics_url'] != url
                assert scrape(candidate['metrics_url'], local=True).registered_connections == 4
                assert scrape(url, local=True).registered_connections == 0
                lines.write_text('4')
                assert scrape(url, local=True).registered_connections == 4
            super().sleep(seconds)

    with monkeypatch.context() as patch:
        RecoveryClock().during(patch, '_candidate_average_snapshot')
        remote_access._run_route_optimization(config, 'availability',
                                             {**_quality(70), 'ha_connections': 0, 'protocol': 'quic'})
    assert candidate is not None
    state = remote_access._read_state()
    assert state['active']['pid'] == remote_access._read_pid() == original, 'recovered faster original was replaced'
    assert state['active']['metrics_url'] == url and psutil.Process(original).create_time() == birth
    assert not state.get('candidate') and not state.get('draining')
    assert not remote_access._candidate_pid_path().exists()
    assert remote_access._recovery_payload()['last_result'] == 'improved'
    assert not runtime.pid_alive(candidate['pid'])
    with pytest.raises(ConnectionRefusedError):
        scrape(candidate['metrics_url'], local=True)
    assert scrape(url, local=True).registered_connections == 4
    assert list(map(int, (tmp_path / 'connector-starts').read_text().split())) == [original, candidate['pid']]


@pytest.mark.skipif(os.name != 'posix', reason='POSIX process identity and signals')
def test_readiness_timeout_discards_only_the_unregistered_candidate(monkeypatch, tmp_path):
    import signal

    config, original, url = _start_fixture_original(monkeypatch, tmp_path, False)
    try:
        # Force the opposite order from the retirement tests: the deadline
        # comes first. Only the new child inherits zero registered lines.
        clock = _SamplingClock()
        fault = _RetirementSignalFault(None)
        fault.refuse = False
        start = remote_access._start_candidate_connector

        def observe_start(*args, **kwargs):
            fault.loser, metrics = start(*args, **kwargs)
            assert fault.loser != original
            return fault.loser, metrics

        with monkeypatch.context() as patch:
            patch.setenv('TEST_CONNECTOR_LINES', '0')
            patch.setattr(remote_access, '_start_candidate_connector', observe_start)
            clock.during(patch, '_wait_candidate_ready')
            patch.setattr(runtime, 'os', fault)
            remote_access._run_route_optimization(config, 'availability',
                                                 {**_quality(70), 'ha_connections': 0, 'protocol': 'quic'})
        assert clock.now >= remote_access.RECOVERY_READY_TIMEOUT_SECONDS
        assert fault.calls == [(fault.loser, signal.SIGTERM)] and not runtime.pid_alive(fault.loser)
        assert remote_access._read_pid() == original and not remote_access._state_connector('candidate')
        assert remote_access.tunnel_quality.scrape_metrics(url, local=True).registered_connections == 4
    finally:
        remote_access.stop(config)


@pytest.mark.skipif(os.name != 'posix', reason='POSIX process identity and signals')
@pytest.mark.parametrize('keep_original', [False, True], ids=['ordinary', 'keep_original'])
@pytest.mark.parametrize('early_exit', [False, True], ids=['winner_exits_after', 'winner_exits_before'])
def test_retirement_signal_refusal_survives_status_and_restart(monkeypatch, tmp_path, keep_original, early_exit):
    import signal

    config, original, _ = _start_fixture_original(monkeypatch, tmp_path, keep_original)

    def exit_winner():
        winner = remote_access._read_pid()
        assert winner and winner != fault.loser
        winner_process = psutil.Process(winner)
        winner_process.send_signal(signal.SIGTERM)
        deadline = time.monotonic() + 5
        while runtime.pid_alive(winner):
            assert time.monotonic() < deadline, 'test winner did not exit'
            time.sleep(.02)

    fault = _RetirementSignalFault(original, exit_winner if early_exit else lambda: None)
    # The candidate PID is allocated by the actual spawn; verify which process
    # the optimizer chose to retire before injecting a signal failure.
    real_spawn = remote_access._spawn_connector

    def observe_spawn(*args, **kwargs):
        pid = real_spawn(*args, **kwargs)
        if keep_original:
            fault.loser = pid
        return pid

    with monkeypatch.context() as patch:
        _SamplingClock().during(patch, '_candidate_average_snapshot')
        patch.setattr(remote_access, '_spawn_connector', observe_spawn)
        patch.setattr(runtime, 'os', fault)
        remote_access._run_route_optimization(config, 'availability',
                                             {**_quality(70), 'ha_connections': 0, 'protocol': 'quic'})
    drain = remote_access._state_connector('draining')
    winner = remote_access._read_pid()
    assert drain and drain['pid'] == fault.loser and winner != fault.loser
    assert (winner == original) is keep_original
    assert remote_access._recovery_payload()['last_result'] == ('failed' if keep_original else 'improved')
    assert fault.calls == [(fault.loser, signal.SIGTERM)]
    assert remote_access._cloudflared_pid_state(fault.loser) == 'cloudflared'
    assert not remote_access._candidate_pid_path().exists()
    with remote_access._RECOVERY_LOCK:
        assert remote_access._connector_lane_reserved_locked(), 'a tracked drain failed to reserve the lane'
    if not early_exit:
        exit_winner()
    assert remote_access._read_pid() == winner
    assert remote_access._cloudflared_pid_state(winner) == 'dead'
    result = subprocess.run([sys.executable, '-c',
                            'from tests.test_tunnel_recovery import _finish_retirement_after_restart as check; check()'],
                            cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr
    assert remote_access._state_connector('draining') is None
    assert not runtime.pid_alive(fault.loser)
    assert set(map(int, (tmp_path / 'connector-starts').read_text().split())) == {winner, fault.loser}
    assert remote_access._connector_can_start_in_monitor(config)


def _restart_from_stale_drain():
    """Run the monitor in a new interpreter, without an installer or external reporting."""
    from unittest.mock import patch

    config = V2Config.load()
    home = Path(os.environ['AVIBE_HOME'])
    drain = remote_access._state_connector('draining')
    assert drain
    # A reused PID with an unreadable command must be released on birth evidence alone.
    if sys.argv[1] == 'reused_pid':
        command = runtime.get_process_command
        runtime.get_process_command = lambda pid: '' if pid == drain['pid'] else command(pid)
        assert remote_access._cloudflared_pid_state(drain['pid']) == 'unknown'
        assert runtime.process_create_time(drain['pid']) > drain['started_at']
    else:
        assert remote_access._cloudflared_pid_state(drain['pid']) == 'dead'
    with (patch.object(runtime, 'get_working_dir', return_value=home),
          patch.object(remote_access, '_ensure_cloudflared_pin', return_value=None),
          patch.object(remote_access, '_version', return_value='fixture'),
          patch.object(remote_access, '_report_runtime_status_async'),
          patch.object(runtime, 'stop_pid', side_effect=AssertionError('unexpected stop'))):
        schedule = remote_access._ConnectorRestartSchedule()
        remote_access._reconcile_connector_lifecycle()
        assert remote_access._state_connector('draining') is None, 'stale drain still reserves the lane'
        assert not remote_access._restart_exited_connector(config, schedule, 1000)
        assert remote_access._restart_exited_connector(config, schedule, 1000 + schedule.delay_seconds)
        assert not remote_access._restart_exited_connector(config, schedule, 2000)
        assert remote_access._cloudflared_pid_state(remote_access._read_pid()) == 'cloudflared'


@pytest.mark.skipif(os.name != 'posix', reason='POSIX process identity and signals')
@pytest.mark.parametrize('power_state', ['dead_drain', 'reused_pid', 'both_dead'])
def test_ra_tq_042_stale_drain_after_power_loss(monkeypatch, tmp_path, request, power_state):
    """A stale drain must neither signal a stranger nor prevent the one requested restart."""
    config, original, url = _start_fixture_original(monkeypatch, tmp_path, True)
    request.addfinalizer(lambda: remote_access.stop(config))
    assert runtime.stop_pid(original, timeout=5)
    assert remote_access._cloudflared_pid_state(original) == 'dead'
    drain = {'pid': original, 'started_at': time.time() - 900, 'metrics_url': url}
    if power_state == 'both_dead':
        other = subprocess.run([sys.executable, '-c', 'import os; print(os.getpid())'],
                               check=True, text=True, capture_output=True, timeout=5)
        drain['pid'] = int(other.stdout)
    else:
        remote_access._replace_state_connector('active', None)
        remote_access._pid_path().unlink(missing_ok=True)
    with subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']) as stranger:
        try:
            if power_state == 'reused_pid':
                drain['pid'] = stranger.pid
            remote_access._replace_state_connector('draining', drain)
            result = subprocess.run([sys.executable, '-c',
                                     'from tests.test_tunnel_recovery import _restart_from_stale_drain; '
                                     '_restart_from_stale_drain()', power_state], cwd=Path(__file__).resolve().parents[1],
                                    capture_output=True, text=True, timeout=25)
            assert result.returncode == 0, result.stderr
            assert stranger.poll() is None
            assert remote_access._state_connector('draining') is None
            assert list(map(int, (tmp_path / 'connector-starts').read_text().split())) == [original, remote_access._read_pid()]
        finally:
            stranger.terminate()


def test_optimizer_renewal_busy_cannot_clear_another_candidate(monkeypatch, tmp_path):
    config, _, _, _ = _setup_recovery(monkeypatch, tmp_path, _quality(200))
    candidate = {'pid': 333, 'metrics_url': 'http://127.0.0.1:29003'}
    remote_access._replace_state_connector('candidate', candidate)
    remote_access._candidate_pid_path().write_text('333', encoding='utf-8')

    def busy(*_args, **_kwargs):
        raise RuntimeError('remote_access_busy')

    monkeypatch.setattr(remote_access, '_start_candidate_connector', busy)
    before = remote_access._recovery_payload()
    remote_access._run_route_optimization(config, 'availability', {'ha_connections': 0})
    assert remote_access._state_connector('candidate') == candidate
    assert remote_access._candidate_pid_path().read_text(encoding='utf-8') == '333'
    assert remote_access._recovery_payload() == before


def test_optimizer_renewal_busy_paces_automatic_admission_without_debt(monkeypatch, tmp_path):
    from types import SimpleNamespace

    config, _, _, _ = _setup_recovery(monkeypatch, tmp_path, _quality(200))
    clock = SimpleNamespace(now=1000.0)
    monkeypatch.setattr(remote_access, 'time', SimpleNamespace(time=lambda: clock.now))
    reports = []
    monkeypatch.setattr(remote_access, '_report_runtime_status_async', lambda **kw: reports.append(kw['event']))

    def busy(*_args, **_kwargs):
        raise RuntimeError('remote_access_busy')

    monkeypatch.setattr(remote_access, '_start_candidate_connector', busy)
    for elapsed in range(0, 100, 10):
        clock.now = 1000 + elapsed
        remote_access._normalize_recovery_schedule(legacy=False, now=clock.now)
        if remote_access._reserve_recovery(threading.current_thread(), manual=False, emergency=True, now=clock.now) is None:
            remote_access._run_route_optimization(config, 'availability', {'ha_connections': 0})
    assert reports == ['route_optimization_started'] * 2
    assert remote_access._recovery_payload()['last_attempt_at'] is None
    assert remote_access._recovery_payload()['attempt_count_window'] == 0
    assert remote_access._reserve_recovery(threading.current_thread(), manual=False, emergency=False,
                                          now=clock.now, renewal=True) is None


@pytest.mark.parametrize('trigger, prior_trigger', [('availability', 'latency'), ('tail_latency', 'availability')])
def test_optimizer_renewal_busy_does_not_replace_prior_episode(monkeypatch, tmp_path, trigger, prior_trigger):
    set_state = remote_access._set_recovery_state
    config, _, _, _ = _setup_recovery(monkeypatch, tmp_path, _quality(200))
    monkeypatch.setattr(remote_access, '_set_recovery_state', set_state)
    monkeypatch.setattr(remote_access, 'status', lambda _config: {'running': True, 'enabled': True})
    starts = []
    clock = time.time()
    prior_deadline = remote_access.tunnel_quality.utc_timestamp(clock + 300)
    set_state(state='cooldown', last_trigger=prior_trigger, last_result='failed', attempt_count_window=3,
              last_attempt_at=remote_access.tunnel_quality.utc_timestamp(clock - 30), next_attempt_at=prior_deadline)

    class SynchronousWorker:
        def __init__(self, *, target, args, kwargs, **_opts):
            self.target, self.args, self.kwargs = target, args, kwargs

        def start(self):
            self.target(*self.args, **self.kwargs)

    from types import SimpleNamespace
    monkeypatch.setattr(remote_access, 'threading', SimpleNamespace(
        Thread=SynchronousWorker, current_thread=lambda: remote_access._RECOVERY_THREAD,
    ))

    def busy(*_args, **_kwargs):
        starts.append(True)
        raise RuntimeError('remote_access_busy')

    monkeypatch.setattr(remote_access, '_start_candidate_connector', busy)
    previous = remote_access._recovery_payload()
    if trigger == 'availability':
        assert remote_access.optimize_route(config, trigger=trigger, automatic_snapshot={'ha_connections': 0})['ok']
    else:
        # Explicit optimization ignores prior automatic debt and can then be
        # classified as tail latency using fresh active measurements.
        evidence = {'ha_connections': 4, 'protocol': 'quic', 'request_path': _request_path(550, 900, 1200), 'rtt_ms': None}
        monkeypatch.setattr(remote_access, '_fresh_active_comparison_snapshot', lambda *_args, **_kwargs: evidence)
        monkeypatch.setattr(remote_access, '_measure_promoted_route', lambda *_args, **_kwargs: (evidence['request_path'], evidence))
        assert remote_access.optimize_route(config)['ok']
    assert starts == [True] and remote_access._recovery_payload() == previous
    admission = remote_access._RECOVERY_ADMISSION_RETRY_AT
    with remote_access._RECOVERY_LOCK:
        assert remote_access._recovery_refusal_locked(manual=False, emergency=True, now=admission - 1) == 'route_optimization_auto_wait'
        expected = None if prior_trigger == 'latency' else 'route_optimization_auto_wait'
        assert remote_access._recovery_refusal_locked(manual=False, emergency=True, now=admission + 1) == expected
        assert remote_access._recovery_refusal_locked(manual=False, emergency=False, now=admission + 1) == 'route_optimization_auto_wait'


@pytest.mark.parametrize('trigger', ['availability', 'tail_latency'])
def test_recovery_post_spawn_bookkeeping_does_not_invert_locks(monkeypatch, tmp_path, trigger):
    set_state = remote_access._set_recovery_state
    config, _, _, alive = _setup_recovery(monkeypatch, tmp_path, _quality(200))
    start_candidate = remote_access._start_candidate_connector
    spawned = threading.Event()
    recovery_held = threading.Event()
    bookkeeping_entered = threading.Event()
    contender_acquired_connector = []

    def synchronized_start(*args, **kwargs):
        result = start_candidate(*args, **kwargs)
        # The optimizer is holding the real connector RLock at this seam.
        spawned.set()
        assert recovery_held.wait(5), 'contender never acquired recovery lock'
        return result

    def announce_bookkeeping(**changes):
        if changes == {'last_trigger': trigger}:
            bookkeeping_entered.set()
        return set_state(**changes)

    def contend():
        if not spawned.wait(5):
            return
        with remote_access._RECOVERY_LOCK:
            recovery_held.set()
            if not bookkeeping_entered.wait(5):
                return
            # A timeout releases the interlock on the regressed code instead
            # of leaving a permanently hung test. Both locks are real.
            acquired = remote_access._CONNECTOR_LOCK.acquire(timeout=1)
            contender_acquired_connector.append(acquired)
            if acquired:
                remote_access._CONNECTOR_LOCK.release()

    monkeypatch.setattr(remote_access, '_set_recovery_state', announce_bookkeeping)
    monkeypatch.setattr(remote_access, '_start_candidate_connector', synchronized_start)
    monkeypatch.setattr(remote_access, '_wait_candidate_ready', lambda *_args: False)
    monkeypatch.setattr(runtime, 'stop_pid', lambda pid, **_kwargs: alive.remove(pid) is None)
    contender = threading.Thread(target=contend, name='recovery-lock-contender', daemon=True)
    contender.start()
    try:
        previous = {'ha_connections': 0} if trigger == 'availability' else {
            'ha_connections': 4, 'protocol': 'quic', 'request_path': _request_path(550, 900, 1200),
        }
        remote_access._run_route_optimization(config, trigger, previous)
    finally:
        contender.join(6)
    assert spawned.is_set() and recovery_held.is_set() and bookkeeping_entered.is_set()
    assert not contender.is_alive()
    assert contender_acquired_connector == [True], 'post-spawn bookkeeping held connector while waiting for recovery'


@pytest.mark.parametrize('result', ['won', 'lost', 'failed'])
def test_ra_tq_043_stream_arriving_during_speed_trial(monkeypatch, tmp_path, result):
    """RA-TQ-043: unlike the idle promotion tests, a live stream now owns the losing process."""
    import socket

    config, old, new, alive = _setup_recovery(monkeypatch, tmp_path, _quality(180 if result == 'won' else 240))
    loser, winner = (old, new) if result == 'won' else (new, old)
    opened = set()
    stopped = []
    reader, writer = socket.socketpair()
    with reader, writer:
        reader.settimeout(1)

        def ready(*args):
            opened.add(loser)
            writer.sendall(b'a')
            return result != 'failed'

        def stop(pid, **kw):
            stopped.append(pid)
            if pid in opened:
                writer.close()
            alive.discard(pid)
            return True

        def metrics(record, path, **kw):
            assert path == '/metrics'
            return b'cloudflared_tunnel_concurrent_requests_per_tunnel %d\n' % int(record['pid'] in opened)

        monkeypatch.setattr(remote_access.tunnel_renewal, '_metrics', metrics)
        monkeypatch.setattr(remote_access, '_wait_candidate_ready', ready)
        monkeypatch.setattr(runtime, 'stop_pid', stop)
        remote_access._run_route_optimization(config, 'latency')
        remote_access._reconcile_connector_lifecycle()
        assert reader.recv(1) == b'a'
        assert writer.fileno() != -1, 'speed change cut the open stream'
        writer.sendall(b'b')
        assert reader.recv(1) == b'b'
        assert remote_access.status(config)['running'] and remote_access._read_pid() == winner
        assert remote_access._state_connector('draining')['pid'] == loser
        assert not stopped
        opened.clear()
        writer.close()
        remote_access._reconcile_connector_lifecycle()
        assert stopped == [loser] and remote_access._state_connector('draining') is None


@pytest.mark.parametrize('gauge', [b'1', b'NaN', b'-1', b'', None, b'0\ncloudflared_tunnel_concurrent_requests_per_tunnel 0'])
def test_ra_tq_043_only_fresh_zero_admits_automatic_speed(monkeypatch, tmp_path, gauge):
    config, old, _, _ = _setup_recovery(monkeypatch, tmp_path, _quality(180))
    started = []
    def metrics(record, path, **kw):
        assert record['pid'] == old and path == '/metrics'
        if gauge is None:
            raise OSError
        return b'cloudflared_tunnel_concurrent_requests_per_tunnel ' + gauge + b'\n' if gauge else b'other 0\n'

    monkeypatch.setattr(remote_access.tunnel_renewal, '_metrics', metrics)
    monkeypatch.setattr(remote_access.threading.Thread, 'start', lambda thread: started.append(thread))
    monkeypatch.setattr(remote_access, '_fresh_active_comparison_snapshot', lambda *a, **kw: _quality(250))
    for trigger in ('latency', 'tail_latency'):
        assert not remote_access.optimize_route(config, trigger=trigger, automatic_snapshot=_quality(250))['ok']
    assert not started
    assert remote_access.optimize_route(config)['ok'] and len(started) == 1


def test_ra_tq_043_arrival_after_admission_cancels_spawn(monkeypatch, tmp_path):
    config, old, _, _ = _setup_recovery(monkeypatch, tmp_path, _quality(180))
    reads = []
    started = []

    def metrics(record, path, **kw):
        reads.append(record['pid'])
        return b'cloudflared_tunnel_concurrent_requests_per_tunnel %d\n' % (len(reads) > 1)

    monkeypatch.setattr(remote_access.tunnel_renewal, '_metrics', metrics)
    monkeypatch.setattr(remote_access.threading.Thread, 'start', lambda thread: started.append(thread))
    monkeypatch.setattr(remote_access, '_spawn_connector', lambda *a, **kw: pytest.fail('spawned while busy'))
    assert remote_access.optimize_route(config, trigger='latency', automatic_snapshot=_quality(250))['ok']
    started[0].run()
    assert reads == [old, old] and remote_access._read_pid() == old


@pytest.mark.parametrize('result', ['won', 'lost'])
@pytest.mark.parametrize('damage', ['missing', 'torn', 'slot'])
@pytest.mark.parametrize('end', ['off', 'shutdown', 'withdrawn', 'restart', 'renewal', 'unbind', 'reset'])
def test_ra_tq_043_disk_only_drain_survives_damage(monkeypatch, tmp_path, result, damage, end):
    config, old, new, alive = _setup_recovery(monkeypatch, tmp_path, _quality(180 if result == 'won' else 240))
    loser, winner = (old, new) if result == 'won' else (new, old)
    busy = set()
    monkeypatch.setattr(remote_access, '_wait_candidate_ready', lambda *a: busy.add(loser) is None)
    monkeypatch.setattr(remote_access.tunnel_renewal, '_metrics', lambda r, *a, **kw:
                        b'cloudflared_tunnel_concurrent_requests_per_tunnel %d\n' % int(r['pid'] in busy))
    monkeypatch.setattr(runtime, 'stop_pid', lambda pid, **kw: alive.remove(pid) is None)
    remote_access._run_route_optimization(config, 'latency')
    assert remote_access._state_connector('draining')['pid'] == loser and len(alive) == 2
    path = remote_access._state_path()
    if damage == 'torn':
        path.write_bytes(b'{')
    elif damage == 'missing':
        path.unlink()
    else:
        runtime.write_json(path, {**remote_access._read_state(), 'draining': None})
    if end in ('reset', 'unbind'):
        from contextlib import nullcontext
        from vibe import binding_reset as reset, direct_certificates, instance_address
        monkeypatch.setattr(reset, '_verify_stage', lambda *a: None)
        monkeypatch.setattr(reset.local, '_config', lambda: config)
        monkeypatch.setattr(remote_access, '_stop_direct_lifecycle_before_pairing_discard', lambda cfg: None)
        if end == 'unbind':
            monkeypatch.setattr(reset, '_admitted_reset', nullcontext)
            monkeypatch.setattr(reset, '_read', lambda: {'phase': 'cloud'})
            reset.stop_sealed_unbind()
        else:
            from storage import importer
            monkeypatch.setattr(importer, 'ensure_sqlite_state', lambda: None)
            monkeypatch.setattr(instance_address, 'drain_for_reset', lambda: None)
            monkeypatch.setattr(direct_certificates, 'discard_direct_certificates', lambda: None)
            class Stopped(Exception):
                pass
            stop = remote_access.stop
            def cut(cfg):
                assert stop(cfg)['ok']
                raise Stopped
            monkeypatch.setattr(remote_access, 'stop', cut)
            with pytest.raises(Stopped):
                reset._advance({'phase': 'retire'})
        assert not alive
    elif end == 'renewal':
        from contextlib import nullcontext
        renewal = remote_access.tunnel_renewal
        monkeypatch.setattr(renewal, '_admit', lambda *a: nullcontext())
        with renewal._lane(config, {'epoch': 'test'}, None):
            assert alive == {winner}
    elif end == 'restart':
        assert not remote_access._reconcile_orphan_candidate_when_free(before_listen=True)
        assert len(alive) == 2
        assert remote_access._reconcile_orphan_candidate_when_free()
        assert alive == {winner}
    elif end == 'shutdown':
        assert remote_access.stop_connector()['ok'] and not alive
    elif end == 'withdrawn':
        from vibe import binding_health
        monkeypatch.setattr(binding_health, 'credential_scope', lambda c: ('test', None))
        monkeypatch.setattr(binding_health, 'withdrawn_at_epoch', lambda *a: 1)
        remote_access._stop_withdrawn_connector('test')
        assert not alive
    else:
        assert remote_access.stop(config)['ok']
        assert not alive
    assert not remote_access._state_connector('draining')


def _holding_speed_drain(monkeypatch, tmp_path):
    config, active, loser, alive = _setup_recovery(monkeypatch, tmp_path, _quality(240))
    monkeypatch.setattr(remote_access.tunnel_renewal, '_metrics', lambda r, *a, **kw:
                        b'cloudflared_tunnel_concurrent_requests_per_tunnel %d\n' % int(r['pid'] == loser))
    stopped = []

    def stop(pid, **kw):
        stopped.append(pid)
        alive.discard(pid)
        return True

    monkeypatch.setattr(runtime, 'stop_pid', stop)
    remote_access._run_route_optimization(config, 'latency')
    assert not stopped and remote_access._state_connector('draining')['pid'] == loser
    return config, active, loser, alive, stopped


@pytest.mark.parametrize('active_alive', [True, False])
@pytest.mark.parametrize('road', ['explicit', 'repaired'])
def test_ra_tq_043_start_and_repairing_retire_the_previous_binding(monkeypatch, tmp_path, active_alive, road):
    config, active, loser, alive, stopped = _holding_speed_drain(monkeypatch, tmp_path)
    if not active_alive:
        alive.remove(active)
    config.remote_access.vibe_cloud.tunnel_token = 'different-test-binding'
    config.save()
    remote_access._connector_requested_path().touch()
    monkeypatch.setattr(remote_access, '_ensure_cloudflared_pin', lambda *a: None)
    monkeypatch.setattr(remote_access, '_running_signature', lambda pid: {})
    monkeypatch.setattr(remote_access, '_retire_legacy_cloudflared', lambda *a: None)
    monkeypatch.setattr(remote_access, '_running_connector_has_metrics', lambda pid: False)

    def spawn(*a, **kw):
        assert not alive
        alive.add(333)
        remote_access._pid_path().write_text('333')
        return 333

    monkeypatch.setattr(remote_access, '_spawn_connector', spawn)
    result = remote_access.start(config) if road == 'explicit' else remote_access._continue_requested_after_pairing(config)
    assert result['ok'] and alive == {333} and stopped == ([loser, active] if active_alive else [loser])


@pytest.mark.parametrize('case', ['unknown', 'refused'])
def test_ra_tq_043_no_age_out_or_third_process_on_uncertain_exit(monkeypatch, tmp_path, case):
    config, active, loser, alive, stopped = _holding_speed_drain(monkeypatch, tmp_path)
    if case == 'unknown':
        monkeypatch.setattr(runtime, 'get_process_command', lambda pid: None if pid == loser else 'cloudflared tunnel run')
    else:
        monkeypatch.setattr(remote_access.tunnel_renewal, '_metrics', lambda *a, **kw:
                            b'cloudflared_tunnel_concurrent_requests_per_tunnel 0\n')
        monkeypatch.setattr(runtime, 'stop_pid', lambda pid, **kw: False)
    monkeypatch.setattr(remote_access, '_unknown_connector_timed_out', lambda *a: pytest.fail('aged out'))
    for _ in range(3):
        remote_access._reconcile_connector_lifecycle()
        remote_access._preempt_speed()
        assert remote_access._state_connector('draining')['pid'] == loser
    assert not remote_access.stop(config)['ok'] and alive == {active, loser} and not stopped


@pytest.mark.parametrize('road', ['latency', 'tail_latency', 'worker', 'rollback'])
def test_ra_tq_043_damaged_owner_blocks_another_speed_leg(monkeypatch, tmp_path, road):
    """An idle winner does not prove the untracked losing replica has exited."""
    config, active, loser, alive, stopped = _holding_speed_drain(monkeypatch, tmp_path)
    state = remote_access._read_state()
    state['draining'] = None
    pending = dict(speed_trial=True, active_pid=active, previous_protocol='http2')
    if road == 'rollback':
        state['pending_tail_rollback'] = pending
    runtime.write_json(remote_access._state_path(), state)
    marker = remote_access._speed_owner_path()
    marker.write_bytes(b'{')
    monkeypatch.setattr(remote_access, '_spawn_connector', lambda *a, **kw: pytest.fail('third connector'))
    monkeypatch.setattr(remote_access.threading.Thread, 'start', lambda thread: pytest.fail('reserved speed trial'))
    if road == 'worker':
        remote_access._run_route_optimization(config, 'latency', _quality(250))
    elif road == 'rollback':
        assert not remote_access._start_rollback_replacement(pending)
    else:
        assert not remote_access.optimize_route(config, trigger=road, automatic_snapshot=_quality(250))['ok']
    assert marker.read_bytes() == b'{' and alive == {active, loser} and not stopped


def test_ra_tq_043_cleanup_busy_retries_rejected_candidate(monkeypatch, tmp_path):
    _, _, pid, alive = _setup_recovery(monkeypatch, tmp_path, _quality(240))
    candidate = {'pid': pid, 'metrics_url': 'http://127.0.0.1:29002', 'started_at': time.time()}
    remote_access._replace_state_connector('candidate', candidate)
    remote_access._candidate_pid_path().write_text(str(pid))
    with monkeypatch.context() as m:
        def busy(*a, **kw):
            raise remote_access._ConnectorLifecycleBusy
        m.setattr(remote_access, '_connector_lifecycle', busy)
        remote_access._retire_speed_candidate(pid, candidate['metrics_url'])
    assert remote_access._state_connector('candidate') == candidate
    monkeypatch.setattr(remote_access.tunnel_renewal, '_metrics', lambda *a, **kw: b'')
    remote_access._reconcile_connector_lifecycle()
    assert not remote_access._state_connector('candidate') and remote_access._state_connector('draining')['pid'] == pid
    assert pid in alive


def test_ra_tq_043_monitor_releases_drain_after_winner_exit(monkeypatch, tmp_path):
    _, active, loser, alive, stopped = _holding_speed_drain(monkeypatch, tmp_path)
    alive.remove(active)
    monkeypatch.setattr(remote_access, '_public_health_url', lambda *a: None)
    monkeypatch.setattr(remote_access, '_restart_exited_connector', lambda *a: True)
    def stop_tick(seconds):
        raise _StopMonitor
    monkeypatch.setattr(remote_access.time, 'sleep', stop_tick)
    with pytest.raises(_StopMonitor):
        remote_access._quality_monitor_loop(15, remote_access._quality_state_path())
    assert stopped == [loser] and not alive


def test_ra_tq_043_renewal_commit_preempts_before_config_write(monkeypatch, tmp_path):
    from contextlib import nullcontext
    from dataclasses import make_dataclass
    config, active, loser, alive, stopped = _holding_speed_drain(monkeypatch, tmp_path)
    renewal = remote_access.tunnel_renewal
    monkeypatch.setattr(renewal, '_admit', lambda *a, **kw: nullcontext())
    value = make_dataclass('Prepared', ['masked'])(None)
    monkeypatch.setattr(renewal.system.SystemSecretStore, 'prepare', lambda *a: {renewal._TOKEN: value})
    class BeforeWrite(Exception):
        pass
    def check():
        assert stopped == [loser] and alive == {active} and not remote_access._state_connector('draining')
        raise BeforeWrite
    monkeypatch.setattr(renewal, 'try_config_file_lock', check)
    with pytest.raises(BeforeWrite):
        renewal._commit(config, {'epoch': 'test'}, None, 'unused')


@pytest.mark.parametrize('road', ['settings', 'switch', 'pin-rescue', 'repair'])
def test_ra_tq_043_explicit_settings_and_dead_pin_preempt(monkeypatch, tmp_path, road):
    from types import SimpleNamespace
    from vibe import connection_runtime as cr, connection_settings as cs
    config, active, loser, alive, stopped = _holding_speed_drain(monkeypatch, tmp_path)
    remote_access._connector_requested_path().touch()
    config.remote_access.vibe_cloud.direct = True
    config.remote_access.vibe_cloud.transport_protocol = 'quic'
    config.save()
    monkeypatch.setattr(cr, 'tunnel_healthy', lambda cfg: True)
    monkeypatch.setattr(cr, '_waiting_for_connector_sample', lambda cfg: False)
    monkeypatch.setattr(cr.direct_lifecycle, 'notify_config_changed', lambda cfg: None)
    monkeypatch.setattr(cr, 'time', SimpleNamespace(sleep=lambda s: None))
    if road == 'switch':
        actor = cs.Actor(cs.binding(config))
        op = cr.prepare(actor, 'direct', False)
        assert not stopped
        cr.apply(actor, op)
        assert not V2Config.load().remote_access.vibe_cloud.direct
    elif road == 'repair':
        monkeypatch.setattr(remote_access, '_running_signature', lambda pid: {'v': 1})
        monkeypatch.setattr(remote_access, '_runtime_signature', lambda *a: {'v': 1})
        monkeypatch.setattr(cr, '_registered', lambda url: 4)
        assert cr._repair_runtime(config, {}, False)
    else:
        reached = []
        def spawn(*a, **kw):
            assert alive == {active} and stopped == [loser]
            reached.append(True)
            raise RuntimeError('test spawn')
        monkeypatch.setattr(remote_access, '_start_candidate_connector', spawn)
        if road == 'settings':
            remote_access.apply_settings({'transport_protocol': 'http2'})
        else:
            window = SimpleNamespace(observe=lambda identity, **kw: bool(identity and kw['disconnected']))
            cr.observe_pins(window, config, active=remote_access._state_connector('active'), pid_state='cloudflared',
                            sample=SimpleNamespace(registered_connections=0), interval_seconds=10)
            attempt = cs.journal.load(config)['pinAttempt']
            with pytest.raises(RuntimeError, match='test spawn'):
                cr._pin_leg(attempt, [], 'quic')
        assert reached
    assert alive == {active} and stopped == [loser]


@pytest.mark.parametrize('road', ['reconcile', 'latency', 'availability'])
def test_ra_tq_043_lock_free_gauge_and_preemption(monkeypatch, tmp_path, road):
    from contextlib import contextmanager
    config, active, loser, alive, stopped = _holding_speed_drain(monkeypatch, tmp_path)
    lifecycle = remote_access._connector_lifecycle
    locks = []
    checked = []
    @contextmanager
    def traced(*a, **kw):
        with lifecycle(*a, **kw) as held:
            locks.append(held)
            try:
                yield held
            finally:
                locks.pop()
    def outside(stage):
        checked.append((stage, bool(locks), remote_access._RECOVERY_LOCK.locked(), remote_access._CONNECTOR_LOCK._is_owned()))
    def stop(pid, **kw):
        outside('stop')
        alive.remove(pid)
        return True
    monkeypatch.setattr(remote_access, '_connector_lifecycle', traced)
    monkeypatch.setattr(remote_access.tunnel_renewal, '_metrics', lambda *a, **kw: outside('read') or b'')
    monkeypatch.setattr(runtime, 'stop_pid', stop)
    assert not remote_access._reconcile_orphan_candidate_when_free(before_listen=True)
    assert not checked
    if road == 'reconcile':
        remote_access._reconcile_draining_connector()
        assert remote_access._reconcile_orphan_candidate_when_free()
        expected = ['read', 'stop']
    else:
        if road == 'latency':
            alive.remove(loser)
            remote_access._replace_state_connector('draining', None)
        monkeypatch.setattr(remote_access, '_reconcile_connector_lifecycle', lambda: None)
        monkeypatch.setattr(remote_access, '_automatic_recovery_enabled', lambda *a: True)
        monkeypatch.setattr(remote_access, '_public_health_url', lambda *a: None)
        monkeypatch.setattr(remote_access.tunnel_quality, 'fast_origin', lambda *a: True)
        monkeypatch.setattr(remote_access._QUALITY_EVALUATOR, 'automatic_decision', lambda *a: (road, _quality(250)))
        monkeypatch.setattr(remote_access, '_reserve_recovery', lambda *a, **kw: 'remote_access_busy')
        def stop_tick(seconds):
            raise _StopMonitor
        monkeypatch.setattr(remote_access.time, 'sleep', stop_tick)
        with pytest.raises(_StopMonitor):
            remote_access._quality_monitor_loop(15, remote_access._quality_state_path())
        expected = ['read'] if road == 'latency' else ['stop']
    assert checked == [(stage, False, False, False) for stage in expected] and alive == {active}


@pytest.mark.parametrize('end', ['off', 'shutdown', 'reset', 'withdrawn', 'renewal'])
@pytest.mark.parametrize('case', ['our', 'foreign', 'unstamped', 'different', 'denied', 'no-list', 'empty'])
def test_ra_tq_043_damaged_drain_needs_program_and_home(monkeypatch, tmp_path, end, case):
    """A torn independent owner cannot turn a program match alone into stop authority."""
    from contextlib import nullcontext
    from core.process_isolation import PROCESS_HOME_ENV
    from vibe import binding_admission, binding_health
    config, active, loser, alive = _setup_recovery(monkeypatch, tmp_path, _quality(240))
    remote_access._state_path().write_bytes(b'{')
    path = remote_access._speed_owner_path()
    path.write_bytes(b'{')
    foreign = tmp_path / 'foreign'
    foreign.mkdir()
    if case == 'empty':
        alive.clear()

    class Process:
        def __init__(self, pid):
            self.pid = pid

        def exe(self):
            return str(remote_access.paths.get_runtime_dir() / ('elsewhere' if case == 'different' else 'cloudflared') / 'cloudflared')

        def cmdline(self):
            return [self.exe(), 'tunnel', 'run']

        def environ(self):
            if self.pid == 999:
                return {PROCESS_HOME_ENV: str(foreign / 'deleted')}
            assert self.pid == loser
            if case == 'denied':
                raise psutil.AccessDenied(self.pid)
            return {} if case == 'unstamped' else {PROCESS_HOME_ENV: str(foreign if case == 'foreign' else tmp_path)}

        def is_running(self):
            return self.pid in alive

    def listed():
        if case == 'no-list':
            raise PermissionError
        # A vanished foreign home must not hide the live replica after it.
        return [999, *alive] if case == 'our' else list(alive)

    def stop(pid, **kw):
        if pid == loser:
            assert case == 'our' and kw['process'].pid == pid
        alive.remove(pid)
        return True

    monkeypatch.setattr(remote_access.psutil, 'pids', listed)
    monkeypatch.setattr(remote_access.psutil, 'Process', Process)
    monkeypatch.setattr(runtime, 'stop_pid', stop)
    monkeypatch.setattr(binding_admission, 'owns_reset_admission', lambda: end == 'reset')
    blocked = case in ('denied', 'no-list')
    if end == 'renewal':
        renewal = remote_access.tunnel_renewal
        monkeypatch.setattr(renewal, '_admit', lambda *a: nullcontext())
        with pytest.raises(renewal._Retry) if blocked else nullcontext():
            with renewal._lane(config, {'epoch': 'test'}, None):
                assert not blocked
    elif end == 'withdrawn':
        monkeypatch.setattr(binding_health, 'credential_scope', lambda c: ('test', None))
        monkeypatch.setattr(binding_health, 'withdrawn_at_epoch', lambda *a: 1)
        remote_access._stop_withdrawn_connector('test')
    else:
        result = remote_access.stop_connector() if end == 'shutdown' else remote_access.stop(config)
        assert result['ok'] is not (blocked and end == 'reset')
    assert (loser in alive) == (case not in ('our', 'empty'))
    assert path.exists() is blocked
    if end == 'renewal' and case != 'empty':
        assert active in alive


@pytest.mark.parametrize('source', ['active', 'candidate', 'marker', 'draining', 'only-stale'])
def test_ra_tq_043_stop_checks_every_owner_of_reused_pid(monkeypatch, tmp_path, source):
    """A prior lifetime in the sidecar must not hide the winner or a new comparison."""
    config, active, candidate, alive = _setup_recovery(monkeypatch, tmp_path, _quality(240))
    pid = active if source == 'active' else candidate
    now = time.time()
    previous = dict(pid=pid, started_at=now - 60, speed_drain=True)
    if source == 'active':
        alive.remove(candidate)
    elif source == 'marker':
        remote_access._candidate_pid_path().write_text(str(pid))
    elif source == 'only-stale':
        remote_access._replace_state_connector('draining', previous)
    else:
        remote_access._replace_state_connector(source, {**previous, 'started_at': now, 'speed_drain': source == 'draining'})
    runtime.write_json(remote_access._speed_owner_path(), previous)
    monkeypatch.setattr(runtime, 'process_create_time', lambda p: now)
    stopped = []

    def stop(pid, **kwargs):
        stopped.append(pid)
        alive.remove(pid)
        return True

    monkeypatch.setattr(runtime, 'stop_pid', stop)
    result = remote_access.stop(config)
    assert result['ok'] and result['stopped']
    assert stopped == ([active] if source in ('active', 'only-stale') else [candidate, active])
    assert alive == ({candidate} if source == 'only-stale' else set())


def test_ra_tq_043_promotion_publishes_complete_pid(monkeypatch, tmp_path):
    """A reader at the handoff must see the old PID until the new file is complete."""
    from config import atomic_io
    _, first, second, _ = _setup_recovery(monkeypatch, tmp_path, _quality(240))
    remote_access._replace_state_connector('candidate', dict(pid=second, metrics_url='http://127.0.0.1:29002'))
    monkeypatch.setattr(remote_access, '_connector_ready_now', lambda *args: True)
    replace = atomic_io.replace_snapshot
    seen = []

    def observe(source, target):
        if target == remote_access._pid_path():
            seen.append((remote_access._read_pid(), Path(source).read_bytes()))
        replace(source, target)

    monkeypatch.setattr(atomic_io, 'replace_snapshot', observe)
    remote_access._promote_candidate_connector(second)
    assert seen == [(first, str(second).encode())] and remote_access._read_pid() == second


def test_ra_tq_043_stale_zero_is_not_idle(monkeypatch):
    from types import SimpleNamespace
    renewal = remote_access.tunnel_renewal
    ticks = iter([1, 2])
    monkeypatch.setattr(renewal, 'time', SimpleNamespace(monotonic=lambda: next(ticks)))
    monkeypatch.setattr(renewal, '_metrics', lambda *a, **kw: b'cloudflared_tunnel_concurrent_requests_per_tunnel 0\n')
    assert not renewal.idle_connector({}, object())


def test_ra_tq_043_one_signal_then_observe_until_exit(monkeypatch, tmp_path):
    config, old, _, alive = _setup_recovery(monkeypatch, tmp_path, _quality(180))
    signals = []
    monkeypatch.setattr(remote_access.psutil.Process, 'terminate', lambda child: signals.append(child.pid))
    remote_access._run_route_optimization(config, 'latency')
    for _ in range(3):
        remote_access._reconcile_connector_lifecycle()
        assert remote_access._state_connector('draining')['signalled']
    assert signals == [old]
    alive.remove(old)
    remote_access._reconcile_connector_lifecycle()
    assert not remote_access._state_connector('draining')


def test_ra_tq_043_tail_does_not_measure_shared_traffic_or_spawn_a_third(monkeypatch, tmp_path):
    config, old, new, alive = _setup_recovery(monkeypatch, tmp_path, _quality(180))
    busy = set()
    monkeypatch.setattr(remote_access.tunnel_renewal, '_metrics', lambda r, *a, **kw:
                        b'cloudflared_tunnel_concurrent_requests_per_tunnel %d\n' % int(r['pid'] in busy))
    monkeypatch.setattr(remote_access, '_wait_candidate_ready', lambda *a: busy.update([old, new]) is None)
    monkeypatch.setattr(remote_access, '_measure_promoted_route', lambda *a, **kw: pytest.fail('shared sample'))
    monkeypatch.setattr(runtime, 'stop_pid', lambda pid, **kw: alive.remove(pid) is None)
    remote_access._run_route_optimization(config, 'tail_latency', {
        'protocol': 'quic', 'request_path': _request_path(550, 900, 1200),
    })
    assert remote_access._state_connector('draining')['pid'] == old
    monkeypatch.setattr(remote_access, '_spawn_connector', lambda *a, **kw: pytest.fail('spawned while busy'))
    remote_access._reconcile_connector_lifecycle()
    assert alive == {old, new}
    busy.remove(old)
    remote_access._reconcile_connector_lifecycle()
    remote_access._reconcile_connector_lifecycle()
    assert alive == {new} and remote_access._pending_tail_rollback()['speed_trial']
    assert remote_access._observe_quality_context('http2')


@pytest.mark.parametrize('action', ['manual', 'availability', 'errors', 'off', 'restart', 'renewal'])
def test_ra_tq_043_urgent_preempts_busy_speed_drain(monkeypatch, tmp_path, action):
    config, active, loser, alive = _setup_recovery(monkeypatch, tmp_path, _quality(240))
    monkeypatch.setattr(remote_access.tunnel_renewal, '_metrics', lambda r, *a, **kw:
                        b'cloudflared_tunnel_concurrent_requests_per_tunnel %d\n' % int(r['pid'] == loser))
    stopped = []
    def stop(pid, **kw):
        stopped.append(pid)
        alive.discard(pid)
        return True
    monkeypatch.setattr(runtime, 'stop_pid', stop)
    remote_access._run_route_optimization(config, 'latency')
    assert not stopped and remote_access._state_connector('draining')['pid'] == loser
    assert not remote_access.optimize_route(config, trigger='latency', automatic_snapshot=_quality(250))['ok']
    assert not stopped
    if action == 'off':
        assert remote_access.stop(config)['ok']
    elif action == 'restart':
        assert not remote_access._reconcile_orphan_candidate_when_free(before_listen=True)
        assert len(alive) == 2
        assert remote_access._reconcile_orphan_candidate_when_free()
    elif action == 'renewal':
        from contextlib import nullcontext
        renewal = remote_access.tunnel_renewal
        monkeypatch.setattr(renewal, '_admit', lambda *a: nullcontext())
        with renewal._lane(config, {'epoch': 'test'}, None):
            assert not remote_access._state_connector('draining')
    else:
        monkeypatch.setattr(remote_access.threading.Thread, 'start', lambda thread: None)
        monkeypatch.setattr(remote_access, '_fresh_active_comparison_snapshot', lambda *a, **kw: _quality(250))
        assert remote_access.optimize_route(config, trigger=action, automatic_snapshot=_quality(250))['ok']
    assert stopped == ([loser, active] if action == 'off' else [loser])
    assert not remote_access._state_connector('draining')


def test_ra_tq_004_candidate_promotes_before_active_drains(monkeypatch, tmp_path) -> None:
    """RA-TQ-004: Better candidate is promoted before the active Connector drains."""

    config, active_pid, candidate_pid, alive = _setup_recovery(monkeypatch, tmp_path, _quality(180))
    drained = []
    results = []

    def stop_pid(pid, timeout=8):
        drained.append((pid, timeout, remote_access._read_pid()))
        alive.discard(pid)
        return True

    monkeypatch.setattr(runtime, "stop_pid", stop_pid)
    monkeypatch.setattr(remote_access, "_finish_recovery", lambda **result: results.append(result))

    remote_access._run_route_optimization(config, "latency")

    state = json.loads(remote_access._state_path().read_text(encoding="utf-8"))
    assert remote_access._read_pid() == candidate_pid
    assert state["active"]["pid"] == candidate_pid
    assert state["candidate"] is None
    assert state["draining"] is None
    assert drained == [(active_pid, None, candidate_pid)]
    assert results[0]["result"] == "improved"


def test_ra_tq_005_non_improving_candidate_keeps_active(monkeypatch, tmp_path) -> None:
    """RA-TQ-005: Non-improving candidate is removed without changing the active Connector."""

    config, active_pid, candidate_pid, alive = _setup_recovery(monkeypatch, tmp_path, _quality(220))
    stopped = []
    results = []

    def stop_pid(pid, timeout=8):
        stopped.append(pid)
        alive.discard(pid)
        return True

    monkeypatch.setattr(runtime, "stop_pid", stop_pid)
    monkeypatch.setattr(remote_access, "_finish_recovery", lambda **result: results.append(result))

    remote_access._run_route_optimization(config, "latency")

    state = json.loads(remote_access._state_path().read_text(encoding="utf-8"))
    assert remote_access._read_pid() == active_pid
    assert state["active"]["pid"] == active_pid
    assert state["candidate"] is None
    assert stopped == [candidate_pid]
    assert results[0]["result"] == "no_improvement"


def test_ra_tq_028_settings_candidate_failure_keeps_active_config(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    config = _config()
    config.remote_access.vibe_cloud.tunnel_token = "tunnel-token"
    config.save()
    events = []
    monkeypatch.setattr(remote_access, "status", lambda loaded=None: {"running": True})
    monkeypatch.setattr(remote_access, "_resolve_binary", lambda loaded: "/usr/bin/cloudflared")
    monkeypatch.setattr(
        remote_access,
        "_start_candidate_connector",
        lambda loaded, binary, protocol: events.append(("start", protocol)) or (222, "http://metrics"),
    )
    monkeypatch.setattr(
        remote_access,
        "_wait_candidate_ready",
        lambda pid, metrics: events.append(("ready", pid)) or False,
    )
    monkeypatch.setattr(
        remote_access,
        "_discard_candidate_connector",
        lambda pid: events.append(("discard", pid)),
    )
    with remote_access._RECOVERY_LOCK:
        remote_access._RECOVERY_THREAD = None

    result = remote_access.apply_settings({"transport_protocol": "http2"})

    assert result["ok"] is False
    assert result["error"] == "remote_access_settings_apply_failed"
    assert V2Config.load().remote_access.vibe_cloud.transport_protocol == "auto"
    assert events == [("start", "http2"), ("ready", 222), ("discard", 222)]


def test_ra_tq_028_settings_promote_before_draining_previous_connector(monkeypatch, tmp_path) -> None:
    """RA-TQ-028: Live Tunnel setting changes promote a ready replacement before draining the previous Connector."""

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    config = _config()
    config.remote_access.vibe_cloud.tunnel_token = "tunnel-token"
    config.save()
    events = []
    monkeypatch.setattr(remote_access, "status", lambda loaded=None: {"running": True})
    monkeypatch.setattr(remote_access, "_resolve_binary", lambda loaded: "/usr/bin/cloudflared")
    monkeypatch.setattr(
        remote_access,
        "_start_candidate_connector",
        lambda loaded, binary, protocol: events.append(("start", protocol)) or (222, "http://metrics"),
    )
    monkeypatch.setattr(remote_access, "_wait_candidate_ready", lambda pid, metrics: True)

    def promote(pid, **kwargs):
        assert not remote_access.CONFIG_LOCK._is_owned()
        events.append(("promote", kwargs["runtime_signature"]["transport_protocol"]))
        return {"pid": 111}

    monkeypatch.setattr(remote_access, "_promote_candidate_connector", promote)
    monkeypatch.setattr(
        remote_access,
        "_drain_tracked_connector",
        lambda connector: events.append(("drain", connector["pid"])) or True,
    )
    with remote_access._RECOVERY_LOCK:
        remote_access._RECOVERY_THREAD = None

    result = remote_access.apply_settings({"transport_protocol": "http2"})

    assert result["ok"] is True
    assert result["connector_replaced"] is True
    assert V2Config.load().remote_access.vibe_cloud.transport_protocol == "http2"
    assert events == [("start", "http2"), ("promote", "http2"), ("drain", 111)]


@pytest.mark.parametrize(
    "lane_owner",
    ["reserved_recovery", "pending_tail_rollback", "candidate_pid"],
)
def test_ra_tq_028_settings_wait_for_every_candidate_lane_owner(
    monkeypatch,
    tmp_path,
    lane_owner,
) -> None:
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    config = _config()
    config.remote_access.vibe_cloud.tunnel_token = "tunnel-token"
    config.save()
    monkeypatch.setattr(remote_access, "status", lambda loaded=None: {"running": True})
    monkeypatch.setattr(remote_access, "_resolve_binary", lambda loaded: "/usr/bin/cloudflared")
    monkeypatch.setattr(
        remote_access,
        "_start_candidate_connector",
        lambda *args, **kwargs: pytest.fail("candidate lane must remain reserved"),
    )

    with remote_access._RECOVERY_LOCK:
        remote_access._RECOVERY_THREAD = (
            threading.Thread() if lane_owner == "reserved_recovery" else None
        )
    if lane_owner == "pending_tail_rollback":
        runtime.write_json(
            remote_access._state_path(),
            {
                "pending_tail_rollback": {
                    "active_pid": 111,
                    "previous_protocol": "quic",
                }
            },
        )
    elif lane_owner == "candidate_pid":
        remote_access._candidate_pid_path().write_text("222", encoding="utf-8")

    try:
        result = remote_access.apply_settings({"edge_ip_version": "6"})
    finally:
        with remote_access._RECOVERY_LOCK:
            remote_access._RECOVERY_THREAD = None

    assert result["ok"] is False
    assert result["error"] == "remote_access_settings_unavailable"
    assert V2Config.load().remote_access.vibe_cloud.edge_ip_version == "4"


def test_ra_tq_028_settings_do_not_persist_for_unknown_connector_pid(
    monkeypatch,
    tmp_path,
) -> None:
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    config = _config()
    config.remote_access.vibe_cloud.tunnel_token = "tunnel-token"
    config.save()
    monkeypatch.setattr(
        remote_access,
        "status",
        lambda loaded=None: {"running": False, "pid": 111, "pid_state": "unknown"},
    )
    monkeypatch.setattr(
        remote_access.api,
        "save_config",
        lambda *args, **kwargs: pytest.fail("unknown connector must keep persisted settings"),
    )

    result = remote_access.apply_settings({"transport_protocol": "http2"})

    assert result["ok"] is False
    assert result["error"] == "remote_access_settings_unavailable"
    assert V2Config.load().remote_access.vibe_cloud.transport_protocol == "auto"


@pytest.mark.parametrize(
    "lane_owner",
    ["reserved_recovery", "pending_tail_rollback", "candidate_pid"],
)
def test_ra_tq_028_settings_do_not_persist_when_connector_lane_is_owned_and_down(
    monkeypatch,
    tmp_path,
    lane_owner,
) -> None:
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    config = _config()
    config.remote_access.vibe_cloud.tunnel_token = "tunnel-token"
    config.save()
    monkeypatch.setattr(remote_access, "status", lambda loaded=None: {"running": False})
    monkeypatch.setattr(
        remote_access.api,
        "save_config",
        lambda *args, **kwargs: pytest.fail("owned connector lane must not persist settings"),
    )

    with remote_access._RECOVERY_LOCK:
        remote_access._RECOVERY_THREAD = (
            threading.Thread() if lane_owner == "reserved_recovery" else None
        )
    if lane_owner == "pending_tail_rollback":
        runtime.write_json(
            remote_access._state_path(),
            {
                "pending_tail_rollback": {
                    "active_pid": 111,
                    "previous_protocol": "quic",
                }
            },
        )
    elif lane_owner == "candidate_pid":
        remote_access._candidate_pid_path().write_text("222", encoding="utf-8")

    try:
        result = remote_access.apply_settings({"edge_ip_version": "6"})
    finally:
        with remote_access._RECOVERY_LOCK:
            remote_access._RECOVERY_THREAD = None

    assert result["ok"] is False
    assert result["error"] == "remote_access_settings_unavailable"
    assert V2Config.load().remote_access.vibe_cloud.edge_ip_version == "4"


def test_ra_tq_028_settings_recheck_stopped_connector_before_persisting(
    monkeypatch,
    tmp_path,
) -> None:
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    config = _config()
    config.remote_access.vibe_cloud.tunnel_token = "tunnel-token"
    config.save()
    status_calls = 0
    started = []

    def connector_status(loaded=None):
        nonlocal status_calls
        status_calls += 1
        return {"running": status_calls >= 2, "pid_state": "cloudflared"}

    monkeypatch.setattr(remote_access, "status", connector_status)
    monkeypatch.setattr(remote_access, "_resolve_binary", lambda loaded: "/usr/bin/cloudflared")
    monkeypatch.setattr(
        remote_access,
        "_start_candidate_connector",
        lambda loaded, binary, protocol: started.append(protocol) or (222, "http://metrics"),
    )
    monkeypatch.setattr(remote_access, "_wait_candidate_ready", lambda pid, metrics: False)
    monkeypatch.setattr(remote_access, "_discard_candidate_connector", lambda pid: None)
    with remote_access._RECOVERY_LOCK:
        remote_access._RECOVERY_THREAD = None

    result = remote_access.apply_settings({"transport_protocol": "http2"})

    assert result["ok"] is False
    assert started == ["http2"]
    assert V2Config.load().remote_access.vibe_cloud.transport_protocol == "auto"


def test_ra_tq_028_settings_auto_protocol_falls_back_after_preference_fails(
    monkeypatch,
    tmp_path,
) -> None:
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    config = _config()
    config.remote_access.vibe_cloud.tunnel_token = "tunnel-token"
    config.save()
    protocols = []
    discarded = []
    candidate_pids = iter([222, 333])
    monkeypatch.setattr(remote_access, "status", lambda loaded=None: {"running": True})
    monkeypatch.setattr(remote_access, "_resolve_binary", lambda loaded: "/usr/bin/cloudflared")
    monkeypatch.setattr(
        remote_access,
        "_start_candidate_connector",
        lambda loaded, binary, protocol: (
            protocols.append(protocol) or next(candidate_pids),
            f"http://metrics/{protocol}",
        ),
    )
    monkeypatch.setattr(
        remote_access,
        "_wait_candidate_ready",
        lambda pid, metrics: pid == 333,
    )
    monkeypatch.setattr(
        remote_access,
        "_discard_candidate_connector",
        lambda pid: discarded.append(pid),
    )
    monkeypatch.setattr(
        remote_access,
        "_promote_candidate_connector",
        lambda pid, **kwargs: {"pid": 111},
    )
    monkeypatch.setattr(remote_access, "_drain_tracked_connector", lambda connector: True)
    with remote_access._RECOVERY_LOCK:
        remote_access._RECOVERY_THREAD = None
    previous_preference = remote_access._PREFERRED_PROTOCOL
    remote_access._PREFERRED_PROTOCOL = "quic"

    try:
        result = remote_access.apply_settings({"edge_ip_version": "6"})
    finally:
        remote_access._PREFERRED_PROTOCOL = previous_preference

    assert result["ok"] is True
    assert protocols == ["quic", "auto"]
    assert discarded == [222]
    assert V2Config.load().remote_access.vibe_cloud.edge_ip_version == "6"


def test_ra_tq_012_tail_recovery_keeps_better_alternate_protocol(monkeypatch, tmp_path) -> None:
    """RA-TQ-012: Auto mode keeps a materially better alternate protocol."""

    config, active_pid, candidate_pid, alive = _setup_recovery(monkeypatch, tmp_path, _quality(180))
    alternate_pid = 333
    alive.add(alternate_pid)
    previous = {
        **_quality(80),
        "protocol": "quic",
        "request_path": _request_path(202, 900, 1840, slow_rate=0.08),
    }
    candidate_path = _request_path(170, 386, 621)
    spawned_protocols = []
    spawned_pids = iter([alternate_pid])
    results = []

    def spawn_background(args, pid_path, stdout_name, stderr_name, env=None, *, bind_process_home):
        spawned_protocols.append(env["TUNNEL_TRANSPORT_PROTOCOL"])
        pid = next(spawned_pids)
        pid_path.write_text(str(pid), encoding="utf-8")
        return pid

    def stop_pid(pid, timeout=8):
        alive.discard(pid)
        return True

    monkeypatch.setattr(runtime, "spawn_background", spawn_background)
    monkeypatch.setattr(runtime, "stop_pid", stop_pid)
    monkeypatch.setattr(
        remote_access,
        "_measure_promoted_route",
        lambda cfg, protocol, metrics_url: (
            candidate_path if protocol == "http2" else _request_path(250, 950, 1900, slow_rate=0.08),
            _quality(80),
        ),
    )
    monkeypatch.setattr(remote_access, "_finish_recovery", lambda **result: results.append(result))
    monkeypatch.setattr(remote_access, "_set_preferred_protocol", lambda protocol: None)

    remote_access._run_route_optimization(config, "tail_latency", previous)

    state = json.loads(remote_access._state_path().read_text(encoding="utf-8"))
    assert remote_access._read_pid() == alternate_pid
    assert state["active"]["requested_protocol"] == "http2"
    assert state["draining"] is None
    assert active_pid not in alive
    assert spawned_protocols == ["http2"]
    assert results[0]["result"] == "improved"
    assert results[0]["previous_protocol"] == "quic"
    assert results[0]["result_protocol"] == "http2"
    assert results[0]["result_p99"] == 621


def test_ra_tq_013_tail_recovery_rolls_back_protocol(monkeypatch, tmp_path) -> None:
    """RA-TQ-013: Non-improving protocol switch rolls back make-before-break."""

    config, active_pid, first_candidate_pid, alive = _setup_recovery(monkeypatch, tmp_path, _quality(180))
    alternate_pid = 333
    rollback_pid = 444
    alive.add(alternate_pid)
    alive.add(rollback_pid)
    previous_path = _request_path(202, 900, 1840, slow_rate=0.08)
    previous = {**_quality(80), "protocol": "quic", "request_path": previous_path}
    worse_path = _request_path(300, 1200, 2400, slow_rate=0.12)
    spawned_pids = iter([alternate_pid, rollback_pid])
    spawned_protocols = []
    drained = []
    results = []

    def spawn_background(args, pid_path, stdout_name, stderr_name, env=None, *, bind_process_home):
        pid = next(spawned_pids)
        spawned_protocols.append(env["TUNNEL_TRANSPORT_PROTOCOL"])
        pid_path.write_text(str(pid), encoding="utf-8")
        return pid

    def stop_pid(pid, timeout=8):
        drained.append(pid)
        alive.discard(pid)
        return True

    monkeypatch.setattr(runtime, "spawn_background", spawn_background)
    monkeypatch.setattr(runtime, "stop_pid", stop_pid)
    monkeypatch.setattr(
        remote_access,
        "_measure_promoted_route",
        lambda cfg, protocol, metrics_url: (worse_path, _quality(80)),
    )
    monkeypatch.setattr(remote_access, "_finish_recovery", lambda **result: results.append(result))
    monkeypatch.setattr(remote_access, "_set_preferred_protocol", lambda protocol: None)

    remote_access._run_route_optimization(config, "tail_latency", previous)

    state = json.loads(remote_access._state_path().read_text(encoding="utf-8"))
    assert remote_access._read_pid() == rollback_pid
    assert state["active"]["requested_protocol"] == "quic"
    assert state["candidate"] is None
    assert state["draining"] is None
    assert spawned_protocols == ["http2", "quic"]
    assert drained == [active_pid, alternate_pid]
    assert results[0]["result"] == "no_improvement"
    assert results[0]["result_protocol"] == "quic"


def test_ra_tq_021_tail_rollback_stays_pending_if_replacement_loses_readiness(
    monkeypatch,
    tmp_path,
) -> None:
    """RA-TQ-021: A rollback replacement that loses readiness remains pending for reconciliation."""

    config, _active_pid, first_candidate_pid, alive = _setup_recovery(
        monkeypatch,
        tmp_path,
        _quality(180),
    )
    alternate_pid = 333
    rollback_pid = 444
    alive.update({alternate_pid, rollback_pid})
    previous_path = _request_path(202, 900, 1840, slow_rate=0.08)
    previous = {**_quality(80), "protocol": "quic", "request_path": previous_path}
    worse_path = _request_path(300, 1200, 2400, slow_rate=0.12)
    spawned_pids = iter([alternate_pid, rollback_pid])
    measurement_count = 0
    rollback_lost_readiness = False
    results = []

    def spawn_background(args, pid_path, stdout_name, stderr_name, env=None, *, bind_process_home):
        pid = next(spawned_pids)
        pid_path.write_text(str(pid), encoding="utf-8")
        return pid

    def measure_promoted_route(cfg, protocol, metrics_url):
        nonlocal measurement_count, rollback_lost_readiness
        measurement_count += 1
        if measurement_count == 2:
            rollback_lost_readiness = True
        return worse_path, _quality(80)

    monkeypatch.setattr(runtime, "spawn_background", spawn_background)
    monkeypatch.setattr(runtime, "stop_pid", lambda pid, timeout=8: alive.discard(pid) is None)
    monkeypatch.setattr(remote_access, "_measure_promoted_route", measure_promoted_route)
    monkeypatch.setattr(
        remote_access,
        "_connector_ready_now",
        lambda pid, url: not (pid == rollback_pid and rollback_lost_readiness),
    )
    monkeypatch.setattr(remote_access, "_finish_recovery", lambda **result: results.append(result))

    remote_access._run_route_optimization(config, "tail_latency", previous)

    state = json.loads(remote_access._state_path().read_text(encoding="utf-8"))
    assert remote_access._read_pid() == rollback_pid
    assert state["active"]["requested_protocol"] == "quic"
    assert state["pending_tail_rollback"] == {
        "active_pid": rollback_pid,
        "previous_protocol": "quic",
        "speed_trial": True,
    }
    assert results[0]["result"] == "failed"


@pytest.mark.parametrize(
    "bad_overrides",
    [
        {"packet_loss_per_minute": 1},
        {"ha_connections": 3},
    ],
)
def test_ra_tq_018_tail_candidate_must_pass_connector_error_gates(
    monkeypatch, tmp_path, bad_overrides
) -> None:
    """RA-TQ-018: Tail candidates must pass connector availability and packet-loss gates."""

    config, active_pid, first_candidate_pid, alive = _setup_recovery(
        monkeypatch,
        tmp_path,
        _quality(180),
    )
    config.remote_access.vibe_cloud.transport_protocol = "quic"
    config.save()
    remote_access._write_state(
        active_pid,
        config,
        "/usr/local/bin/cloudflared",
        "http://127.0.0.1:29001",
        requested_protocol="quic",
    )
    rollback_pid = 333
    alive.add(rollback_pid)
    previous_path = _request_path(202, 900, 1840, slow_rate=0.08)
    previous = {**_quality(80), "protocol": "quic", "request_path": previous_path}
    better_path = _request_path(170, 386, 621)
    bad_connector = {**_quality(80), **bad_overrides}
    measurements = iter([(better_path, bad_connector), (previous_path, _quality(80))])
    spawned_pids = iter([first_candidate_pid, rollback_pid])
    results = []

    def spawn_background(args, pid_path, stdout_name, stderr_name, env=None, *, bind_process_home):
        pid = next(spawned_pids)
        pid_path.write_text(str(pid), encoding="utf-8")
        return pid

    monkeypatch.setattr(runtime, "spawn_background", spawn_background)
    monkeypatch.setattr(runtime, "stop_pid", lambda pid, timeout=8: alive.discard(pid) is None)
    monkeypatch.setattr(
        remote_access,
        "_measure_promoted_route",
        lambda cfg, protocol, metrics_url: next(measurements),
    )
    monkeypatch.setattr(remote_access, "_finish_recovery", lambda **result: results.append(result))

    remote_access._run_route_optimization(config, "tail_latency", previous)

    state = json.loads(remote_access._state_path().read_text(encoding="utf-8"))
    assert remote_access._read_pid() == rollback_pid
    assert state["active"]["requested_protocol"] == "quic"
    assert state["pending_tail_rollback"] is None
    assert active_pid not in alive
    assert results[0]["result"] == "no_improvement"


def test_tail_latency_promotes_quic_over_http2_despite_live_client_request_errors(
    monkeypatch, tmp_path
) -> None:
    """Live client stream cancellations during promoted evaluation must not pin auto on HTTP/2."""

    config, active_pid, candidate_pid, alive = _setup_recovery(
        monkeypatch,
        tmp_path,
        _quality(180),
    )
    config.remote_access.vibe_cloud.transport_protocol = "auto"
    config.save()
    remote_access._write_state(
        active_pid,
        config,
        "/usr/local/bin/cloudflared",
        "http://127.0.0.1:29001",
        requested_protocol="http2",
    )
    remote_access._set_preferred_protocol("http2")
    previous_path = _request_path(420, 3581.9, 3653.3, slow_rate=0.12)
    previous = {
        **_quality(80),
        "protocol": "http2",
        "request_errors_per_minute": None,
        "request_path": previous_path,
    }
    better_path = _request_path(202.3, 244.7, 252.7)
    quic_connector_with_client_cancels = {
        **_quality(80),
        "protocol": "quic",
        "request_errors_per_minute": 37.5,
    }
    spawned_protocols = []
    results = []

    def spawn_background(args, pid_path, stdout_name, stderr_name, env=None, *, bind_process_home):
        spawned_protocols.append(env["TUNNEL_TRANSPORT_PROTOCOL"])
        pid_path.write_text(str(candidate_pid), encoding="utf-8")
        return candidate_pid

    monkeypatch.setattr(runtime, "spawn_background", spawn_background)
    monkeypatch.setattr(runtime, "stop_pid", lambda pid, timeout=8: alive.discard(pid) is None)
    monkeypatch.setattr(
        remote_access,
        "_measure_promoted_route",
        lambda cfg, protocol, metrics_url: (better_path, quic_connector_with_client_cancels),
    )
    monkeypatch.setattr(remote_access, "_finish_recovery", lambda **result: results.append(result))

    remote_access._run_route_optimization(config, "tail_latency", previous)

    assert spawned_protocols == ["quic"]
    assert results[0]["result"] == "improved"
    assert results[0]["result_protocol"] == "quic"
    assert remote_access._stored_preferred_protocol() == "quic"
    assert remote_access._initial_connector_protocol(config) == "quic"


def test_tail_recovery_rechecks_cancellation_before_next_protocol(monkeypatch, tmp_path) -> None:
    config, _active_pid, candidate_pid, alive = _setup_recovery(monkeypatch, tmp_path, _quality(180))
    previous_path = _request_path(202, 900, 1840, slow_rate=0.08)
    previous = {**_quality(80), "protocol": "quic", "request_path": previous_path}
    spawned_protocols = []
    results = []

    def spawn_background(args, pid_path, stdout_name, stderr_name, env=None, *, bind_process_home):
        spawned_protocols.append(env["TUNNEL_TRANSPORT_PROTOCOL"])
        pid_path.write_text(str(candidate_pid), encoding="utf-8")
        return candidate_pid

    def stop_pid(pid, timeout=8):
        alive.discard(pid)
        return True

    def stop_during_measurement(cfg, protocol, metrics_url):
        assert remote_access.stop(cfg)["ok"] is True
        return _request_path(250, 950, 1900, slow_rate=0.08), _quality(80)

    monkeypatch.setattr(runtime, "spawn_background", spawn_background)
    monkeypatch.setattr(runtime, "stop_pid", stop_pid)
    monkeypatch.setattr(remote_access, "_measure_promoted_route", stop_during_measurement)
    monkeypatch.setattr(remote_access, "_finish_recovery", lambda **result: results.append(result))

    try:
        remote_access._run_route_optimization(config, "tail_latency", previous)
    finally:
        remote_access._RECOVERY_CANCEL_EVENT.clear()

    assert spawned_protocols == ["http2"]
    assert remote_access._read_pid() is None
    assert results[0]["result"] == "failed"


_UNAVAILABLE_REQUEST_PATH = {
    **_request_path(3500, 3500, 3500, failure_rate=1.0),
    "status": "unavailable",
    "success_count": 0,
}


@pytest.mark.parametrize(
    ("previous", "candidate_protocol", "expected_protocol", "expected_preference"),
    [
        # Partial availability keeps the existing edge-reselection behavior.
        ({"ha_connections": 2, "protocol": "quic"}, "quic", "auto", "quic"),
        # RA-TQ-033: a dead QUIC route is replaced over HTTP/2, whether the
        # connector admits it or still reports a stale ready connection.
        ({"ha_connections": 0, "protocol": "quic"}, "http2", "http2", "http2"),
        (
            {"ha_connections": 1, "protocol": "quic", "request_path": _UNAVAILABLE_REQUEST_PATH},
            "http2",
            "http2",
            "http2",
        ),
        (
            {"ha_connections": 4, "protocol": "quic", "request_path": _UNAVAILABLE_REQUEST_PATH},
            "http2",
            "http2",
            "http2",
        ),
        # Cloudflare auto already starts on QUIC, the alternative to a dead
        # HTTP/2 route; the transport it verified replaces the failed preference.
        ({"ha_connections": 0, "protocol": "http2"}, "quic", "auto", "quic"),
    ],
)
def test_ra_tq_033_availability_recovery_protocol_follows_route_outage(
    monkeypatch,
    tmp_path,
    previous,
    candidate_protocol,
    expected_protocol,
    expected_preference,
) -> None:
    """RA-TQ-033: A route that serves no public requests recovers over the other transport despite cooldown."""

    config, active_pid, candidate_pid, alive = _setup_recovery(
        monkeypatch,
        tmp_path,
        {**_quality(80), "protocol": candidate_protocol},
    )
    remote_access._write_state(
        active_pid,
        config,
        "/usr/local/bin/cloudflared",
        "http://127.0.0.1:29001",
        requested_protocol=previous["protocol"],
    )
    monkeypatch.setattr(remote_access, "_PREFERRED_PROTOCOL", previous["protocol"])
    remote_access._set_preferred_protocol(previous["protocol"])
    spawned_protocols = []
    results = []
    drain_preferences = []

    def spawn_background(args, pid_path, stdout_name, stderr_name, env=None, *, bind_process_home):
        spawned_protocols.append(env["TUNNEL_TRANSPORT_PROTOCOL"])
        pid_path.write_text(str(candidate_pid), encoding="utf-8")
        return candidate_pid

    def stop_pid(pid, timeout=8):
        # The drain can outlive the process, so the preference must already be durable.
        drain_preferences.append(remote_access._stored_preferred_protocol())
        alive.discard(pid)
        return True

    monkeypatch.setattr(runtime, "spawn_background", spawn_background)
    monkeypatch.setattr(runtime, "stop_pid", stop_pid)
    monkeypatch.setattr(remote_access, "_finish_recovery", lambda **result: results.append(result))

    remote_access._run_route_optimization(
        config,
        "availability",
        {**_quality(80), **previous},
    )

    assert spawned_protocols == [expected_protocol]
    assert results[0]["result"] == "improved"
    assert drain_preferences == [expected_preference]


@pytest.mark.parametrize(
    ("request_path", "expected_started"),
    [
        # RA-TQ-033: a route serving no public request overrides the cooldown
        # even though cloudflared still reports one ready connection.
        (_UNAVAILABLE_REQUEST_PATH, True),
        (_request_path(900, 1800, 2500, failure_rate=0.5), False),
    ],
)
def test_ra_tq_033_unavailable_route_bypasses_recovery_cooldown(
    monkeypatch,
    tmp_path,
    request_path,
    expected_started,
) -> None:
    started = []

    class FakeThread:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

        def start(self):
            started.append(self)

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    now = time.time()
    previous = {**_quality(80), "ha_connections": 1, "protocol": "quic", "request_path": request_path}
    monkeypatch.setattr(remote_access, "status", lambda config=None: {"running": True})
    monkeypatch.setattr(remote_access, "_fresh_active_comparison_snapshot", lambda *args, **kwargs: previous)
    monkeypatch.setattr(remote_access, "_set_recovery_state", lambda **changes: changes)
    monkeypatch.setattr(remote_access.threading, "Thread", FakeThread)
    with remote_access._RECOVERY_LOCK:
        remote_access._RECOVERY_THREAD = None
        remote_access._RECOVERY_STATE["next_attempt_at"] = remote_access.tunnel_quality.utc_timestamp(now + 3600)
        remote_access._RECOVERY_STATE["last_trigger"] = "latency"

    try:
        result = remote_access.optimize_route(trigger="availability", automatic_snapshot=previous)
    finally:
        with remote_access._RECOVERY_LOCK:
            remote_access._RECOVERY_THREAD = None
            remote_access._RECOVERY_STATE.clear()
            remote_access._RECOVERY_STATE.update(remote_access.tunnel_quality.empty_recovery())
            remote_access._RECOVERY_STATE["last_trigger"] = "latency"

    assert result["ok"] is expected_started
    assert len(started) == int(expected_started)


def test_optimize_route_reserves_single_candidate_atomically(monkeypatch, tmp_path) -> None:
    started = []
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))

    class FakeThread:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

        def start(self):
            started.append(self)

    monkeypatch.setattr(remote_access, "status", lambda config=None: {"running": True})
    monkeypatch.setattr(remote_access, "_fresh_active_comparison_snapshot", lambda *args, **kwargs: _quality(250))
    monkeypatch.setattr(remote_access, "_set_recovery_state", lambda **changes: changes)
    monkeypatch.setattr(remote_access.threading, "Thread", FakeThread)
    with remote_access._RECOVERY_LOCK:
        remote_access._RECOVERY_THREAD = None
        remote_access._RECOVERY_STATE.clear()
        remote_access._RECOVERY_STATE.update(remote_access.tunnel_quality.empty_recovery())

    try:
        first = remote_access.optimize_route(trigger="manual")
        second = remote_access.optimize_route(trigger="manual")
    finally:
        with remote_access._RECOVERY_LOCK:
            remote_access._RECOVERY_THREAD = None

    assert first["ok"] is True
    assert second["ok"] is False
    assert second["error"] == "route_optimization_evaluating"
    assert len(started) == 1


def test_ra_tq_033_unavailable_retries_cap_at_sixty_seconds(monkeypatch) -> None:
    """Outage retries bypass performance debt, but stay bounded after failure."""
    now = 2_000_000_000.0
    monkeypatch.setattr(remote_access.time, "time", lambda: now)
    remote_access._RECOVERY_STATE.update(
        last_trigger="latency", attempt_count_window=10,
        next_attempt_at=remote_access.tunnel_quality.utc_timestamp(now + 300),
    )
    assert remote_access._reserve_recovery(object(), manual=False, emergency=True, now=now) is None
    remote_access._set_recovery_state(state="evaluating", last_trigger="availability")
    for delay in (15, 30, 60, 60, 60):
        remote_access._finish_recovery(trigger="availability", result="failed", previous_median=None, result_median=None)
        remote_access._RECOVERY_THREAD = None
        assert remote_access._parse_timestamp(remote_access._recovery_payload()["next_attempt_at"]) == pytest.approx(now + delay)
        assert remote_access._reserve_recovery(object(), manual=False, emergency=True, now=now + delay - 1) == "route_optimization_auto_wait"
        now += delay
        assert remote_access._reserve_recovery(object(), manual=False, emergency=True, now=now) is None


def test_ra_tq_036_manual_retries_ignore_auto_debt_and_debounce_does_not_slide(monkeypatch):
    """RA-TQ-036: Manual intent bypasses automatic debt without sliding debounce."""
    now = 2_000_000_000.0
    started = []

    class FakeThread:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

        def start(self):
            started.append(self)

    monkeypatch.setattr(remote_access.time, "time", lambda: now)
    monkeypatch.setattr(remote_access.threading, "Thread", FakeThread)
    monkeypatch.setattr(remote_access, "status", lambda config=None: {"running": True})
    monkeypatch.setattr(remote_access, "_fresh_active_comparison_snapshot", lambda *args, **kwargs: _quality(250))
    remote_access._RECOVERY_STATE.update(
        state="cooldown", attempt_count_window=10,
        last_attempt_at=remote_access.tunnel_quality.utc_timestamp(now - 60),
        next_attempt_at=remote_access.tunnel_quality.utc_timestamp(now + 6 * 3600),
    )
    for _ in range(3):
        result = remote_access.optimize_route(trigger="manual")
        assert result["ok"] is True
        before_duplicate = remote_access._recovery_payload()
        assert remote_access.optimize_route()["error"] == "route_optimization_evaluating"
        assert remote_access._recovery_payload() == before_duplicate
        remote_access._finish_recovery(trigger="manual", result="no_improvement", previous_median=250, result_median=240)
        remote_access._RECOVERY_THREAD = None
        finished = now
        before_debounce = remote_access._recovery_payload()
        for seconds in (1, 5, 9):
            now = finished + seconds
            refusal = remote_access.optimize_route()
            assert refusal["error"] == "route_optimization_debounce"
            assert refusal["retry_at"] == remote_access.tunnel_quality.utc_timestamp(finished + 10)
            assert refusal["retry_after_seconds"] == 10 - seconds
            assert remote_access._recovery_payload() == before_debounce
        now = finished + 10
    assert len(started) == 3


def test_ra_tq_037_performance_retry_streak_cap_expiry_and_success(monkeypatch):
    """RA-TQ-037: Retry delay follows unsuccessful streaks and resets on success."""
    now = 2_000_000_000.0
    monkeypatch.setattr(remote_access.time, "time", lambda: now)
    for count, delay in enumerate((60, 120, 300, 300), start=1):
        remote_access._finish_recovery(trigger="latency", result="failed", previous_median=250, result_median=None)
        recovery = remote_access._recovery_payload()
        assert recovery["attempt_count_window"] == count
        assert remote_access._parse_timestamp(recovery["next_attempt_at"]) == now + delay
        assert remote_access._reserve_recovery(object(), manual=False, emergency=False, now=now + delay - 1) == "route_optimization_auto_wait"
        now += delay
        remote_access._normalize_recovery_schedule(legacy=False, now=now)
        assert remote_access._recovery_payload()["state"] == "idle"
        assert remote_access._reserve_recovery(object(), manual=False, emergency=False, now=now) is None
        remote_access._RECOVERY_THREAD = None
    remote_access._finish_recovery(trigger="latency", result="improved", previous_median=250, result_median=120)
    assert remote_access._recovery_payload()["attempt_count_window"] == 0
    assert remote_access._recovery_payload()["next_attempt_at"] is None
    remote_access._finish_recovery(trigger="latency", result="failed", previous_median=250, result_median=None)
    assert remote_access._parse_timestamp(remote_access._recovery_payload()["next_attempt_at"]) == now + 60


@pytest.fixture
def after_tail_improvement(monkeypatch, tmp_path, request):
    real_set = remote_access._set_recovery_state
    config, *_ = _setup_recovery(monkeypatch, tmp_path, _quality(80))
    monkeypatch.setattr(remote_access, "_set_recovery_state", real_set)
    epoch = now = 2_000_000_000.0
    monkeypatch.setattr(remote_access.time, "time", lambda: now)
    monkeypatch.setattr(remote_access.time, "monotonic", lambda: now)
    monkeypatch.setattr(remote_access, "status", lambda config=None: {"running": True})
    started = []
    monkeypatch.setattr(remote_access.threading.Thread, "start", lambda thread: started.append(thread))
    baseline = getattr(request, "param", _request_path(200, 900, 1800, slow_rate=0.04))
    monkeypatch.setattr(
        remote_access, "_run_tail_protocol_recovery",
        lambda *a, **kw: ("improved", "http2", _request_path(150, 380, 620)),
    )
    remote_access._run_route_optimization(config, "tail_latency", {"protocol": "quic", "request_path": baseline})
    assert remote_access._recovery_payload()["last_result"] == "improved"

    def retry(seconds, path, *, trigger="tail_latency", connections=4):
        nonlocal now
        now = epoch + seconds
        remote_access._normalize_recovery_schedule(legacy=False, now=now)
        evidence = {"protocol": "http2", "ha_connections": connections, "request_path": path}
        return remote_access.optimize_route(config, trigger=trigger, automatic_snapshot=evidence)

    return retry, started, config


def test_ra_tq_037_improved_tail_does_not_switch_back_on_the_same_wobble(after_tail_improvement):
    retry, started, _ = after_tail_improvement
    wobble = _request_path(200, 900, 1800, slow_rate=0.04)
    for elapsed in (240, 480, 539):
        result = retry(elapsed, wobble)
        assert not result["ok"]
        assert result["error"] == "route_optimization_auto_wait"
        assert result["retry_after_seconds"] == 540 - elapsed
    assert not started
    assert retry(540, wobble)["optimization_started"]
    assert len(started) == 1


@pytest.mark.parametrize(("trigger", "connections", "path"), [
    ("tail_latency", 4, _request_path(350, 1800, 2200)),
    ("tail_latency", 4, _request_path(250, 900, 3200)),
    ("tail_latency", 4, _request_path(250, 900, 1800, failure_rate=0.15)),
    ("tail_latency", 4, _request_path(200, 930, 1850, slow_rate=0.04)),
    ("tail_latency", 4, _request_path(1100, 1100, 1100, slow_rate=0.90)),
    ("tail_latency", 4, _request_path(200, 900, 1800, slow_rate=0.05)),
    ("availability", 0, None),
])
def test_ra_tq_037_real_degradation_can_switch_after_tail_improvement(after_tail_improvement, trigger, connections, path):
    retry, started, _ = after_tail_improvement
    assert retry(180, path, trigger=trigger, connections=connections)["ok"]
    assert len(started) == 1


@pytest.mark.parametrize(("after_tail_improvement", "path"), [
    (_request_path(250, 3150, 3500, slow_rate=0.12), _request_path(250, 3500, 3500, slow_rate=0.09, failure_rate=0.09)),
    (_request_path(3400, 3500, 3500, slow_rate=1), _request_path(3400, 3400, 3400, slow_rate=1)),
    (_request_path(250, 1200, 2400, slow_rate=0.08), _request_path(250, 1200, 3500, slow_rate=0.08)),
    ({**_request_path(200, 900, 1800), "latency_ms": {}}, _request_path(200, 900, 1800)),
], indirect=["after_tail_improvement"])
def test_ra_tq_037_no_hold_near_probe_timeout_or_without_baseline(after_tail_improvement, path):
    retry, started, _ = after_tail_improvement
    assert retry(180, path)["ok"]
    assert len(started) == 1


@pytest.mark.parametrize("change", ["pid", "edge_bind_address", "edge_ip_version", "restart", "re-pair"])
def test_ra_tq_039_tail_hold_is_local_to_the_live_connector_and_binding(after_tail_improvement, change):
    retry, started, config = after_tail_improvement
    path = _request_path(200, 900, 1800, slow_rate=0.04)
    assert retry(180, path)["error"] == "route_optimization_auto_wait"
    if change == "restart":
        assert remote_access.start_tunnel_quality_monitor()
        assert remote_access._recovery_payload()["last_result"] == "improved"
        started.clear()  # Monitor thread, not an optimization.
    elif change == "re-pair":
        config.remote_access.vibe_cloud.session_secret = "different-pairing"
    else:
        state = remote_access._read_state()
        if change == "pid":
            state["active"]["pid"] = 333
        else:
            state[change] = "192.0.2.10" if change == "edge_bind_address" else "6"
        runtime.write_json(remote_access._state_path(), state)
    remote_access._observe_quality_context("http2")
    assert retry(195, path)["ok"]
    assert len(started) == 1


@pytest.mark.parametrize("version", [1, 2])
@pytest.mark.parametrize("age", [30, 1800])
def test_ra_tq_038_legacy_history_rebases_once_and_discards_bypass(monkeypatch, version, age):
    """RA-TQ-038: Upgrade rebases old debt once and never restores manual lockout."""
    now = 2_000_000_000.0
    monkeypatch.setattr(remote_access.time, "time", lambda: now)
    monkeypatch.setattr(remote_access.threading.Thread, "start", lambda self: None)
    runtime.write_json(remote_access._quality_history_path(), {
        "schema_version": version,
        "recovery": {**remote_access.tunnel_quality.empty_recovery(),
                     "state": "cooldown", "last_result": "failed", "last_trigger": "latency",
                     "last_attempt_at": remote_access.tunnel_quality.utc_timestamp(now - age),
                     "next_attempt_at": remote_access.tunnel_quality.utc_timestamp(now - age + 21600),
                     "attempt_count_window": 10},
        "attempts": [now - 60, now - 30], "manual_bypass_used": True,
        "emergency_bypass_used": True,
    })
    remote_access.start_tunnel_quality_monitor()
    recovery = remote_access._recovery_payload()
    assert recovery["attempt_count_window"] == 1
    expected_due = remote_access.tunnel_quality.utc_timestamp(now + 30) if age == 30 else None
    assert recovery["next_attempt_at"] == expected_due
    # Persist and restart through the actual history owner: no new postponement.
    remote_access._persist_quality_snapshot({"recovery": recovery})
    history = runtime.read_json(remote_access._quality_history_path())
    assert "manual_bypass_used" not in history
    assert "attempts" not in history
    now += 5
    remote_access._QUALITY_MONITOR_STARTED = False
    remote_access.start_tunnel_quality_monitor()
    assert remote_access._recovery_payload()["next_attempt_at"] == expected_due
    assert remote_access._reserve_recovery(object(), manual=True, emergency=False, now=now) is None


@pytest.mark.parametrize("change", ["pid", "protocol", "edge_bind_address", "edge_ip_version", "unknown", "colo"])
def test_ra_tq_039_observed_context_resets_external_debt_not_missing_evidence(monkeypatch, change):
    config = _config()
    remote_access._write_state(111, config, "/fake/cloudflared", "http://metrics", "auto")
    remote_access._observe_quality_context("quic")
    evaluator = remote_access._QUALITY_EVALUATOR
    remote_access._RECOVERY_STATE.update(state="cooldown", attempt_count_window=3, next_attempt_at="2035-01-01T00:00:00Z")
    state = remote_access._read_state()
    protocol = "quic"
    if change == "pid":
        state["active"]["pid"] = 222
    elif change == "protocol":
        protocol = "http2"
    elif change == "unknown":
        protocol = "unknown"
    elif change == "edge_bind_address":
        state[change] = "192.0.2.10"
    elif change == "edge_ip_version":
        state[change] = "6"
    else:
        state["colo"] = "new"
    runtime.write_json(remote_access._state_path(), state)
    remote_access._observe_quality_context(protocol)
    changed = change not in {"unknown", "colo"}
    assert (remote_access._QUALITY_EVALUATOR is not evaluator) is changed
    assert remote_access._recovery_payload()["attempt_count_window"] == (0 if changed else 3)


def test_ra_tq_039_completion_records_rollback_context_missed_by_monitor(monkeypatch):
    """RA-TQ-039: An optimizer-owned rollback retains its completion's retry debt."""
    now = 2_000_000_000.0
    monkeypatch.setattr(remote_access.time, "time", lambda: now)
    config = _config()
    remote_access._write_state(111, config, "/fake/cloudflared", "http://metrics", "quic")
    remote_access._observe_quality_context("quic")
    remote_access._RECOVERY_STATE.update(attempt_count_window=2)
    # A tail evaluation promoted then rolled back between monitor ticks. Its
    # rollback uses a new PID, but must not look like an external replacement.
    remote_access._write_state(333, config, "/fake/cloudflared", "http://rollback", "quic")
    remote_access._finish_recovery(trigger="tail_latency", result="no_improvement", previous_median=None, result_median=None, previous_protocol="quic", result_protocol="quic")
    finished = remote_access._recovery_payload()
    remote_access._observe_quality_context("quic")
    assert remote_access._recovery_payload() == finished
    assert finished["attempt_count_window"] == 3
    assert remote_access._parse_timestamp(finished["next_attempt_at"]) == now + 300


def test_ra_tq_036_manual_comparison_scrapes_instead_of_reusing_cached_path(monkeypatch):
    old = {**_quality(400), "sampled_at": remote_access.tunnel_quality.utc_timestamp(time.time())}
    monkeypatch.setattr(remote_access, "_state_connector", lambda name: {"metrics_url": "http://metrics", "requested_protocol": "quic"})
    monkeypatch.setattr(remote_access.tunnel_quality, "scrape_metrics", lambda url: _metrics_sample())
    previous = remote_access._fresh_active_comparison_snapshot({"tunnel_quality": old}, trigger="manual", now=time.time())
    assert previous["rtt_ms"]["median"] == 77.5
    assert previous["protocol"] == "quic"


def test_ra_tq_036_second_manual_evaluation_during_same_automatic_wait(monkeypatch):
    """Regression: the released once-per-episode bypass rejected the second call."""
    now = 2_000_000_000.0
    started = []

    class FakeThread:
        def __init__(self, **kwargs):
            pass

        def start(self):
            started.append(self)

    monkeypatch.setattr(remote_access.time, "time", lambda: now)
    monkeypatch.setattr(remote_access.threading, "Thread", FakeThread)
    monkeypatch.setattr(remote_access, "status", lambda config=None: {"running": True})
    monkeypatch.setattr(remote_access, "_fresh_active_comparison_snapshot", lambda *args, **kwargs: _quality(250))
    remote_access._RECOVERY_STATE.update(
        state="cooldown", next_attempt_at=remote_access.tunnel_quality.utc_timestamp(now + 21600),
        last_attempt_at=remote_access.tunnel_quality.utc_timestamp(now - 60),
    )
    assert remote_access.optimize_route()["ok"] is True
    remote_access._RECOVERY_THREAD = None  # The first evaluation has completed.
    now += 31 * 60
    assert remote_access.optimize_route()["ok"] is True
    assert len(started) == 2


def test_ra_tq_036_manual_evaluation_compares_fresh_baseline_before_candidate(monkeypatch, tmp_path):
    config, active_pid, candidate_pid, alive = _setup_recovery(monkeypatch, tmp_path, _quality(180))
    results = []
    measurements = []
    monkeypatch.setattr(remote_access, "_finish_recovery", lambda **result: results.append(result))

    def measure(config, protocol, metrics_url, *, attempts):
        measurements.append(remote_access._read_pid())
        return _request_path(100, 150, 200), {**_quality(100), "protocol": "quic"}

    monkeypatch.setattr(remote_access, "_measure_promoted_route", measure)
    monkeypatch.setattr(runtime, "stop_pid", lambda pid, timeout=8: alive.discard(pid) or True)
    remote_access._run_route_optimization(config, "manual", {**_quality(250), "protocol": "quic"}, manual=True)
    assert measurements == [active_pid]
    assert remote_access._read_pid() == active_pid  # 180 is worse than fresh 100, not better than stale 250.
    assert candidate_pid not in alive
    assert results[0]["result"] == "no_improvement"
    assert results[0]["previous_median"] == 100


@pytest.mark.parametrize(
    ("success", "latency", "profile", "expected"),
    [(False, 3500, "balanced", "availability"), (True, 1500, "balanced", "tail_latency"),
     (True, 600, "low_latency", "tail_latency"), (True, 600, "stable", "manual")],
)
def test_ra_tq_036_manual_measures_enough_real_samples_for_path_policy(monkeypatch, tmp_path, success, latency, profile, expected):
    config, _active_pid, _candidate_pid, alive = _setup_recovery(monkeypatch, tmp_path, _quality(180))
    config.remote_access.vibe_cloud.optimization_profile = profile
    config.save()
    results = []
    probes = []
    monkeypatch.setattr(remote_access.time, "sleep", lambda delay: None)
    monkeypatch.setattr(remote_access, "_finish_recovery", lambda **result: results.append(result))
    monkeypatch.setattr(runtime, "stop_pid", lambda pid, timeout=8: alive.discard(pid) or True)

    def probe(*args, **kwargs):
        probes.append(remote_access._read_pid())
        return remote_access.tunnel_quality.RequestPathSample(time.time(), (latency,), (success,))

    def evaluate_tail(config, binary, previous, *, manual):
        assert manual
        assert previous["request_path"]["confidence"] == "high"
        assert previous["request_path"]["sample_count"] == 30
        return "no_improvement", "quic", previous["request_path"]

    monkeypatch.setattr(remote_access.tunnel_quality, "probe_request_path", probe)
    monkeypatch.setattr(remote_access, "_run_tail_protocol_recovery", evaluate_tail)
    remote_access._run_route_optimization(config, "manual", {**_quality(80), "protocol": "quic"}, manual=True)
    assert len(probes) == 30
    assert results[0]["trigger"] == expected
    if not success:
        assert results[0]["result"] == "improved"  # Restored availability, despite worse QUIC RTT.


def test_ra_tq_037_final_trigger_owns_retry_streak(monkeypatch):
    now = 2_000_000_000.0
    monkeypatch.setattr(remote_access.time, "time", lambda: now)
    remote_access._RECOVERY_STATE.update(state="evaluating", last_trigger="latency", attempt_count_window=10)
    # The active process can exit *during* a performance evaluation.
    remote_access._finish_recovery(trigger="availability", result="failed", previous_median=250, result_median=None)
    recovery = remote_access._recovery_payload()
    assert recovery["attempt_count_window"] == 1
    assert remote_access._parse_timestamp(recovery["next_attempt_at"]) == now + 15


@pytest.mark.parametrize('pause', ['rejection', 'ending'])
def test_ra_tq_034_monitor_defers_public_probes_and_recovery_until_binding_returns(monkeypatch, tmp_path, pause):
    from vibe import binding_cut, binding_health

    config, active_pid, _, _ = _setup_recovery(monkeypatch, tmp_path, _quality(180))
    config.remote_access.vibe_cloud.instance_secret = 'device-secret'
    config.save()
    if pause == 'rejection':
        binding_health._set(config, rejected=True)
        assert binding_health.rejected_at(config) is not None
    else:
        monkeypatch.setattr(binding_cut, 'latest', binding_cut.Cut(1, True))
    probes, decisions = [], []
    monkeypatch.setattr(remote_access.tunnel_quality.BackgroundRequestPathProbe, 'poll',
                        lambda self, context, url, **kw: probes.append(url))
    monkeypatch.setattr(remote_access.tunnel_quality.BackgroundOriginControl, 'poll', lambda *a, **kw: None)
    monkeypatch.setattr(remote_access.tunnel_quality, 'fast_origin', lambda *a: True)
    monkeypatch.setattr(remote_access._QUALITY_EVALUATOR, 'automatic_decision',
                        lambda *a: (decisions.append(len(probes)), None))

    def tick(seconds):
        if len(probes) == 2:
            if pause == 'ending':
                binding_cut.latest = None
            else:
                binding_health._set(config, rejected=False)
        if len(probes) >= 3:
            raise _StopMonitor

    monkeypatch.setattr(remote_access.time, 'sleep', tick)
    with pytest.raises(_StopMonitor):
        remote_access._quality_monitor_loop(15, remote_access._quality_state_path())
    assert probes == [None, None, 'https://alex.avibe.bot/health']
    assert decisions == [3]
    assert remote_access._read_pid() == active_pid


def test_ra_tq_039_monitor_discards_sample_if_completion_replaces_connector(monkeypatch, tmp_path):
    real_set = remote_access._set_recovery_state
    config, _active_pid, _candidate_pid, alive = _setup_recovery(monkeypatch, tmp_path, _quality(180))
    remote_access._write_state(111, config, "/fake/cloudflared", "http://old", "quic")
    remote_access._observe_quality_context("quic")
    remote_access._RECOVERY_STATE.update(last_trigger="tail_latency", attempt_count_window=2)
    monkeypatch.setattr(remote_access, "_set_recovery_state", real_set)
    monkeypatch.setattr(remote_access, "_public_health_url", lambda config: None)
    published = []
    monkeypatch.setattr(remote_access, "_persist_quality_snapshot", lambda snapshot, **kwargs: published.append(snapshot) or True)

    def late_sample(url):
        # Promotion/finish races an already-started scrape of the previous PID.
        alive.add(333)
        remote_access._pid_path().write_text("333")
        remote_access._write_state(333, config, "/fake/cloudflared", "http://new", "http2")
        remote_access._finish_recovery(trigger="tail_latency", result="no_improvement", previous_median=None, result_median=None, previous_protocol="quic")
        return _metrics_sample()

    def stop_tick(seconds):
        raise _StopMonitor

    monkeypatch.setattr(remote_access.tunnel_quality, "scrape_metrics", late_sample)
    monkeypatch.setattr(remote_access.time, "sleep", stop_tick)
    with pytest.raises(_StopMonitor):
        remote_access._quality_monitor_loop(15, remote_access._quality_state_path())
    assert remote_access._recovery_payload()["attempt_count_window"] == 3
    assert remote_access._recovery_payload()["next_attempt_at"] is not None
    assert remote_access._QUALITY_CONTEXT["protocol"] == "http2"
    assert len(published) == 1  # Completion only, never the obsolete scrape.


@pytest.mark.parametrize("owner", ["candidate", "draining", "pending_tail_rollback"])
def test_ra_tq_039_failed_transition_remains_owned_without_live_worker(monkeypatch, owner):
    config = _config()
    remote_access._write_state(111, config, "/fake/cloudflared", "http://old", "quic")
    remote_access._observe_quality_context("quic")
    remote_access._RECOVERY_STATE.update(attempt_count_window=2)
    remote_access._write_state(333, config, "/fake/cloudflared", "http://new", "http2")
    state = remote_access._read_state()
    state[owner] = {"active_pid": 333, "previous_protocol": "quic"} if owner == "pending_tail_rollback" else {"pid": 222}
    runtime.write_json(remote_access._state_path(), state)
    remote_access._finish_recovery(trigger="tail_latency", result="failed", previous_median=None, result_median=None, previous_protocol="quic")
    finished = remote_access._recovery_payload()
    assert remote_access._QUALITY_CONTEXT["protocol"] == "http2"
    assert remote_access._observe_quality_context("http2") is False
    assert remote_access._recovery_payload() == finished


@pytest.mark.parametrize("change", ["stop", "disable"])
@pytest.mark.parametrize("trigger", ["latency", "tail_latency"])
def test_ra_tq_041_stop_or_disable_wins_candidate_promotion_race(monkeypatch, tmp_path, change, trigger):
    """RA-TQ-041: Stop/disable between evaluation and promotion prevents cutover."""
    config, active_pid, candidate_pid, alive = _setup_recovery(monkeypatch, tmp_path, _quality(100))
    results = []
    monkeypatch.setattr(remote_access, "_finish_recovery", lambda **result: results.append(result))
    monkeypatch.setattr(runtime, "stop_pid", lambda pid, timeout=8: alive.discard(pid) or True)

    def before_promotion(**changes):
        if changes.get("state") == "draining":
            if change == "stop":
                remote_access._RECOVERY_CANCEL_EVENT.set()
            else:
                config.remote_access.vibe_cloud.enabled = False
                config.save()
        return changes

    monkeypatch.setattr(remote_access, "_set_recovery_state", before_promotion)
    previous = {**_quality(250), "protocol": "quic", "request_path": _request_path(700, 1400, 2000)}
    remote_access._run_route_optimization(config, trigger, previous)
    assert remote_access._read_pid() == active_pid
    assert candidate_pid not in alive
    assert results[0]["result"] == "failed"


def test_optimize_route_does_not_start_without_fresh_active_sample(monkeypatch) -> None:
    monkeypatch.setattr(remote_access, "status", lambda config=None: {"running": True})
    monkeypatch.setattr(remote_access, "_fresh_active_comparison_snapshot", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        remote_access.threading,
        "Thread",
        lambda **kwargs: (_ for _ in ()).throw(AssertionError("candidate thread must not start")),
    )

    result = remote_access.optimize_route(trigger="manual")

    assert result["ok"] is False
    assert result["error"] == "route_optimization_evidence_unavailable"


@pytest.mark.parametrize(
    ("ready_body", "expected"),
    [
        # cloudflared raises the HA gauge to 4 once the fourth connection starts
        # dialing, while the edge has registered only the first one.
        ({"status": 200, "readyConnections": 1}, False),
        ({"status": 200, "readyConnections": 3}, False),
        ({"status": 200, "readyConnections": 4}, True),
        # A /ready body without the count falls back to the HA gauge.
        ("OK", True),
    ],
)
def test_ra_tq_035_connector_readiness_counts_edge_registered_connections(
    monkeypatch,
    ready_body: dict | str,
    expected: bool,
) -> None:
    """RA-TQ-035: A Connector is ready only after the edge registers all four connections."""

    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class CloudflaredMetrics(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 - http.server API
            if self.path == "/ready":
                body = json.dumps(ready_body) if isinstance(ready_body, dict) else ready_body
            elif self.path == "/metrics":
                body = "# TYPE cloudflared_tunnel_ha_connections gauge\ncloudflared_tunnel_ha_connections 4\n"
            else:
                self.send_error(404)
                return
            payload = body.encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), CloudflaredMetrics)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setattr(remote_access, "_is_cloudflared_pid", lambda pid: True)
    try:
        metrics_url = f"http://127.0.0.1:{server.server_address[1]}"
        assert remote_access._connector_ready_now(222, metrics_url) is expected
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_ra_tq_022_public_probe_session_honors_host_network_environment(
    monkeypatch,
    tmp_path,
) -> None:
    """RA-TQ-022: Public probes honor the host proxy and CA environment."""

    ca_bundle = tmp_path / "host-ca.pem"
    ca_bundle.write_text("test CA", encoding="utf-8")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.test:8080")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", str(ca_bundle))
    monkeypatch.delenv("ALL_PROXY", raising=False)
    monkeypatch.delenv("all_proxy", raising=False)

    session = remote_access._public_probe_session()
    try:
        settings = session.merge_environment_settings(
            "https://alex.avibe.bot/health",
            {},
            None,
            None,
            None,
        )
    finally:
        session.close()

    assert session.trust_env is True
    assert settings["proxies"]["https"] == "http://proxy.test:8080"
    assert settings["verify"] == str(ca_bundle)


def test_manual_optimization_uses_active_availability_trigger(monkeypatch) -> None:
    now = time.time()
    quality = {
        **_quality(250),
        "state": "degraded",
        "ha_connections": 3,
        "sampled_at": remote_access.tunnel_quality.utc_timestamp(now),
        "rtt_ms": None,
    }
    started = []

    class FakeThread:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

        def start(self):
            started.append(self)

    monkeypatch.setattr(remote_access, "status", lambda config=None: {"running": True, "tunnel_quality": quality})
    monkeypatch.setattr(remote_access, "_state_connector", lambda name: {"metrics_url": "http://metrics"} if name == "active" else None)
    monkeypatch.setattr(remote_access.tunnel_quality, "scrape_metrics", lambda url: _metrics_sample(connections=3))
    monkeypatch.setattr(remote_access, "_set_recovery_state", lambda **changes: changes)
    monkeypatch.setattr(remote_access.threading, "Thread", FakeThread)
    with remote_access._RECOVERY_LOCK:
        remote_access._RECOVERY_THREAD = None
        remote_access._RECOVERY_STATE.clear()
        remote_access._RECOVERY_STATE.update(remote_access.tunnel_quality.empty_recovery())

    try:
        result = remote_access.optimize_route(trigger="manual")
    finally:
        with remote_access._RECOVERY_LOCK:
            remote_access._RECOVERY_THREAD = None

    assert result["ok"] is True
    assert len(started) == 1
    assert started[0].kwargs["args"][1] == "availability"


def test_error_recovery_accepts_fresh_http2_snapshot_without_rtt() -> None:
    now = time.time()
    quality = {
        **_quality(250),
        "state": "degraded",
        "sampled_at": remote_access.tunnel_quality.utc_timestamp(now),
        "rtt_ms": None,
        "request_errors_per_minute": 3,
    }

    refreshed = remote_access._fresh_active_comparison_snapshot(
        {"tunnel_quality": quality},
        trigger="errors",
        now=now,
    )

    assert refreshed == quality


def test_stale_active_snapshot_is_refreshed_before_comparison(monkeypatch, tmp_path) -> None:
    _setup_recovery(monkeypatch, tmp_path, _quality(180))
    now = time.time()
    stale = {
        **_quality(250),
        "sampled_at": remote_access.tunnel_quality.utc_timestamp(
            now - remote_access.QUALITY_COMPARISON_MAX_AGE_SECONDS - 1
        ),
    }
    sample = remote_access.tunnel_quality.MetricsSample(
        sampled_at=now,
        ready=True,
        ha_connections=4,
        edge_locations=("sin01", "sin02"),
        smoothed_rtt_ms=(70, 80, 90, 100),
        request_errors_total=0,
        packet_loss_total=0,
        closed_connections_total=0,
    )
    monkeypatch.setattr(remote_access.tunnel_quality, "scrape_metrics", lambda url: sample)

    refreshed = remote_access._fresh_active_comparison_snapshot(
        {"tunnel_quality": stale},
        trigger="manual",
        now=now,
    )

    assert refreshed is not None
    assert refreshed["rtt_ms"]["median"] == 85.0


def test_candidate_exit_before_promotion_keeps_active(monkeypatch, tmp_path) -> None:
    config, active_pid, candidate_pid, alive = _setup_recovery(monkeypatch, tmp_path, _quality(180))
    results = []

    def candidate_exits(_url, **kw):
        alive.discard(candidate_pid)
        return _quality(180)

    monkeypatch.setattr(remote_access, "_candidate_average_snapshot", candidate_exits)
    monkeypatch.setattr(remote_access, "_finish_recovery", lambda **result: results.append(result))
    monkeypatch.setattr(runtime, "stop_pid", lambda pid, timeout=8: alive.discard(pid) is None)

    remote_access._run_route_optimization(config, "latency")

    state = json.loads(remote_access._state_path().read_text(encoding="utf-8"))
    assert remote_access._read_pid() == active_pid
    assert state["active"]["pid"] == active_pid
    assert state["candidate"] is None
    assert results[0]["result"] == "failed"


def test_active_exit_during_evaluation_promotes_stable_candidate(monkeypatch, tmp_path) -> None:
    config, active_pid, candidate_pid, alive = _setup_recovery(monkeypatch, tmp_path, _quality(220))
    results = []

    def active_exits(_url, **kw):
        alive.discard(active_pid)
        return _quality(220)

    monkeypatch.setattr(remote_access, "_candidate_average_snapshot", active_exits)
    monkeypatch.setattr(remote_access, "_finish_recovery", lambda **result: results.append(result))

    remote_access._run_route_optimization(config, "latency")

    state = json.loads(remote_access._state_path().read_text(encoding="utf-8"))
    assert remote_access._read_pid() == candidate_pid
    assert state["active"]["pid"] == candidate_pid
    assert state["draining"] is None
    assert results[0]["trigger"] == "availability"
    assert results[0]["result"] == "improved"


def test_failed_drain_remains_tracked_for_reconcile(monkeypatch, tmp_path) -> None:
    config, active_pid, candidate_pid, alive = _setup_recovery(monkeypatch, tmp_path, _quality(180))
    results = []
    monkeypatch.setattr(runtime, "stop_pid", lambda pid, timeout=8: False)
    monkeypatch.setattr(remote_access, "_finish_recovery", lambda **result: results.append(result))

    remote_access._run_route_optimization(config, "latency")

    state = json.loads(remote_access._state_path().read_text(encoding="utf-8"))
    assert state["active"]["pid"] == candidate_pid
    assert state["draining"]["pid"] == active_pid
    assert results[0]["result"] == "improved"

    def stop_on_reconcile(pid, timeout=8):
        alive.discard(pid)
        return True

    monkeypatch.setattr(runtime, "stop_pid", stop_on_reconcile)
    remote_access._reconcile_draining_connector()
    reconciled = json.loads(remote_access._state_path().read_text(encoding="utf-8"))
    assert reconciled["draining"] is None
    assert active_pid not in alive


@pytest.mark.parametrize('lock_open_error', [False, True])
def test_ra_tq_016_monitor_lifecycle_retries_failed_drain(monkeypatch, tmp_path, lock_open_error) -> None:
    """RA-TQ-016: Failed old-connector drains are retried during monitor lifecycle reconciliation."""

    config, active_pid, candidate_pid, alive = _setup_recovery(monkeypatch, tmp_path, _quality(180))
    state = json.loads(remote_access._state_path().read_text(encoding="utf-8"))
    state["active"] = remote_access._connector_record(
        candidate_pid,
        "http://127.0.0.1:29002",
        stdout_path=remote_access._candidate_cloudflared_stdout_path(),
        stderr_path=remote_access._candidate_cloudflared_stderr_path(),
    )
    state["draining"] = state["active"] | {
        "pid": active_pid,
        "metrics_url": "http://127.0.0.1:29001",
    }
    state["pid"] = candidate_pid
    if lock_open_error:
        # A dead candidate needs the shared lock. Draining can still proceed
        # under the existing process-local fallback if open() fails.
        remote_access._connector_lifecycle_lock_path().mkdir()
        state['candidate'] = {'pid': 333, 'metrics_url': 'http://127.0.0.1:29003'}
    runtime.write_json(remote_access._state_path(), state)
    remote_access._pid_path().write_text(str(candidate_pid), encoding="utf-8")
    attempts = iter([False, True])

    def stop_pid(pid, timeout=8):
        stopped = next(attempts)
        if stopped:
            alive.discard(pid)
        return stopped

    monkeypatch.setattr(runtime, "stop_pid", stop_pid)

    remote_access._reconcile_connector_lifecycle()
    assert remote_access._state_connector("draining")["pid"] == active_pid

    remote_access._reconcile_connector_lifecycle()
    assert remote_access._state_connector("draining") is None
    assert active_pid not in alive
    if lock_open_error:
        assert remote_access._state_connector('candidate') == state['candidate']


def test_monitor_lifecycle_preserves_pending_work_after_transient_error(
    monkeypatch,
    tmp_path,
) -> None:
    _setup_recovery(monkeypatch, tmp_path, _quality(180))
    calls = []
    monkeypatch.setattr(
        remote_access,
        "_reconcile_pending_tail_rollback",
        lambda: (_ for _ in ()).throw(OSError("transient state read")),
    )
    monkeypatch.setattr(remote_access, "_reconcile_draining_connector", lambda: calls.append("drain"))

    remote_access._reconcile_connector_lifecycle()

    assert calls == []


def test_ra_tq_008_restart_removes_orphan_candidate(monkeypatch, tmp_path) -> None:
    """RA-TQ-008: Restart removes an orphan candidate while retaining a healthy active Connector."""

    _, active_pid, candidate_pid, alive = _setup_recovery(monkeypatch, tmp_path, _quality(180))
    state = json.loads(remote_access._state_path().read_text(encoding="utf-8"))
    state["candidate"] = remote_access._connector_record(
        candidate_pid,
        "http://127.0.0.1:29002",
        stdout_path=remote_access._candidate_cloudflared_stdout_path(),
        stderr_path=remote_access._candidate_cloudflared_stderr_path(),
    )
    runtime.write_json(remote_access._state_path(), state)
    stopped = []

    def stop_pid(pid, timeout=8):
        stopped.append(pid)
        alive.discard(pid)
        return True

    monkeypatch.setattr(runtime, "stop_pid", stop_pid)
    monkeypatch.setattr(remote_access, "_set_recovery_state", lambda **changes: changes)

    remote_access._reconcile_orphan_candidate()

    reconciled = json.loads(remote_access._state_path().read_text(encoding="utf-8"))
    assert remote_access._read_pid() == active_pid
    assert reconciled["active"]["pid"] == active_pid
    assert reconciled["candidate"] is None
    assert stopped == [candidate_pid]


def test_ra_tq_017_restart_rolls_back_unverified_tail_candidate(monkeypatch, tmp_path) -> None:
    """RA-TQ-017: Restart rolls back a promoted tail route that was never verified."""

    config, previous_pid, unverified_pid, alive = _setup_recovery(monkeypatch, tmp_path, _quality(180))
    rollback_pid = 333
    state = json.loads(remote_access._state_path().read_text(encoding="utf-8"))
    state["active"] = remote_access._connector_record(
        unverified_pid,
        "http://127.0.0.1:29002",
        stdout_path=remote_access._candidate_cloudflared_stdout_path(),
        stderr_path=remote_access._candidate_cloudflared_stderr_path(),
        requested_protocol="http2",
    )
    state["candidate"] = None
    state["draining"] = None
    state["pending_tail_rollback"] = {
        "active_pid": unverified_pid,
        "previous_protocol": "quic",
    }
    state["pid"] = unverified_pid
    runtime.write_json(remote_access._state_path(), state)
    remote_access._pid_path().write_text(str(unverified_pid), encoding="utf-8")
    alive.discard(previous_pid)
    stopped = []
    results = []

    def spawn_background(args, pid_path, stdout_name, stderr_name, env=None, *, bind_process_home):
        assert env["TUNNEL_TRANSPORT_PROTOCOL"] == "quic"
        alive.add(rollback_pid)
        pid_path.write_text(str(rollback_pid), encoding="utf-8")
        return rollback_pid

    def stop_pid(pid, timeout=8):
        stopped.append(pid)
        alive.discard(pid)
        return True

    monkeypatch.setattr(runtime, "spawn_background", spawn_background)
    monkeypatch.setattr(runtime, "stop_pid", stop_pid)
    monkeypatch.setattr(
        remote_access,
        "_finish_reconciled_recovery",
        lambda result, **kwargs: results.append((result, kwargs)),
    )
    monkeypatch.setattr(remote_access, "_set_preferred_protocol", lambda protocol: None)

    remote_access._reconcile_pending_tail_rollback()

    reconciled = json.loads(remote_access._state_path().read_text(encoding="utf-8"))
    assert remote_access._read_pid() == rollback_pid
    assert reconciled["active"]["requested_protocol"] == "quic"
    assert reconciled["pending_tail_rollback"] is None
    assert reconciled["draining"] is None
    assert stopped == [unverified_pid]
    assert results == [("failed", {"result_protocol": "quic"})]


def test_ra_tq_019_live_tail_recovery_owns_pending_rollback(monkeypatch, tmp_path) -> None:
    """RA-TQ-019: Live tail recovery retains ownership of its pending rollback marker."""

    _, previous_pid, candidate_pid, _alive = _setup_recovery(monkeypatch, tmp_path, _quality(180))
    state = json.loads(remote_access._state_path().read_text(encoding="utf-8"))
    state["active"] = remote_access._connector_record(
        candidate_pid,
        "http://127.0.0.1:29002",
        stdout_path=remote_access._candidate_cloudflared_stdout_path(),
        stderr_path=remote_access._candidate_cloudflared_stderr_path(),
        requested_protocol="http2",
    )
    state["draining"] = None
    state["pending_tail_rollback"] = {
        "active_pid": candidate_pid,
        "previous_protocol": "quic",
    }
    state["pid"] = candidate_pid
    runtime.write_json(remote_access._state_path(), state)
    remote_access._pid_path().write_text(str(candidate_pid), encoding="utf-8")
    calls = []
    with remote_access._RECOVERY_LOCK:
        remote_access._RECOVERY_THREAD = object()
    monkeypatch.setattr(
        remote_access,
        "_start_rollback_replacement",
        lambda pending: calls.append(pending) or True,
    )

    try:
        remote_access._reconcile_pending_tail_rollback()
    finally:
        with remote_access._RECOVERY_LOCK:
            remote_access._RECOVERY_THREAD = None

    current = json.loads(remote_access._state_path().read_text(encoding="utf-8"))
    assert current["active"]["pid"] == candidate_pid
    assert current["pending_tail_rollback"]["active_pid"] == candidate_pid
    assert previous_pid != candidate_pid
    assert calls == []


def test_ra_tq_023_status_preserves_rollback_after_promoted_process_exit(
    monkeypatch,
    tmp_path,
) -> None:
    """RA-TQ-023: Status cleanup preserves rollback after a promoted process exits."""

    config, _previous_pid, promoted_pid, alive = _setup_recovery(
        monkeypatch,
        tmp_path,
        _quality(180),
    )
    state = json.loads(remote_access._state_path().read_text(encoding="utf-8"))
    state["active"] = remote_access._connector_record(
        promoted_pid,
        "http://127.0.0.1:29002",
        stdout_path=remote_access._candidate_cloudflared_stdout_path(),
        stderr_path=remote_access._candidate_cloudflared_stderr_path(),
        requested_protocol="http2",
    )
    state["candidate"] = None
    state["draining"] = None
    state["pending_tail_rollback"] = {
        "active_pid": promoted_pid,
        "previous_protocol": "quic",
    }
    state["pid"] = promoted_pid
    runtime.write_json(remote_access._state_path(), state)
    remote_access._pid_path().write_text(str(promoted_pid), encoding="utf-8")
    alive.discard(promoted_pid)
    rollback_attempts = []
    monkeypatch.setattr(
        remote_access,
        "_start_rollback_replacement",
        lambda pending: rollback_attempts.append(pending) or False,
    )

    current = remote_access.status(config)
    remote_access._reconcile_pending_tail_rollback()

    preserved = json.loads(remote_access._state_path().read_text(encoding="utf-8"))
    assert current["running"] is False
    assert current["pid"] is None
    assert preserved["active"]["pid"] == promoted_pid
    assert preserved["pending_tail_rollback"] == {
        "active_pid": promoted_pid,
        "previous_protocol": "quic",
    }
    assert rollback_attempts == [preserved["pending_tail_rollback"]]


@pytest.mark.parametrize('loser_state', ['cloudflared', 'unknown'])
def test_status_after_winner_exit_preserves_tracked_drain(monkeypatch, tmp_path, loser_state):
    config, winner, loser, alive = _setup_recovery(monkeypatch, tmp_path, _quality(180))
    state = remote_access._read_state()
    state['draining'] = {'pid': loser, 'metrics_url': 'http://127.0.0.1:29002'}
    runtime.write_json(remote_access._state_path(), state)
    alive.remove(winner)
    pid_state = remote_access._cloudflared_pid_state
    monkeypatch.setattr(remote_access, '_cloudflared_pid_state',
                        lambda pid: loser_state if pid == loser else pid_state(pid))

    assert remote_access.status(config)['running'] is False
    assert remote_access._read_pid() is None
    assert remote_access._state_connector('draining') == state['draining']
    with remote_access._RECOVERY_LOCK:
        assert remote_access._connector_lane_reserved_locked()
    assert not remote_access._connector_can_start_in_monitor(config)

    alive.remove(loser)
    monkeypatch.setattr(remote_access, '_cloudflared_pid_state', pid_state)
    remote_access._reconcile_connector_lifecycle()
    assert remote_access._state_connector('draining') is None
    assert remote_access._connector_can_start_in_monitor(config)


@pytest.mark.parametrize('evidence', ['later_pid', 'later_boot', 'timeout'])
def test_unidentifiable_drain_releases_exited_connector_lane(monkeypatch, tmp_path, evidence):
    config, winner, loser, alive = _setup_recovery(monkeypatch, tmp_path, _quality(180))
    now = time.time()
    state = remote_access._read_state()
    state['draining'] = {'pid': loser, 'started_at': (now - 900 if evidence != 'later_boot' else
                                                    remote_access.tunnel_quality.utc_timestamp(now - 900)),
                         'metrics_url': 'http://127.0.0.1:29002'}
    runtime.write_json(remote_access._state_path(), state)
    alive.remove(winner)
    command = runtime.get_process_command
    monkeypatch.setattr(runtime, 'get_process_command', lambda pid: '' if pid == loser else command(pid))
    monkeypatch.setattr(runtime, 'process_create_time', lambda pid: now - 800 if evidence == 'later_pid' else None)
    monkeypatch.setattr(remote_access.psutil, 'boot_time', lambda: now - (800 if evidence == 'later_boot' else 1800))
    clock = [now]
    monkeypatch.setattr(remote_access, '_wall_clock_now', lambda: clock[0])
    signalled = []
    monkeypatch.setattr(runtime, 'stop_pid', lambda pid, **kw: signalled.append(pid))

    assert not remote_access.status(config)['running']
    assert not remote_access._connector_can_start_in_monitor(config)
    remote_access._reconcile_connector_lifecycle()
    if evidence == 'timeout':
        assert remote_access._state_connector('draining')['pid'] == loser
        clock[0] += 599
        remote_access._reconcile_connector_lifecycle()
        assert not remote_access._connector_can_start_in_monitor(config)
        clock[0] += 1
        remote_access._reconcile_connector_lifecycle()
    assert remote_access._state_connector('draining') is None
    assert remote_access._connector_can_start_in_monitor(config)
    assert not signalled


@pytest.mark.parametrize('active_alive', [True, False])
def test_real_drain_is_not_forgotten_to_force_restart(monkeypatch, tmp_path, active_alive):
    config, winner, loser, alive = _setup_recovery(monkeypatch, tmp_path, _quality(180))
    now = time.time()
    state = remote_access._read_state()
    state['draining'] = {'pid': loser, 'started_at': now - 900, 'metrics_url': 'http://127.0.0.1:29002'}
    runtime.write_json(remote_access._state_path(), state)
    command = runtime.get_process_command
    if active_alive:
        monkeypatch.setattr(runtime, 'get_process_command', lambda pid: '' if pid == loser else command(pid))
    else:
        alive.remove(winner)
    monkeypatch.setattr(runtime, 'process_create_time', lambda pid: now - 901)
    monkeypatch.setattr(remote_access.psutil, 'boot_time', lambda: now - 1800)
    clock = [now]
    monkeypatch.setattr(remote_access, '_wall_clock_now', lambda: clock[0])
    attempts = []
    monkeypatch.setattr(runtime, 'stop_pid', lambda pid, **kw: attempts.append(pid) or False)

    remote_access._reconcile_connector_lifecycle()
    clock[0] += 601
    remote_access._reconcile_connector_lifecycle()
    assert remote_access._state_connector('draining')['pid'] == loser
    assert not remote_access._connector_can_start_in_monitor(config)
    assert attempts == ([] if active_alive else [loser, loser])


def test_ra_tq_024_pinned_protocol_rejects_stale_tail_evidence(
    monkeypatch,
    tmp_path,
) -> None:
    """RA-TQ-024: Pinned transport rejects stale comparison evidence from another protocol."""

    config, active_pid, _candidate_pid, _alive = _setup_recovery(
        monkeypatch,
        tmp_path,
        _quality(180),
    )
    config.remote_access.vibe_cloud.transport_protocol = "http2"
    config.save()
    remote_access._write_state(
        active_pid,
        config,
        "/usr/local/bin/cloudflared",
        "http://127.0.0.1:29001",
        requested_protocol="http2",
    )
    now = time.time()
    stale = {
        **_quality(80),
        "protocol": "quic",
        "sampled_at": remote_access.tunnel_quality.utc_timestamp(now),
        "request_path": _request_path(202, 900, 1840, slow_rate=0.08),
    }
    current = {
        "transport_protocol": "http2",
        "tunnel_quality": stale,
    }

    assert (
        remote_access._fresh_active_comparison_snapshot(
            current,
            trigger="tail_latency",
            now=now,
        )
        is None
    )
    with pytest.raises(RuntimeError, match="request_path_comparison_unavailable"):
        remote_access._run_tail_protocol_recovery(
            config,
            "/usr/local/bin/cloudflared",
            stale,
        )


@pytest.mark.parametrize('case', ['later_pid', 'pid_file_after_reboot', 'pid_file_timeout', 'timeout', 'owned_pin'])
def test_unidentifiable_orphan_candidate_reconciliation(monkeypatch, tmp_path, case):
    from vibe.connection_settings import journal

    config, winner, candidate, alive = _setup_recovery(monkeypatch, tmp_path, _quality(180))
    now = time.time()
    pid_file = remote_access._candidate_pid_path()
    pid_file.write_text(str(candidate), encoding='utf-8')
    os.utime(pid_file, (now - 900, now - 900))
    if case not in {'pid_file_after_reboot', 'pid_file_timeout'}:
        record = {'pid': candidate, 'started_at': now - 900, 'metrics_url': 'http://127.0.0.1:29002'}
        if case == 'owned_pin':
            record['pin_attempt'] = 'owned-pin'
        remote_access._replace_state_connector('candidate', record)
    alive.remove(winner)
    command = runtime.get_process_command
    monkeypatch.setattr(runtime, 'get_process_command', lambda pid: '' if pid == candidate else command(pid))
    birth = {'later_pid': now - 800, 'pid_file_timeout': now - 1000}.get(case)
    monkeypatch.setattr(runtime, 'process_create_time', lambda pid: birth)
    monkeypatch.setattr(remote_access.psutil, 'boot_time', lambda: now - (800 if case == 'pid_file_after_reboot' else 1800))
    clock = [now]
    monkeypatch.setattr(remote_access, '_wall_clock_now', lambda: clock[0])
    monkeypatch.setattr(journal, 'owns_pin_replica', lambda *args: True)
    signals = []
    monkeypatch.setattr(runtime, 'stop_pid', lambda pid, **kw: signals.append(pid))

    assert not remote_access.status(config)['running']
    assert not remote_access._connector_can_start_in_monitor(config)
    if case in {'timeout', 'pid_file_timeout'}:
        assert remote_access._reconcile_orphan_candidate_when_free() is False
        if case == 'pid_file_timeout':
            record = remote_access._state_connector('candidate')
            assert record['pid'] == candidate and 'metrics_url' not in record
            assert not remote_access.status(config)['running']
        clock[0] += 599
        assert remote_access._reconcile_orphan_candidate_when_free() is False
        assert pid_file.exists()
        assert not remote_access._connector_can_start_in_monitor(config)
        clock[0] += 1
    assert remote_access._reconcile_orphan_candidate_when_free() is True
    if case == 'owned_pin':
        assert remote_access._state_connector('candidate')['pin_attempt'] == 'owned-pin'
        assert pid_file.exists()
        assert not remote_access._connector_can_start_in_monitor(config)
    else:
        assert remote_access._state_connector('candidate') is None
        assert not pid_file.exists()
        assert remote_access._connector_can_start_in_monitor(config)
    assert candidate in alive
    assert not signals


def test_restart_removes_candidate_recorded_only_in_pid_file(monkeypatch, tmp_path) -> None:
    _, active_pid, candidate_pid, alive = _setup_recovery(monkeypatch, tmp_path, _quality(180))
    remote_access._candidate_pid_path().write_text(str(candidate_pid), encoding="utf-8")
    stopped = []

    def stop_pid(pid, timeout=8):
        stopped.append(pid)
        alive.discard(pid)
        return True

    monkeypatch.setattr(runtime, "stop_pid", stop_pid)
    monkeypatch.setattr(remote_access, "_set_recovery_state", lambda **changes: changes)

    remote_access._reconcile_orphan_candidate()

    reconciled = json.loads(remote_access._state_path().read_text(encoding="utf-8"))
    assert remote_access._read_pid() == active_pid
    assert reconciled["active"]["pid"] == active_pid
    assert reconciled["candidate"] is None
    assert not remote_access._candidate_pid_path().exists()
    assert stopped == [candidate_pid]


def test_restart_clears_candidate_pid_when_it_is_already_active(monkeypatch, tmp_path) -> None:
    _, active_pid, _, alive = _setup_recovery(monkeypatch, tmp_path, _quality(180))
    remote_access._pid_path().write_text("999", encoding="utf-8")
    remote_access._candidate_pid_path().write_text(str(active_pid), encoding="utf-8")
    stopped = []
    recovery_results = []
    monkeypatch.setattr(runtime, "stop_pid", lambda pid, timeout=8: stopped.append(pid) or True)
    monkeypatch.setattr(remote_access, "_finish_reconciled_recovery", lambda result: recovery_results.append(result))

    remote_access._reconcile_orphan_candidate()

    assert active_pid in alive
    assert stopped == []
    assert remote_access._read_pid() == active_pid
    assert not remote_access._candidate_pid_path().exists()
    assert recovery_results == ["improved"]


def test_failed_candidate_with_unknown_identity_remains_tracked(monkeypatch, tmp_path) -> None:
    config, active_pid, candidate_pid, _ = _setup_recovery(monkeypatch, tmp_path, _quality(220))
    results = []
    monkeypatch.setattr(
        runtime,
        "get_process_command",
        lambda pid: "/usr/local/bin/cloudflared tunnel run" if pid == active_pid else None,
    )
    monkeypatch.setattr(remote_access, "_finish_recovery", lambda **result: results.append(result))

    remote_access._run_route_optimization(config, "latency")

    state = json.loads(remote_access._state_path().read_text(encoding="utf-8"))
    assert state['draining']['pid'] == candidate_pid
    assert state['candidate'] is None and not remote_access._candidate_pid_path().exists()
    assert results[0]["result"] == "no_improvement"
    assert remote_access._reserve_recovery(object(), manual=False, emergency=False, now=time.time()) == "remote_access_busy"


def test_startup_resets_inflight_recovery_without_connector(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    with remote_access._RECOVERY_LOCK:
        remote_access._RECOVERY_STATE.clear()
        remote_access._RECOVERY_STATE.update(
            {
                **remote_access.tunnel_quality.empty_recovery(),
                "state": "evaluating",
                "last_trigger": "errors",
            }
        )
    monkeypatch.setattr(remote_access, "_report_runtime_status_async", lambda *args, **kwargs: None)

    remote_access._normalize_orphaned_recovery_state()

    recovery = remote_access._recovery_payload()
    assert recovery["state"] == "cooldown"
    assert recovery["last_result"] == "failed"
    assert recovery["last_trigger"] == "errors"
    assert recovery["next_attempt_at"] is not None


def test_recovery_completion_restarts_healthy_reset_window(monkeypatch) -> None:
    evaluator = remote_access.tunnel_quality.QualityEvaluator()
    for index in range(120):
        evaluator.update(
            remote_access.tunnel_quality.MetricsSample(
                sampled_at=100 + index * 15,
                ready=True,
                ha_connections=4,
                edge_locations=("sin01", "sin02"),
                smoothed_rtt_ms=(70, 75, 80, 85),
                request_errors_total=0,
                packet_loss_total=0,
                closed_connections_total=0,
            )
        )
    monkeypatch.setattr(remote_access, "_QUALITY_EVALUATOR", evaluator)
    monkeypatch.setattr(remote_access, "_set_recovery_state", lambda **changes: changes)
    monkeypatch.setattr(remote_access, "_report_runtime_status_async", lambda *args, **kwargs: None)

    remote_access._finish_recovery(
        trigger="manual",
        result="no_improvement",
        previous_median=77.5,
        result_median=77.5,
    )

    assert evaluator.healthy_samples == 0


def test_reconciled_recovery_uses_only_contract_trigger_values(monkeypatch) -> None:
    captured = []
    with remote_access._RECOVERY_LOCK:
        remote_access._RECOVERY_STATE.clear()
        remote_access._RECOVERY_STATE.update(remote_access.tunnel_quality.empty_recovery())
    monkeypatch.setattr(remote_access, "_finish_recovery", lambda **result: captured.append(result))

    remote_access._finish_reconciled_recovery("failed")

    assert captured[0]["trigger"] is None


def test_ra_tq_009_restart_promotes_ready_candidate(monkeypatch, tmp_path) -> None:
    """RA-TQ-009: Restart promotes a ready candidate when the previous active Connector is gone."""

    _, active_pid, candidate_pid, alive = _setup_recovery(monkeypatch, tmp_path, _quality(180))
    state = json.loads(remote_access._state_path().read_text(encoding="utf-8"))
    state["candidate"] = remote_access._connector_record(
        candidate_pid,
        "http://127.0.0.1:29002",
        stdout_path=remote_access._candidate_cloudflared_stdout_path(),
        stderr_path=remote_access._candidate_cloudflared_stderr_path(),
    )
    runtime.write_json(remote_access._state_path(), state)
    alive.discard(active_pid)

    class ReadyResponse:
        ok = True

    monkeypatch.setattr(remote_access.tunnel_quality, "local_get", lambda *args, **kwargs: ReadyResponse())
    monkeypatch.setattr(remote_access, "_set_recovery_state", lambda **changes: changes)

    remote_access._reconcile_orphan_candidate()

    reconciled = json.loads(remote_access._state_path().read_text(encoding="utf-8"))
    assert remote_access._read_pid() == candidate_pid
    assert reconciled["active"]["pid"] == candidate_pid
    assert reconciled["candidate"] is None


def _setup_exiting_connector(monkeypatch, tmp_path) -> tuple[V2Config, Path]:
    """A real connector process that exits about half a second after start while the network is down."""

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    network_up = tmp_path / "network-up"
    binary = tmp_path / "bin" / "cloudflared"
    binary.parent.mkdir()
    binary.write_text(
        "#!/bin/sh\n"
        f'if [ -e "{network_up}" ]; then while :; do sleep 0.2; done; fi\n'
        'echo "failed to dial to edge: lookup region1.v2.argotunnel.com: no such host" >&2\n'
        "sleep 0.5\n"
        "exit 1\n",
        encoding="utf-8",
    )
    binary.chmod(0o755)
    config = _config()
    config.remote_access.vibe_cloud.tunnel_token = "tunnel-token"
    config.remote_access.vibe_cloud.cloudflared_path = str(binary)
    config.save()
    monkeypatch.setattr(remote_access, "_PREFERRED_PROTOCOL", None)
    monkeypatch.setattr(remote_access, "_PREFERRED_PROTOCOL_RECORD", None)
    monkeypatch.setattr(remote_access, "_version", lambda path: "cloudflared version test")
    monkeypatch.setattr(remote_access, "_report_runtime_status_async", lambda *args, **kwargs: None)

    def process_command(pid: int) -> str | None:
        # The macOS fallback runs setuid ``ps``, which a sandboxed test cannot exec.
        try:
            cmdline = psutil.Process(pid).cmdline()
        except psutil.Error as exc:
            print(f"pid={pid} cmdline error: {exc!r}")
            return None
        print(f"pid={pid} cmdline={cmdline!r}")
        return " ".join(cmdline) or None

    monkeypatch.setattr(runtime, "get_process_command", process_command)
    return config, network_up


def _wait_connector_exit(timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while remote_access._cloudflared_pid_state(remote_access._read_pid()) not in {"dead", "other"}:
        assert time.monotonic() < deadline, "connector did not exit"
        time.sleep(0.05)


def test_ra_tq_034_connector_exited_before_network_is_restarted_with_backoff(monkeypatch, tmp_path) -> None:
    """RA-TQ-034: A requested Connector that exits on its own restarts with backoff; a stopped or disabled one stays down."""

    config, network_up = _setup_exiting_connector(monkeypatch, tmp_path)
    schedule = remote_access._ConnectorRestartSchedule()
    try:
        # UI start after a reboot: the network is down, so the connector exits within a second.
        remote_access.start()
        _wait_connector_exit()

        remote_access._restart_exited_connector(config, schedule, 1000.0)
        assert not remote_access._is_cloudflared_pid(remote_access._read_pid())
        remote_access._restart_exited_connector(config, schedule, 1000.0 + remote_access.QUALITY_SAMPLE_SECONDS)
        assert schedule.delay_seconds == 2 * remote_access.QUALITY_SAMPLE_SECONDS
        _wait_connector_exit()

        network_up.touch()
        now = 1100.0
        remote_access._restart_exited_connector(config, schedule, now)
        remote_access._restart_exited_connector(config, schedule, now + schedule.delay_seconds - 1)
        assert not remote_access._is_cloudflared_pid(remote_access._read_pid())
        remote_access._restart_exited_connector(config, schedule, now + schedule.delay_seconds)

        pid = remote_access._read_pid()
        time.sleep(1.0)  # longer than the offline connector lives
        assert remote_access._is_cloudflared_pid(pid)
        remote_access._restart_exited_connector(config, schedule, now + 1000)
        assert remote_access._read_pid() == pid
        assert schedule.due_at is None
    finally:
        remote_access.stop()


@pytest.mark.parametrize("withdrawal", ["user_stop", "remote_access_disabled"])
def test_ra_tq_034_withdrawn_connector_request_is_not_restarted(monkeypatch, tmp_path, withdrawal) -> None:
    config, network_up = _setup_exiting_connector(monkeypatch, tmp_path)
    schedule = remote_access._ConnectorRestartSchedule()
    real_start = remote_access._start
    started = []
    try:
        remote_access.start()
        _wait_connector_exit()
        network_up.touch()
        if withdrawal == "user_stop":
            remote_access.stop()
        else:
            config.remote_access.vibe_cloud.enabled = False
            config.save()

        def record_start(loaded, *, record_request, install_failure=None):
            started.append(record_request)
            return real_start(loaded, record_request=record_request, install_failure=install_failure)

        monkeypatch.setattr(remote_access, "_start", record_start)
        for now in (1000.0, 2000.0, 3000.0):
            remote_access._restart_exited_connector(config, schedule, now)

        assert started == []
        assert not remote_access._is_cloudflared_pid(remote_access._read_pid())
    finally:
        remote_access.stop()


def test_ra_tq_034_restart_takes_recovery_lock_before_connector_lock(monkeypatch, tmp_path) -> None:
    config, network_up = _setup_exiting_connector(monkeypatch, tmp_path)
    schedule = remote_access._ConnectorRestartSchedule()
    recovery_holds_its_lock = threading.Event()
    connector_lock_acquired = []

    def reserve_recovery() -> None:
        # The order route recovery and settings use: _RECOVERY_LOCK, then _CONNECTOR_LOCK.
        with remote_access._RECOVERY_LOCK:
            recovery_holds_its_lock.set()
            acquired = remote_access._CONNECTOR_LOCK.acquire(timeout=5)
            connector_lock_acquired.append(acquired)
            if acquired:
                remote_access._CONNECTOR_LOCK.release()

    recovery = threading.Thread(target=reserve_recovery)
    real_read_pid = remote_access._read_pid

    def read_pid_while_recovery_reserves():
        # Recovery reserves the lane right after the restart takes the connector lock.
        if remote_access._CONNECTOR_LOCK._is_owned() and not recovery_holds_its_lock.is_set():
            recovery.start()
            recovery_holds_its_lock.wait(5)
        return real_read_pid()

    try:
        remote_access.start()
        _wait_connector_exit()
        network_up.touch()
        remote_access._restart_exited_connector(config, schedule, 1000.0)
        monkeypatch.setattr(remote_access, "_read_pid", read_pid_while_recovery_reserves)

        remote_access._restart_exited_connector(config, schedule, 1000.0 + schedule.delay_seconds)
        recovery.join(10)

        assert connector_lock_acquired == [True]
    finally:
        monkeypatch.setattr(remote_access, "_read_pid", real_read_pid)
        remote_access.stop()


class _StopMonitor(Exception):
    pass


@pytest.mark.parametrize('dead_candidate', [False, True])
def test_ra_tq_034_restart_tick_does_not_evaluate_the_exited_connector(monkeypatch, tmp_path, dead_candidate) -> None:
    _, network_up = _setup_exiting_connector(monkeypatch, tmp_path)
    interval = remote_access.QUALITY_SAMPLE_SECONDS
    clock = {"now": 1000.0}

    def sleep(seconds: float) -> None:
        if seconds < interval:
            # The connector is a real process: keep its post-spawn settle real too.
            time.sleep(seconds)
            return
        clock["now"] += seconds
        if clock["now"] >= 1000.0 + 2 * interval:
            raise _StopMonitor  # end of the second tick

    monkeypatch.setattr(
        remote_access,
        "time",
        type("Clock", (), {"monotonic": staticmethod(lambda: clock["now"]), "sleep": staticmethod(sleep), "time": staticmethod(time.time)}),
    )
    monkeypatch.setattr(remote_access, "_public_health_url", lambda loaded: None)
    def unexpected_evaluation(*args, **kwargs):
        pytest.fail("dead-process supervision must not evaluate or optimize a live route")

    monkeypatch.setattr(remote_access._QUALITY_EVALUATOR, "recovery_trigger", unexpected_evaluation)
    monkeypatch.setattr(remote_access, "optimize_route", unexpected_evaluation)
    try:
        remote_access.start()
        _wait_connector_exit()
        if dead_candidate:
            # Cleanup missed the lifecycle lock after the candidate exited.
            child = subprocess.Popen([sys.executable, '-c', 'pass'])
            child.wait(timeout=5)
            remote_access._candidate_pid_path().write_text(str(child.pid), encoding='utf-8')
            remote_access._replace_state_connector('candidate', {'pid': child.pid, 'metrics_url': 'http://127.0.0.1:29002'})
        network_up.touch()
        remote_access._quality_state_path().parent.mkdir(parents=True, exist_ok=True)

        # Observe the actual reads: a diagnostic re-read can already see a different cmdline.
        classify = remote_access._cloudflared_pid_state

        def observed_state(pid):
            state = classify(pid)
            print(f"pid={pid} pid_state={state}")
            return state

        real_start = remote_access._start
        restarts = []

        def record_restart(*args, **kwargs):
            result = real_start(*args, **kwargs)
            restarts.append((clock['now'], result.get("ok"), result.get("started"), result.get("error")))
            return result

        monkeypatch.setattr(remote_access, "_cloudflared_pid_state", observed_state)
        monkeypatch.setattr(remote_access, "_start", record_restart)
        # Tick 1 sees the exit and schedules the restart; tick 2 restarts.
        with pytest.raises(_StopMonitor):
            remote_access._quality_monitor_loop(interval, remote_access._quality_state_path())

        assert restarts == [(1000.0 + interval, True, True, None)]
        assert remote_access._is_cloudflared_pid(remote_access._read_pid())
        assert remote_access._state_connector('candidate') is None
        assert not remote_access._candidate_pid_path().exists()
    finally:
        remote_access.stop()


def test_ra_tq_034_failed_config_read_during_restart_keeps_the_request(monkeypatch, tmp_path) -> None:
    config, network_up = _setup_exiting_connector(monkeypatch, tmp_path)
    schedule = remote_access._ConnectorRestartSchedule()
    real_load = remote_access.V2Config.load
    reads_under_lock = []

    def load_failing_once_under_connector_lock(*args, **kwargs):
        if remote_access._CONNECTOR_LOCK._is_owned():
            reads_under_lock.append(True)
            # The restart's _start() reads the config twice under the lock;
            # the second read, after its fallback read, fails once.
            if len(reads_under_lock) == 2:
                raise OSError("transient config read failure")
        return real_load(*args, **kwargs)

    try:
        remote_access.start()
        _wait_connector_exit()
        network_up.touch()
        monkeypatch.setattr(remote_access.V2Config, "load", load_failing_once_under_connector_lock)
        remote_access._restart_exited_connector(config, schedule, 1000.0)
        remote_access._restart_exited_connector(config, schedule, 1000.0 + schedule.delay_seconds)
        assert len(reads_under_lock) == 2
        assert remote_access._connector_requested_path().exists()

        now = 2000.0
        remote_access._restart_exited_connector(config, schedule, now)
        remote_access._restart_exited_connector(config, schedule, now + schedule.delay_seconds)
        assert remote_access._is_cloudflared_pid(remote_access._read_pid())
    finally:
        monkeypatch.setattr(remote_access.V2Config, "load", real_load)
        remote_access.stop()


def test_ra_tq_034_stop_still_stops_when_the_request_cannot_be_withdrawn(monkeypatch, tmp_path) -> None:
    config, network_up = _setup_exiting_connector(monkeypatch, tmp_path)
    network_up.touch()
    request = remote_access._connector_requested_path()
    try:
        remote_access.start()
        pid = remote_access._read_pid()
        assert remote_access._is_cloudflared_pid(pid)
        request.unlink()
        request.mkdir()  # a corrupted request that unlink() cannot remove

        result = remote_access.stop()

        assert result["ok"] is False
        assert result["error"] == "remote_access_request_withdraw_failed"
        assert not remote_access._is_cloudflared_pid(pid)
        # What stop could not remove is no request, so the monitor keeps it down.
        schedule = remote_access._ConnectorRestartSchedule()
        for now in (1000.0, 2000.0, 3000.0):
            assert remote_access._restart_exited_connector(config, schedule, now) is False
    finally:
        if request.is_dir():
            request.rmdir()
        remote_access.stop()


_LIFECYCLE_CHILD = """
import json, sys
from pathlib import Path

from tests import process_reaper
from tests.fixtures.control_files import publish

process_reaper.record_spawns(Path(sys.argv[3]))

import psutil

from vibe import remote_access, runtime

runtime.get_process_command = lambda pid: (" ".join(psutil.Process(pid).cmdline()) or None) if psutil.pid_exists(pid) else None
remote_access._version = lambda path: "cloudflared version test"
remote_access._report_runtime_status_async = lambda *args, **kwargs: None

action, report = sys.argv[1], Path(sys.argv[2])
if action == "hold":
    with remote_access._connector_lifecycle():
        publish(report, "held")
        sys.stdin.read()  # held until the test kills this process
    sys.exit(0)
try:
    with remote_access._connector_lifecycle(timeout=0):
        probe = "free"
except remote_access._ConnectorLifecycleBusy:
    probe = "busy"
publish(report.with_suffix(".probe"), probe)
result = {"stop": remote_access.stop, "start": remote_access.start,
          "restore": remote_access.restore_connector, "shutdown": remote_access.stop_connector}[action]()
publish(report, json.dumps({"ok": result.get("ok"), "error": result.get("error")}))
"""


def _lifecycle_child(tmp_path: Path, action: str, name: str) -> tuple[subprocess.Popen, Path]:
    report = tmp_path / f"{name}.json"
    process = subprocess.Popen(
        [sys.executable, "-c", _LIFECYCLE_CHILD, action, str(report), str(process_reaper.helper_spawn_record(tmp_path))],
        cwd=str(Path(remote_access.__file__).resolve().parents[1]),
        env={**os.environ, "AVIBE_HOME": str(tmp_path)},
        stdin=subprocess.PIPE,
    )
    return process, report


def _live_connectors(binary: Path) -> list[int]:
    live = []
    for process in psutil.process_iter(["pid", "cmdline", "status"]):
        cmdline = process.info.get("cmdline") or []
        if str(binary) in cmdline and process.info.get("status") != psutil.STATUS_ZOMBIE:
            live.append(process.info["pid"])
    return live


@pytest.mark.parametrize("actions", [("restore", "restore"), ("shutdown", "shutdown"), ("restore", "stop")])
def test_processes_serialize_upgrade_restore_and_shutdown(monkeypatch, tmp_path, actions):
    config, network_up = _setup_exiting_connector(monkeypatch, tmp_path)
    binary = Path(config.remote_access.vibe_cloud.cloudflared_path)
    network_up.touch()
    children = []
    try:
        if actions[0] == "shutdown":
            assert remote_access.restore_connector()["started"]
        with remote_access._connector_lifecycle():
            for i, action in enumerate(actions):
                children.append(_lifecycle_child(tmp_path, action, f"worker-{i}"))
            for process, report in children:
                assert wait_for_file(report.with_suffix(".probe"), poll=process.poll) == "busy"
                assert process.poll() is None and not report.exists()
        for process, report in children:
            assert process.wait(timeout=60) == 0
            assert json.loads(report.read_text(encoding="utf-8"))["ok"]
        assert remote_access._intent_marker().is_file()
        assert remote_access._connector_requested_path().is_file() == ("stop" not in actions)
        if actions == ("restore", "restore"):
            assert _live_connectors(binary) == [remote_access._read_pid()]
        else:
            assert not _live_connectors(binary)
    finally:
        for process, _ in children:
            if process.poll() is None:
                process.kill()
                process.wait()
        remote_access.stop()


@pytest.mark.parametrize("children", [("stop",), ("stop", "start")])
def test_ra_tq_034_cross_process_stop_and_start_serialize_with_the_restart(monkeypatch, tmp_path, children) -> None:
    config, network_up = _setup_exiting_connector(monkeypatch, tmp_path)
    binary = Path(config.remote_access.vibe_cloud.cloudflared_path)
    schedule = remote_access._ConnectorRestartSchedule()
    real_start = remote_access._start
    launched = []

    def start_while_other_processes_wait(loaded, *, record_request, install_failure=None):
        # The restart holds the lifecycle lock here, after its request check and
        # before its spawn: the round-8 ordering would have the stop read the
        # exited pid now. Each child finds the lock busy and must wait for it.
        for name in children:
            launched.append(_lifecycle_child(tmp_path, name, name))
        for process, report in launched:
            assert wait_for_file(report.with_suffix(".probe"), poll=process.poll) == "busy"
        return real_start(loaded, record_request=record_request, install_failure=install_failure)

    try:
        remote_access.start()
        _wait_connector_exit()
        network_up.touch()
        monkeypatch.setattr(remote_access, "_start", start_while_other_processes_wait)
        remote_access._restart_exited_connector(config, schedule, 1000.0)
        remote_access._restart_exited_connector(config, schedule, 1000.0 + schedule.delay_seconds)
        monkeypatch.setattr(remote_access, "_start", real_start)
        for process, report in launched:
            assert process.wait(timeout=60) == 0
            assert json.loads(report.read_text(encoding="utf-8"))["ok"] is True

        live = _live_connectors(binary)
        if remote_access._connector_requested_path().exists():
            # A start won the last word: exactly the recorded connector serves.
            assert live == [remote_access._read_pid()]
        else:
            # The stop won the last word: nothing serves, and the monitor keeps it down.
            assert live == []
            remote_access._restart_exited_connector(config, schedule, 5000.0)
            remote_access._restart_exited_connector(config, schedule, 9000.0)
            assert _live_connectors(binary) == []
    finally:
        for process, _report in launched:
            if process.poll() is None:
                process.kill()
                process.wait()
        monkeypatch.setattr(remote_access, "_start", real_start)
        remote_access.stop()


def test_ra_tq_034_lifecycle_lock_frees_when_its_holder_dies_and_status_never_waits(monkeypatch, tmp_path) -> None:
    _setup_exiting_connector(monkeypatch, tmp_path)
    holder, report = _lifecycle_child(tmp_path, "hold", "holder")
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    try:
        assert wait_for_file(report, poll=holder.poll) == "held"
        remote_access._pid_path().parent.mkdir(parents=True, exist_ok=True)
        remote_access._pid_path().write_text(str(dead.pid), encoding="utf-8")
        with pytest.raises(remote_access._ConnectorLifecycleBusy):
            with remote_access._connector_lifecycle(timeout=0):
                pass

        started_at = time.monotonic()
        result = remote_access.status()
        assert time.monotonic() - started_at < remote_access.CONNECTOR_LIFECYCLE_WAIT_SECONDS / 3
        assert result["running"] is False
        # The holder owns the records, so status() left them for it.
        assert remote_access._read_pid() == dead.pid

        holder.kill()
        holder.wait()
        with remote_access._connector_lifecycle(timeout=0):
            pass
        remote_access.status()
        assert remote_access._read_pid() is None
    finally:
        if holder.poll() is None:
            holder.kill()
            holder.wait()


def test_ra_tq_034_missing_cloudflared_downloads_outside_the_lifecycle_lock(monkeypatch, tmp_path) -> None:
    config, _ = _setup_exiting_connector(monkeypatch, tmp_path)
    config.remote_access.vibe_cloud.cloudflared_path = ""
    config.save()
    monkeypatch.setattr(remote_access, "_cloudflared_pin_needed", lambda loaded=None: True)
    monkeypatch.setattr(remote_access, "_resolve_binary", lambda loaded=None: None)
    downloads = []

    def install_cloudflared():
        # Another thread can take the lock only if this download does not hold it.
        free = []

        def probe():
            try:
                with remote_access._connector_lifecycle(timeout=0):
                    free.append(True)
            except remote_access._ConnectorLifecycleBusy:
                free.append(False)

        prober = threading.Thread(target=probe)
        prober.start()
        prober.join()
        downloads.append(free[0])
        return {"ok": False, "error": "cloudflared_install_failed", "detail": "offline"}

    monkeypatch.setattr(remote_access, "install_cloudflared", install_cloudflared)

    result = remote_access.start()
    remote_access._restart_exited_connector(config, remote_access._ConnectorRestartSchedule(due_at=0.0), 1.0)

    assert result["ok"] is False and result["detail"] == "offline"
    # One download per start or restart, each outside the lock; none under it.
    assert downloads == [True, True]
    assert remote_access._connector_requested_path().is_file()


def test_ra_tq_034_orphan_candidate_reconcile_waits_for_the_lock_and_for_recovery(monkeypatch, tmp_path) -> None:
    _setup_exiting_connector(monkeypatch, tmp_path)
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    remote_access._state_path().parent.mkdir(parents=True, exist_ok=True)
    runtime.write_json(remote_access._state_path(), {"schema_version": 2, "candidate": {"pid": dead.pid}})
    monkeypatch.setattr(remote_access, "_set_recovery_state", lambda **changes: changes)
    holder, report = _lifecycle_child(tmp_path, "hold", "holder")
    try:
        assert wait_for_file(report, poll=holder.poll) == "held"
        assert remote_access._reconcile_orphan_candidate_when_free() is False
        remote_access._reconcile_connector_lifecycle()
        assert remote_access._state_connector('candidate') == {'pid': dead.pid}
        holder.kill()
        holder.wait()

        monkeypatch.setattr(remote_access, "_RECOVERY_THREAD", threading.current_thread())
        assert remote_access._reconcile_orphan_candidate_when_free() is False
        remote_access._reconcile_connector_lifecycle()
        assert remote_access._state_connector("candidate") == {"pid": dead.pid}

        monkeypatch.setattr(remote_access, "_RECOVERY_THREAD", None)
        assert remote_access._reconcile_orphan_candidate_when_free() is True
        assert remote_access._state_connector("candidate") is None
    finally:
        if holder.poll() is None:
            holder.kill()
            holder.wait()


@pytest.mark.parametrize('case', [
    'other', 'live', 'unknown', 'pin', 'journal', 'renewal', 'lane_unreadable',
    'changed_pid', 'changed_url', 'changed_file', 'file_only', 'revived',
])
def test_ra_tq_034_tick_only_forgets_an_unowned_exited_candidate(monkeypatch, tmp_path, case):
    from storage.lock import MigrationFileLock
    from vibe.connection_settings import journal

    config, active, pid, alive = _setup_recovery(monkeypatch, tmp_path, _quality(180))
    with remote_access._connector_lifecycle():
        remote_access._start_candidate_connector(
            config, remote_access._resolve_binary(config), 'quic', pin_attempt='comparison' if case == 'pin' else None,
        )
    record = remote_access._state_connector('candidate')
    path = remote_access._candidate_pid_path()
    monkeypatch.setattr(runtime, 'stop_pid', lambda *a, **kw: pytest.fail('tick must never signal a candidate'))
    if case in {'other', 'unknown'}:
        monkeypatch.setattr(runtime, 'get_process_command', lambda p: 'unrelated' if case == 'other' else '')
    elif case != 'live':
        alive.remove(pid)
    if case == 'journal':
        journal.save({**journal.load(config), 'pinAttempt': {'id': 'comparison', 'boot': journal.boot, 'pins': {}, 'request': None}})
        assert journal.owns_connector_lane()
    elif case == 'lane_unreadable':
        remote_access.tunnel_renewal._lane_path().mkdir()
    elif case == 'file_only':
        remote_access._replace_state_connector('candidate', None)
    elif case == 'changed_file':
        path.write_text(str(pid + 1), encoding='utf-8')
    elif case in {'changed_pid', 'changed_url', 'revived'}:
        # The first observation isn't authority to clear the slot under the lock.
        if case == 'changed_pid':
            record['pid'] += 1
        elif case == 'changed_url':
            record['metrics_url'] = 'http://127.0.0.1:29003'
        lifecycle = remote_access._connector_lifecycle

        def replace_before_lock(**kwargs):
            if case == 'revived':
                alive.add(pid)
            remote_access._replace_state_connector('candidate', record)
            path.write_text(str(record['pid']), encoding='utf-8')
            return lifecycle(**kwargs)

        monkeypatch.setattr(remote_access, '_connector_lifecycle', replace_before_lock)

    if case == 'renewal':
        with MigrationFileLock(remote_access.tunnel_renewal._lane_path(), timeout_seconds=0):
            remote_access._reconcile_connector_lifecycle()
            assert remote_access._state_connector('candidate') == record
            assert remote_access._read_pid_file(path) == pid
    remote_access._reconcile_connector_lifecycle()
    assert remote_access._read_pid() == active
    if case in {'other', 'renewal'}:
        assert remote_access._state_connector('candidate') is None and not path.exists()
    elif case in {'changed_file', 'file_only'}:
        assert remote_access._state_connector('candidate') is None
        assert remote_access._read_pid_file(path) == (pid + 1 if case == 'changed_file' else pid)
    else:
        assert remote_access._state_connector('candidate') == record
        assert remote_access._read_pid_file(path) == record['pid']


def test_ra_tq_034_candidate_cleanup_waits_out_lifecycle_contention(monkeypatch, tmp_path) -> None:
    _setup_exiting_connector(monkeypatch, tmp_path)
    # A short user bound shows the cleanup does not give up when a user step would.
    monkeypatch.setattr(remote_access, "CONNECTOR_LIFECYCLE_WAIT_SECONDS", 0.2)
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    remote_access._state_path().parent.mkdir(parents=True, exist_ok=True)
    runtime.write_json(remote_access._state_path(), {"schema_version": 2, "candidate": {"pid": dead.pid}})
    holder, report = _lifecycle_child(tmp_path, "hold", "holder")
    errors = []

    def discard():
        try:
            remote_access._discard_candidate_connector(dead.pid)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    cleaner = threading.Thread(target=discard)
    try:
        assert wait_for_file(report, poll=holder.poll) == "held"
        cleaner.start()
        cleaner.join(timeout=1.0)
        assert cleaner.is_alive() and errors == []  # still waiting, not failed
        holder.kill()
        holder.wait()
        cleaner.join(timeout=10)
        assert not cleaner.is_alive() and errors == []
        assert remote_access._state_connector("candidate") is None
    finally:
        if holder.poll() is None:
            holder.kill()
            holder.wait()
        cleaner.join(timeout=10)


def test_ra_tq_034_start_survives_an_unwritable_request(monkeypatch, tmp_path) -> None:
    _, network_up = _setup_exiting_connector(monkeypatch, tmp_path)
    network_up.touch()
    blocker = tmp_path / "not-a-directory"
    blocker.write_text("", encoding="utf-8")
    # The request's parent is a file, so recording the request raises OSError.
    monkeypatch.setattr(remote_access, "_connector_requested_path", lambda: blocker / "request")
    try:
        result = remote_access.start()

        assert result["ok"] is True and result["started"] is True
        assert remote_access._is_cloudflared_pid(result["pid"])
    finally:
        remote_access.stop()


def test_ra_tq_034_concurrent_starts_share_one_cloudflared_download(monkeypatch, tmp_path) -> None:
    config, _ = _setup_exiting_connector(monkeypatch, tmp_path)
    installed = threading.Event()
    both_checked = threading.Event()
    checks = []
    downloads = []

    def pin_needed(loaded=None):
        checks.append(threading.current_thread().name)
        if len(checks) >= 2:
            both_checked.set()
        return not installed.is_set()

    def install_cloudflared():
        downloads.append(threading.current_thread().name)
        both_checked.wait(5)  # the other start has found cloudflared missing too
        installed.set()
        return {"ok": True, "path": "/fake/cloudflared"}

    monkeypatch.setattr(remote_access, "_cloudflared_pin_needed", pin_needed)
    monkeypatch.setattr(remote_access, "install_cloudflared", install_cloudflared)

    def download():
        remote_access._ensure_cloudflared_pin(config)

    threads = [threading.Thread(target=download, name=f"start-{i}") for i in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert len(downloads) == 1


def test_ra_tq_034_candidate_cleanup_gives_up_only_after_its_long_bound(monkeypatch, tmp_path, caplog) -> None:
    _setup_exiting_connector(monkeypatch, tmp_path)
    monkeypatch.setattr(remote_access, "CLEANUP_LOCK_WAIT_SECONDS", 0.3)
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    remote_access._state_path().parent.mkdir(parents=True, exist_ok=True)
    runtime.write_json(remote_access._state_path(), {"schema_version": 2, "candidate": {"pid": dead.pid}})
    holder, report = _lifecycle_child(tmp_path, "hold", "holder")
    try:
        assert wait_for_file(report, poll=holder.poll) == "held"

        remote_access._discard_candidate_connector(dead.pid)  # returns instead of hanging or raising

        assert remote_access._state_connector("candidate") == {"pid": dead.pid}
        assert "records stay after the lifecycle lock stayed busy" in caplog.text
    finally:
        holder.kill()
        holder.wait()


def test_preferred_protocol_expires_after_ttl_across_storage_monitor_and_snapshot(
    monkeypatch, tmp_path
) -> None:
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    config = _config()
    config.remote_access.vibe_cloud.transport_protocol = "auto"
    config.save()

    now = [1_800_000_000.0]
    monkeypatch.setattr(remote_access, "_wall_clock_now", lambda: now[0])

    remote_access._set_preferred_protocol("http2")
    assert remote_access._stored_preferred_protocol() == "http2"
    assert remote_access._initial_connector_protocol(config) == "http2"

    # Still active just before TTL boundary.
    now[0] += remote_access.PREFERRED_PROTOCOL_TTL_SECONDS - 60
    assert remote_access._stored_preferred_protocol() == "http2"
    assert remote_access._initial_connector_protocol(config) == "http2"

    # Past TTL boundary, memory and storage both expire back to auto.
    now[0] += 120
    assert remote_access._stored_preferred_protocol() is None
    assert remote_access._initial_connector_protocol(config) == "auto"

    # Persisting a quality snapshot clears expired preferred_protocol on disk too.
    assert remote_access._persist_quality_snapshot({"schema_version": 2, "state": "healthy"}, publish=False)
    persisted = runtime.read_json(remote_access._quality_history_path())
    assert persisted["preferred_protocol"] is None
    assert persisted["preferred_protocol_at"] is None

    # A future timestamp beyond clock-skew tolerance also expires rather than pinning indefinitely.
    future_ts = remote_access.tunnel_quality.utc_timestamp(
        now[0] + remote_access.PREFERRED_PROTOCOL_MAX_FUTURE_SKEW_SECONDS + 60
    )
    runtime.write_json(
        remote_access._quality_history_path(),
        {"schema_version": 2, "preferred_protocol": "http2", "preferred_protocol_at": future_ts},
    )
    assert remote_access._stored_preferred_protocol() is None

    # Legacy schema-v2 files without preferred_protocol_at respect file mtime TTL.
    history_path = remote_access._quality_history_path()
    runtime.write_json(history_path, {"schema_version": 2, "preferred_protocol": "http2"})
    stale_mtime = now[0] - remote_access.PREFERRED_PROTOCOL_TTL_SECONDS - 10
    os.utime(history_path, (stale_mtime, stale_mtime))
    assert remote_access._stored_preferred_protocol() is None

    # Fresh legacy file without preferred_protocol_at remains valid until TTL elapses.
    fresh_mtime = now[0] - 60
    os.utime(history_path, (fresh_mtime, fresh_mtime))
    assert remote_access._stored_preferred_protocol() == "http2"

    # start_tunnel_quality_monitor drops expired preference on boot instead of pinning http2.
    os.utime(history_path, (stale_mtime, stale_mtime))
    monkeypatch.setattr(remote_access, "_reconcile_orphan_candidate_when_free", lambda **kw: True)
    monkeypatch.setattr(remote_access, "_reconcile_connector_lifecycle", lambda: None)
    monkeypatch.setattr(remote_access, "_normalize_orphaned_recovery_state", lambda: None)

    class _DummyThread:
        def __init__(self, *args, **kwargs):
            pass

        def start(self):
            pass

    monkeypatch.setattr(remote_access.threading, "Thread", _DummyThread)
    assert remote_access.start_tunnel_quality_monitor() is True
    assert remote_access._PREFERRED_PROTOCOL is None
    assert remote_access._initial_connector_protocol(config) == "auto"
