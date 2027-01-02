"""Renewal joins custody, transport, the actual connector lane and recovery.

Existing route tests fake PIDs; they cannot distinguish a public success from
traffic served by the particular child, or a live process from a live line.
Wire captures: avibe-bot/avibe-backend ca5b842d5a3f5b8a6b177a37bf7e055c5538b061,
tests/fixtures/tunnel-token-renewal (only the captured placeholder is filled).
"""
import asyncio
import base64
from contextlib import contextmanager, suppress
import hashlib
import http.client
import http.server
import json
import multiprocessing
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import psutil
import pytest
import requests

from config import paths
from config.v2_config import V2Config
from tests.process_reaper import Warden
from tests.test_remote_system_credentials import paired  # noqa: F401
from tests.test_system_secrets import custody  # noqa: F401
from tests.test_system_secrets_migration import owner  # noqa: F401
from vibe import binding_admission, binding_health, remote_access as remote, runtime, system_secrets as system
from vibe import tunnel_renewal as renew
from vibe.account_session_revoke import pairing_epoch

FIXTURES = Path(__file__).parent / 'fixtures'


class _Peer(SimpleNamespace):
    def __repr__(self):
        return '<loopback issuer>'


def token():
    payload = dict(a='test-account', t='test-tunnel', s=base64.b64encode(secrets.token_bytes(32)).decode())
    return base64.b64encode(json.dumps(payload).encode()).decode()


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


_check_alive = {}  # The fixture and its proof thread share the actual child handles.


def get(slot, path):
    def target():
        record = remote._state_connector(slot) or {}
        return record.get('pid'), record.get('metrics_url')

    def listening(pid, url):
        # The child's own socket, not four registered lines: zero lines is also evidence.
        try:
            sockets = psutil.Process(pid).net_connections(kind='tcp')
        except psutil.NoSuchProcess:
            return False
        return any(c.status == psutil.CONN_LISTEN and url == f'http://{c.laddr.ip}:{c.laddr.port}' for c in sockets)

    deadline = time.monotonic() + 5
    with requests.Session() as client:
        client.trust_env = False
        while (remaining := deadline - time.monotonic()) > 0:
            pid, url = target()
            bound = pid is not None and listening(pid, url)
            if target() != (pid, url):
                continue
            if pid is not None:
                _check_alive[pid](deadline)
            if not bound:
                time.sleep(min(.02, remaining))
                continue
            try:
                response = client.get(url + path, timeout=min(3, remaining), allow_redirects=False)
            except requests.ConnectionError:
                if target() == (pid, url):
                    _check_alive[pid](deadline)
                    raise
            else:
                if target() == (pid, url):
                    return response
            if path not in ('/digest', '/ready'):
                pytest.fail(f'{slot} changed during {path}')  # Never replay a visit.
    pytest.fail(f'{slot} connector pid={pid} at {url} did not listen within 5s')


def wait_for(check):
    end = time.monotonic() + 5
    while time.monotonic() < end:
        if check():
            return
        time.sleep(.02)
    pytest.fail('child did not reach the expected state')


@pytest.fixture(scope='module')
def connector_warden():
    # A module-wide reap_processes would also reap multiprocessing's shared
    # resource tracker in the two-UI test. Record just this fixture's children.
    if sys.platform == 'win32':
        pytest.skip('real POSIX connector children')
    warden = Warden()
    yield warden
    warden.close()


@pytest.fixture
def home(tmp_path, owner, paired, monkeypatch, caplog, capfd, connector_warden):
    runtime.mark_service_instance_started()
    monkeypatch.setattr(system, 'REMOTE_ACCESS_SEALING_ENABLED', True)
    monkeypatch.setattr(remote, '_report_runtime_status_async', lambda *a, **kw: None)
    monkeypatch.setattr(remote, '_RECOVERY_STATE', {})
    monkeypatch.setattr(remote, '_RECOVERY_THREAD', None)
    monkeypatch.setattr(remote, '_RECOVERY_CANCEL_EVENT', threading.Event())
    monkeypatch.setattr(runtime, 'get_working_dir', lambda: tmp_path)
    monkeypatch.setattr(remote, '_bounded_tunnel_addresses', lambda: [])
    monkeypatch.setattr(remote, '_validated_backend_proxy_url', lambda *_: None)
    monkeypatch.setattr(remote, '_resolve_pairing_backend_addresses', lambda *_: ())
    binary = tmp_path / 'cloudflared'
    binary.symlink_to(sys.executable)
    shutil.copyfile(FIXTURES / 'renewal_connector.py', tmp_path / 'tunnel')
    cloud = paired.remote_access.vibe_cloud
    cloud.backend_url = 'https://93.184.216.34'  # a literal; transport is loopback only
    cloud.cloudflared_path = str(binary)
    cloud.auto_recovery = False
    paired.save()
    old, new = token(), token()
    cloud.tunnel_token = old
    system.SystemSecretStore(allow_remote_access_sealing=True).put_and_commit(
        {item.key: getattr(cloud, item.field) for item in system.REMOTE_FIELDS})
    peer = _Peer(old=old, new=new, requests=[], responses=[], probes=0, visit='candidate', callback=None)

    connectors, sinks = [], []
    spawn, sink = runtime._spawn_owned_process, runtime._spawn_runtime_log_sink

    def record(child):
        if (created := runtime.process_create_time(child.pid)) is not None:
            connector_warden.record(child.pid, created, founded_group=False)
        return child

    def start_sink(path):
        child = record(sink(path))
        sinks.append((path, child))
        return child

    def start_child(args, stdout_name, stderr_name, *a, **kw):
        child = record(spawn(args, stdout_name, stderr_name, *a, **kw))
        connectors.append(child)

        def check_alive(deadline):
            if child.poll() is None:
                return
            logs = [runtime._log_path(name) for name in (stdout_name, stderr_name)]
            for path, writer in sinks:
                if path in logs:
                    with suppress(subprocess.TimeoutExpired):
                        writer.wait(timeout=max(0, deadline - time.monotonic()))
            output = [remote._read_text_tail(path, 1024) or '' for path in logs]
            detail = f'stdout={output[0]!r} stderr={output[1]!r}'
            for secret in [old, new, *(r['operation_id'] for r in peer.requests)]:
                detail = detail.replace(secret, '<redacted>')
            pytest.fail(f'connector pid={child.pid} exited with code {child.returncode}: {detail}', pytrace=False)

        monkeypatch.setitem(_check_alive, child.pid, check_alive)
        return child

    monkeypatch.setattr(runtime, '_spawn_runtime_log_sink', start_sink)
    monkeypatch.setattr(runtime, '_spawn_owned_process', start_child)

    class Peer(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            assert self.path == '/api/v1/instances/inst_1234/tunnel-token/renew'
            assert self.headers['X-Vibe-Device-Secret'] == 'fixture-instance_secret'
            assert not any(self.headers[x] for x in ('Authorization', 'Cookie', 'Origin'))
            body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            assert len(base64.urlsafe_b64decode(body['operation_id'] + '=')) == 32
            peer.requests.append(body)
            name = peer.responses.pop(0)
            if peer.callback:
                peer.callback()
            if name == 'lost':
                return
            if name == 'missing_route':
                # Serve the captured 404 as the HTTP server's own HTML error page.
                missing = json.loads((FIXTURES / 'tunnel-token-renewal' / 'not_enabled.json').read_bytes())
                self.send_error(missing['status'])
                return
            data = json.loads((FIXTURES / 'tunnel-token-renewal' / (name + '.json')).read_bytes())
            payload = json.dumps(data['body']).replace('<tunnel_token>', new).encode()
            if peer.corrupt:
                payload = peer.corrupt(data, payload)
            self.send_response(data['status'])
            for k, v in data['headers'].items():
                self.send_header(k, v)
            self.send_header('Content-Length', str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *_):
            pass

    class Probe(requests.Session):
        def get(self, url, **kw):
            assert url == 'https://computer.avibe.bot/health'
            peer.probes += 1
            assert remote._read_pid_file(remote._candidate_pid_path()) == remote._state_connector('candidate')['pid']
            if callable(peer.visit):
                return peer.visit()
            return get(peer.visit, '/visit')

    server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Peer)
    peer.address, peer.corrupt = server.server_address, None
    thread = threading.Thread(target=server.serve_forever, args=(.02,), daemon=True)
    thread.start()
    monkeypatch.setattr(remote, '_validated_backend_connection', lambda *a: http.client.HTTPConnection(*server.server_address, timeout=2))
    monkeypatch.setattr(remote, '_public_probe_session', Probe)
    try:
        assert remote.start()['ok']
        wait_for(lambda: remote._connector_ready_now(remote._read_pid(), remote._state_connector('active')['metrics_url']))
        peer.pid = remote._read_pid()
        peer.active = remote._state_connector('active')
        peer.lines = tmp_path / (peer.active['metrics_url'].split(':')[-1] + '.lines')
        yield peer
    finally:
        try:
            remote.stop_connector()
        finally:
            server.shutdown()
            server.server_close()
            thread.join(2)
            for child in connectors:
                if child.poll() is None:
                    child.kill()
                child.wait(timeout=2)
            for _, writer in sinks:
                try:
                    writer.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    writer.kill()
                    writer.wait(timeout=2)
            connector_warden.settle()
        captured = capfd.readouterr()
        artifacts = [p.read_bytes() for p in tmp_path.rglob('*') if p.is_file() and not p.is_symlink()]
        artifacts.extend(s.encode() for s in (caplog.text, captured.out, captured.err, json.dumps(remote.status())))
        for secret in [old, new, *(r['operation_id'] for r in peer.requests)]:
            if any(secret.encode() in content for content in artifacts):
                pytest.fail('credential escaped into a file, output, status or log')


@pytest.fixture
def live(home):
    assert renew.ENABLED
    home.monitor = renew.Monitor()
    return home


def advance(peer, *answers):
    peer.responses.extend(answers)
    config = V2Config.load()
    epoch = pairing_epoch(config)
    return peer.monitor._advance(config, epoch, renew._read(epoch))


def status():
    return renew.status(V2Config.load())['renewal']


def test_validated_token_requires_one_new_secret_for_the_same_identity():
    old, new = token(), token()
    before, after = (json.loads(base64.b64decode(value)) for value in (old, new))
    assert renew._validated_token(new, old)
    alphabet = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/'
    secret = before['s']
    alias = secret[:-2] + alphabet[alphabet.index(secret[-2]) + 1] + '='
    assert base64.b64decode(alias) == base64.b64decode(secret)
    for change in ({'a': 'other'}, {'t': 'other'}, {'s': secret}, {'s': 'AAAA'}, {'s': '?'},
                   {'s': alias}, {'extra': True}):
        raw = base64.b64encode(json.dumps({**after, **change}).encode()).decode()
        if renew._validated_token(raw, old):
            pytest.fail('accepted invalid token field: ' + next(iter(change)))
    raw = json.dumps(after)
    doubled = base64.b64encode((raw[:-1] + ',' + raw[1:]).encode()).decode()
    for invalid in (None, [], '!', 'A' * 8193, doubled):
        if renew._validated_token(invalid, old) or renew._validated_token(new, invalid):
            pytest.fail('accepted malformed token')


@pytest.mark.parametrize('defect', ['type', 'age', 'redirect', 'size', 'duplicate', 'extra', 'value_type'])
def test_exchange_rejects_damaged_token_answer_and_replays(live, defect):
    def corrupt(data, payload):
        if defect == 'type':
            data['headers']['content-type'] = 'text/plain'
        elif defect == 'age':
            data['headers']['age'] = '1'
        elif defect == 'redirect':
            data['status'] = 307
            data['headers']['location'] = '/elsewhere'
        elif defect == 'size':
            return payload.ljust(9217)
        elif defect == 'duplicate':
            return payload[:-1] + b',' + payload[1:]
        elif defect == 'extra':
            return payload[:-1] + b',"unexpected":true}'
        elif defect == 'value_type':
            return payload.replace(json.dumps(live.new).encode(), b'false')
        return payload
    live.corrupt = corrupt
    with pytest.raises(renew._Retry):
        advance(live, 'token')
    assert status() == 'open_before_token' and len(live.requests) == 1
    live.corrupt = None
    assert advance(live, 'token') == 0 and live.requests[0] == live.requests[1]


def test_two_live_children_then_only_the_verified_one_and_repeated_done(live):
    # RA-TQ-004: the old PID is live until the replacement proves service.
    assert get('active', '/digest').text == digest(live.old)
    assert advance(live, 'token') == 0
    assert status() == 'open_after_token'
    assert renew._path().stat().st_mode & 0o777 == 0o600
    assert remote.start()['started'] is False and remote._read_pid() == live.pid

    def visitor():
        assert runtime.pid_alive(live.pid)
        assert get('candidate', '/digest').text == digest(live.new)
        get('candidate', '/visit')
        raise requests.Timeout()  # A visitor, not the probe, supplied the evidence.

    live.visit = visitor
    assert advance(live) == 0 and live.probes == 1
    assert remote._read_state()['tunnel_token_sha256'] == digest(live.new)
    assert not runtime.pid_alive(live.pid) and not remote._state_connector('draining')
    survivor = get('active', '/ready').json()['connectorId']
    assert advance(live, 'not_finished') == 60
    with pytest.raises(renew._Retry):
        advance(live, 'lost')
    assert advance(live, 'finished') and status() == 'renewed'
    assert 'operation' not in json.loads(renew._path().read_bytes())
    assert len({r['operation_id'] for r in live.requests}) == 1
    assert [r.get('connector_id') for r in live.requests] == [None, survivor, survivor, survivor]
    assert remote.start()['started'] is False


def test_monitor_off_does_not_enter_the_worker_or_touch_the_journal(home, monkeypatch):
    monkeypatch.setattr(renew, 'ENABLED', False)
    before = paths.get_config_path().read_bytes()
    started = []
    start = threading.Thread.start

    def observe(thread):
        started.append(thread.name)
        return start(thread)

    monkeypatch.setattr(threading.Thread, 'start', observe)
    monkeypatch.setattr(renew, 'Monitor', lambda: pytest.fail('renewal worker created while off'))
    monkeypatch.setattr(renew, 'wait_before_restore', lambda: pytest.fail('restore consulted renewal while off'))
    monkeypatch.setattr(remote, '_QUALITY_MONITOR_STARTED', True)
    monkeypatch.setattr(remote, '_QUALITY_EVALUATOR', remote.tunnel_quality.QualityEvaluator())
    monkeypatch.setattr(remote, '_QUALITY_CONTEXT', None)
    monkeypatch.setattr(remote, '_public_health_url', lambda _: None)
    assert remote.restore_connector()['ok']
    quality = remote._quality_state_path()
    original = remote._quality_state_path
    ticks = iter((quality, quality.with_suffix('.ended')))
    # One real monitor tick. Its quality file and workers are independent of renewal.
    with monkeypatch.context() as patch:
        patch.setattr(remote, '_quality_state_path', lambda: next(ticks, quality.with_suffix('.ended')))
        remote._quality_monitor_loop(.01, quality)
    assert original() == quality and remote._read_pid() == home.pid
    assert not home.requests and not renew._path().exists() and before == paths.get_config_path().read_bytes()
    assert not any('renewal' in name for name in started)
    assert not (paths.get_runtime_dir() / 'remote-access-renewal.lock').exists()


def observe_worker_pause(monitor, monkeypatch):
    paused = threading.Event()
    wait = monitor.wake.wait

    def between_attempts(delay):
        if delay:
            paused.set()
        return wait(delay)

    monkeypatch.setattr(monitor.wake, 'wait', between_attempts)
    return paused


def test_quality_monitor_renews_from_real_samples(live, monkeypatch):
    live.responses.extend(['token', 'finished'])
    quality = remote._quality_state_path()
    tick = live.monitor.tick
    paused = observe_worker_pause(live.monitor, monkeypatch)

    def renew_before_sampling_continues(*args):
        # The rest of this same tick writes the snapshot under the lifecycle
        # lock. Let the real worker finish before that competing try-lock.
        tick(*args)
        assert paused.wait(24)

    monkeypatch.setattr(live.monitor, 'tick', renew_before_sampling_continues)

    # Only disable the unrelated background probes. The metric scrape, tick,
    # renewal worker, public proof through Probe, and shutdown are real.
    monkeypatch.setattr(remote.tunnel_quality.BackgroundRequestPathProbe, 'poll', lambda *a, **kw: None)
    monkeypatch.setattr(remote, '_QUALITY_EVALUATOR', remote.tunnel_quality.QualityEvaluator())
    monkeypatch.setattr(remote, '_QUALITY_CONTEXT', None)
    monkeypatch.setattr(remote, '_QUALITY_MONITOR_STARTED', True)
    monkeypatch.setattr(remote, '_quality_state_path', lambda: quality.with_suffix('.ended') if paused.is_set() else quality)
    monkeypatch.setattr(renew, 'Monitor', lambda: live.monitor)
    assert status() == 'none'
    try:
        remote._quality_monitor_loop(1, quality)
    finally:
        if live.monitor.worker:
            live.monitor.worker.join(5)
    assert live.monitor.stop.is_set() and not live.monitor.worker.is_alive()
    assert status() == 'renewed' and live.probes >= 1 and not runtime.pid_alive(live.pid)
    assert [live.requests[i]['step'] for i in (0, -1)] == ['renew', 'done']
    assert len({r['operation_id'] for r in live.requests}) == 1
    assert live.requests[-1]['connector_id'] == get('active', '/ready').json()['connectorId']
    assert get('active', '/digest').text == digest(live.new)


@pytest.fixture
def disconnected(live, monkeypatch, request):
    """A live child that cannot register. Advance only the monitor's awake clock."""
    offset = 0
    windows = getattr(request, 'param', False)
    if windows:
        import ctypes

        def unbiased(pointer):
            pointer._obj.value = (1000 + offset) * 10_000_000
            return 1

        monkeypatch.setattr(renew, 'sys', SimpleNamespace(platform='win32'))
        kernel = SimpleNamespace(QueryUnbiasedInterruptTime=unbiased)
        monkeypatch.setattr(ctypes, 'windll', SimpleNamespace(kernel32=kernel), raising=False)

    def monotonic():
        return 1000 + offset + (7200 if windows and offset else 0)  # includes a suspend on Windows

    monkeypatch.setattr(renew, 'time', SimpleNamespace(time=time.time, monotonic=monotonic))
    live.lines.write_text('0')
    sample = remote.tunnel_quality.scrape_metrics(live.active['metrics_url'])
    assert not sample.ready and sample.registered_connections == 0

    def tick(seconds, monitor=live.monitor):
        nonlocal offset
        offset = seconds
        monitor.tick(V2Config.load(), live.active, sample)
        if monitor.worker:
            monitor.worker.join(4)
            assert not monitor.worker.is_alive()

    tick(0)
    yield tick
    live.monitor.close()


@pytest.mark.parametrize('disconnected', [False, True], indirect=True, ids=['monotonic', 'windows-suspend'])
def test_restored_home_gets_the_existing_notice_without_renewing(live, disconnected, monkeypatch):
    from storage.lock import MigrationFileLock
    before = paths.get_config_path().read_bytes()
    free = []

    def during_call():
        assert not renew._path().exists() and not renew.lane_busy() and remote._RECOVERY_THREAD is None
        with MigrationFileLock(renew._attempt_path(), timeout_seconds=0), binding_admission.admitted('pairing'), \
                remote._connector_lifecycle(timeout=0, required=True):
            free.append(True)

    live.callback = during_call
    live.responses.append('renewed_elsewhere')
    live.monitor.last_tick -= 7200  # a closed lid is not time spent trying to connect
    disconnected(179)
    assert len(live.requests) == 0
    disconnected(180)
    assert renew.status(V2Config.load()) == {'renewal': 'refused', 'renewal_reason': 'renewed_elsewhere'}
    assert free == [True] and len(live.requests) == 1 and live.requests[0]['step'] == 'done'
    assert renew.UUID(live.requests[0]['connector_id']).version == 4
    assert set(json.loads(renew._path().read_bytes())) == {'epoch', 'started_at', 'step'}
    assert paths.get_config_path().read_bytes() == before and remote._read_pid() == live.pid
    assert_no_courtesy_wait(monkeypatch)
    disconnected(4000)
    assert len(live.requests) == 1


def test_outage_questions_leave_nothing_and_never_slow_a_normal_start(live, disconnected):
    live.responses.extend(['renewal_closed', 'not_enabled', 'lost', 'unavailable', 'not_finished', 'finished'])
    for i in range(6):
        when = 180 + i * 3600
        disconnected(when)
        disconnected(when + 3599)
        assert len(live.requests) == i + 1 and status() == 'none' and not renew._path().exists()
    assert {r['step'] for r in live.requests} == {'done'} and len({r['operation_id'] for r in live.requests}) == 6
    live.lines.write_text('1')
    assert advance(live, 'not_enabled') == 86400 and live.requests[-1]['step'] == 'renew'


def test_outage_rechecks_the_line_and_the_binding(live, disconnected, monkeypatch):
    live.responses.extend(['renewed_elsewhere', 'renewed_elsewhere'])
    with monkeypatch.context() as patch:
        patch.setattr(runtime, 'service_restart_confirmed', lambda _: False)
        disconnected(180)
    live.lines.write_text('1')  # zero in the sample; already back by dispatch
    disconnected(181)
    assert not live.requests
    live.lines.write_text('0')
    live.callback = lambda: live.lines.write_text('1')  # connected while waiting for the reply
    disconnected(182)
    assert len(live.requests) == 1 and not renew._path().exists()
    live.lines.write_text('0')
    original = pairing_epoch(V2Config.load())

    def replace():
        system.SystemSecretStore(allow_remote_access_sealing=True).put_and_commit(
            {'sys.remote.vibe_cloud.default.instance_secret': 'other-binding'})

    live.callback = replace
    restarted = renew.Monitor()
    disconnected(190, restarted)
    disconnected(370, restarted)
    assert len(live.requests) == 2 and pairing_epoch(V2Config.load()) != original
    assert not renew._path().exists()


def test_no_renewal_when_sealing_is_switched_off_even_with_a_moved_home(paired, monkeypatch):
    from tests.test_remote_system_credentials import seal
    config = seal(paired)
    monkeypatch.setattr(renew, 'ENABLED', True)
    monkeypatch.setattr(system, 'REMOTE_ACCESS_SEALING_ENABLED', False)
    monitor = renew.Monitor()
    monitor.tick(config, {}, SimpleNamespace(ready=True, registered_connections=4))
    assert monitor.worker is None and not renew._path().exists()


@pytest.mark.parametrize('path', ['renewal', 'availability'])
def test_first_candidate_survives_initially_empty_command_line(live, monkeypatch, path):
    # RA-TQ-004: the child is alive but its argv is not yet visible after exec.
    command = runtime.get_process_command
    hidden = []

    def during_exec(pid):
        if pid == remote._read_pid_file(remote._candidate_pid_path()) and len(hidden) < 3:
            hidden.append(pid)
            return None
        return command(pid)

    def measure(url, **kwargs):
        # One real sample instead of the whole comparison window.
        sample = remote.tunnel_quality.scrape_metrics(url)
        return remote.tunnel_quality.QualityEvaluator().update(sample, connector_count=2)

    with monkeypatch.context() as patch:
        patch.setattr(runtime, 'get_process_command', during_exec)
        if path == 'renewal':
            advance(live, 'token')
            advance(live)
            advance(live, 'finished')
            assert status() == 'renewed' and get('active', '/digest').text == digest(live.new)
        else:
            live.lines.write_text('0')
            patch.setattr(remote, '_candidate_average_snapshot', measure)
            remote._run_route_optimization(V2Config.load(), 'availability', {'ha_connections': 0})
            assert get('active', '/ready').json()['readyConnections'] == 4
    assert hidden == [remote._read_pid()] * 3 and not runtime.pid_alive(live.pid)
    assert not remote._state_connector('candidate') and not remote._candidate_pid_path().exists()


def test_candidate_dead_at_spawn_does_not_wait_or_keep_the_slot(live, monkeypatch):
    # RA-TQ-034: reap an immediately exiting child before handing its PID back.
    spawn = runtime.spawn_background
    spawned = []

    def exited(args, *a, **kw):
        pid = spawn([args[0], '-c', 'pass'], *a, **kw)
        spawned.append(pid)
        wait_for(lambda: not runtime.pid_alive(pid))
        return pid

    advance(live, 'token')
    monkeypatch.setattr(runtime, 'spawn_background', exited)
    clock = SimpleNamespace(monotonic=time.monotonic, time=time.time, sleep=lambda _: pytest.fail('waited for a dead child'))
    monkeypatch.setattr(remote, 'time', clock)
    with pytest.raises(renew._Retry):
        advance(live)
    assert len(spawned) == 1 and not runtime.pid_alive(spawned[0]) and remote._read_pid() == live.pid
    assert not remote._state_connector('candidate') and not remote._candidate_pid_path().exists()


def test_unknown_child_is_not_assumed_to_be_ours_at_the_deadline(live, monkeypatch):
    elapsed = 0

    def sleep(seconds):
        nonlocal elapsed
        assert seconds > 0
        elapsed += seconds
        assert elapsed <= 2

    with monkeypatch.context() as patch:
        patch.setattr(remote, 'time', SimpleNamespace(monotonic=lambda: elapsed, time=time.time, sleep=sleep))
        patch.setattr(runtime, 'get_process_command', lambda pid: None)
        config = V2Config.load()
        with remote._connector_lifecycle():
            pid, url = remote._start_candidate_connector(config, remote._resolve_binary(config), 'auto')
        remote._discard_candidate_connector(pid, expected_url=url)
        assert elapsed == 2 and runtime.pid_alive(pid) and remote._state_connector('candidate')['pid'] == pid
    # Virtual time can run out before the real exec finishes. Let teardown identify the child.
    wait_for(lambda: remote._is_cloudflared_pid(pid))


def test_monitor_owns_attempts_and_a_lost_reply_never_changes_the_id(live, monkeypatch):
    sample = SimpleNamespace(ready=True, registered_connections=4)
    live.responses.extend(['lost', 'token', 'finished'])
    monitor = live.monitor
    paused = observe_worker_pause(monitor, monkeypatch)
    try:
        monkeypatch.setenv('AVIBE_REMOTE_RENEWAL', 'off')
        monitor.tick(V2Config.load(), live.active, sample)
        assert monitor.worker is None and not live.requests and not renew._path().exists()
        monkeypatch.delenv('AVIBE_REMOTE_RENEWAL')
        monitor.tick(V2Config.load(), live.active, sample)
        assert paused.wait(5) and monitor.attempt == 1
        assert status() == 'open_before_token' and remote._RECOVERY_THREAD is None
        assert 0 < monitor.due - time.monotonic() <= 5
        paused.clear()
        monitor.wake.set()
        assert paused.wait(10) and status() == 'renewed'
        assert len(live.requests) == 3 and len({r['operation_id'] for r in live.requests}) == 1
    finally:
        monitor.close()
        if monitor.worker:
            monitor.worker.join(5)


def test_service_confirmation_restart_install_binding_and_own_key_gates(live, monkeypatch):
    from vibe import api, upgrade
    config = V2Config.load()
    assert renew._confirmed()
    for path in (remote._pending_pairing_path(), binding_admission.reset_intent_path(), runtime.get_restart_status_path()):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('{}')
        with pytest.raises((renew._Retry, binding_admission.OperationBusy)):
            advance(live)
        path.unlink()
    with binding_admission.admitted('pairing'), pytest.raises(binding_admission.OperationBusy):
        advance(live)
    for obj, name, value in ((upgrade, '_active_install', {'state': 'running'}), (runtime, 'process_start_token', 'wrong')):
        with monkeypatch.context() as patch:
            patch.setattr(obj, name, lambda *_: value)
            with pytest.raises(renew._Retry):
                advance(live)
    with monkeypatch.context() as patch:
        opened = api.avault_system_unseal
        patch.setattr(api, 'avault_system_unseal', lambda key, *a, **kw: b'' if key.endswith('.renewal') else opened(key, *a, **kw))
        with pytest.raises(renew._Retry):
            advance(live)
    for item in system.REMOTE_FIELDS:
        cfg = V2Config.load()
        setattr(cfg.remote_access.vibe_cloud, item.field + '_generation', None)
        assert not renew._sealed(cfg)
    assert renew._sealed(config) and not live.requests and not renew._path().exists()


def assert_no_courtesy_wait(monkeypatch):
    sleeps = []

    def unexpected(seconds):
        sleeps.append(seconds)
        raise AssertionError('unexpected restore delay')

    with monkeypatch.context() as patch:
        patch.setattr(renew, 'time', SimpleNamespace(time=renew.time.time, monotonic=renew.time.monotonic, sleep=unexpected))
        renew.wait_before_restore()
        assert not sleeps
        asyncio.run(asyncio.wait_for(renew.wait_before_update(), timeout=2))


def test_missing_html_route_is_quiet_for_a_day_and_restart_asks_once(live, monkeypatch):
    from vibe import cli
    before = paths.get_config_path().read_bytes()
    now = time.monotonic()
    monkeypatch.setattr(renew, 'time', SimpleNamespace(time=time.time, monotonic=lambda: now, sleep=time.sleep))
    live.responses.extend(['missing_route', 'missing_route'])
    config = V2Config.load()
    sample = remote.tunnel_quality.scrape_metrics(live.active['metrics_url'])
    for count, monitor in enumerate((live.monitor, renew.Monitor()), 1):
        try:
            monitor.tick(config, live.active, sample)
            monitor.worker.join(4)
            assert not monitor.worker.is_alive() and monitor.due == now + 86400
            assert len(live.requests) == count and not renew._path().exists()
            assert not live.probes and status() == 'none' and paths.get_config_path().read_bytes() == before
            assert remote._read_pid() == live.pid and get('active', '/digest').text == digest(live.old)
            assert_no_courtesy_wait(monkeypatch)
            worker = monitor.worker
            now += 86399
            monitor.last_tick -= 90  # waking just before the next check must not cancel the day
            monitor.tick(config, live.active, sample)
            assert monitor.worker is worker and len(live.requests) == count
        finally:
            monitor.close()
            if monitor.worker:
                monitor.worker.join(3)
        if count == 1:
            assert remote.restore_connector()['ok'] and remote._read_pid() == live.pid
    args = SimpleNamespace(json=True)
    assert cli.cmd_remote_stop(args) == 0 and not remote.connector_requested() and not runtime.pid_alive(live.pid)
    assert cli.cmd_remote_start(args) == 0 and remote.connector_requested()
    assert get('active', '/digest').text == digest(live.old) and len(live.requests) == 2


def test_first_404_is_quiet_but_later_404_keeps_an_uncertain_operation(live):
    assert advance(live, 'not_enabled') == 86400 and status() == 'none'
    assert not renew._path().exists()
    for answer in ('unavailable', 'invalid_request', 'lost'):
        with pytest.raises(renew._Retry):
            advance(live, answer)
        assert status() == 'open_before_token' and remote._RECOVERY_THREAD is None
    assert advance(live, 'not_enabled') == 600 and status() == 'asleep'
    assert advance(live, 'invalid_device_secret') == 600 and binding_health.rejected_at(V2Config.load()) is None
    assert status() == 'open_before_token' and renew._before_token()
    assert advance(live, 'token') == 0 and len({r['operation_id'] for r in live.requests[1:]}) == 1
    assert live.requests[0]['operation_id'] != live.requests[1]['operation_id']


@pytest.mark.parametrize('answer,reason', [('renewed_elsewhere', 'renewed_elsewhere'), ('renewal_closed', 'closed')])
def test_refused_keeps_running_and_only_projects_a_known_reason(live, answer, reason, monkeypatch, capfd):
    from vibe import cli
    advance(live, answer)
    assert remote._read_pid() == live.pid and runtime.pid_alive(live.pid)
    monkeypatch.setattr(remote, 'live_direct_status', lambda *_: None)
    assert cli.cmd_remote_status(SimpleNamespace(json=True)) == 0
    text = capfd.readouterr().out
    assert not any(value in text for value in (live.new, live.old, live.requests[0]['operation_id']))
    result = json.loads(text)
    assert result['renewal'] == 'refused' and result['renewal_reason'] == reason
    assert 'operation' not in json.loads(renew._path().read_bytes())
    live.monitor._run()
    assert len(live.requests) == 1


def test_previous_epoch_is_absent_even_if_its_step_is_unreadable(live):
    renew._path().write_text(json.dumps({'epoch': 'earlier', 'step': None}))
    assert status() == 'none'
    advance(live, 'token')
    assert status() == 'open_after_token'


def test_offline_and_three_unproven_candidates_never_displace_the_serving_line(live, monkeypatch):
    advance(live, 'token')
    live.lines.write_text('0')
    with pytest.raises(renew._Retry):
        advance(live)
    assert not remote._state_connector('candidate') and live.probes == 0
    live.lines.write_text('4')
    live.visit = 'active'
    for n in range(3):
        with pytest.raises(renew._Retry):
            advance(live)
        assert live.probes == 30 * (n + 1) and remote._RECOVERY_THREAD is None
        assert remote._read_pid() == live.pid and not remote._state_connector('candidate')
    live.monitor = renew.Monitor()
    assert advance(live) == 15 and live.probes == 90 and runtime.pid_alive(live.pid)
    live.lines.write_text('0')
    live.monitor.down = live.active
    monkeypatch.setattr(remote, '_tcp_tunnel_reachable', lambda *a, **kw: True)
    assert advance(live) == 15
    assert not runtime.pid_alive(live.pid) and get('active', '/digest').text == digest(live.new)
    advance(live, 'finished')
    assert status() == 'renewed' and live.probes == 90


def test_legacy_line_survives_policy_refusal_then_renewal_finishes_on_restore(live, monkeypatch, tmp_path):
    # A legacy process really serves the old token. Unlike a mocked failed
    # start, the launcher's U exercises policy admission and the exec gate.
    assert 'network_policy' not in live.active
    assert get('active', '/visit').text == 'ok'
    advance(live, 'token')
    policy = remote.connector_policy
    binary = paths.get_runtime_dir() / 'cloudflared' / 'versions' / '2026.10.3' / 'fixture' / 'cloudflared'
    binary.parent.mkdir(parents=True, exist_ok=True)
    binary.symlink_to(sys.executable)
    monkeypatch.setattr(policy, 'ENABLED', True)
    monkeypatch.setattr(policy, 'platform', 'darwin')
    monkeypatch.setattr(policy.os_platform, 'mac_ver', lambda: ('26.6.2', (), 'arm64'))
    monkeypatch.setattr(remote, '_resolve_binary', lambda cfg: str(binary))
    monkeypatch.setattr(remote, '_explicit_cloudflared', lambda cfg: None)
    monkeypatch.setattr(remote, '_ensure_cloudflared_pin', lambda cfg: None)
    # The fixture executable is a symlink to Python, not the stock Mach-O.
    monkeypatch.setattr(policy, '_matches', lambda proc, cmd: Path(proc.exe()).samefile(binary) and proc.cmdline() == cmd)
    replies = []
    launch = runtime._spawn_owned_process
    shim = tmp_path / 'fixture_gate.py'
    shim.write_text('''import os, sys
reply, gate = map(int, sys.argv[2:4])
os.set_inheritable(reply, False)
os.set_inheritable(gate, False)
os.write(reply, sys.argv[1].encode())
if os.read(gate, 2) == b'G':
    os.execv(sys.argv[5], sys.argv[5:])
''')

    def simulate_policy(args, *rest, **kwargs):
        assert Path(args[4]).name == 'connector_macos.py'
        replies.append('A' if replies else 'U')
        return launch([*args[:4], str(shim), replies[-1], *args[5:]], *rest, **kwargs)

    monkeypatch.setattr(runtime, '_spawn_owned_process', simulate_policy)
    pauses = []

    def pause(delay):
        pauses.append(delay)
        live.monitor.stop.set()

    monkeypatch.setattr(live.monitor.wake, 'wait', pause)
    live.monitor._run()
    assert replies == ['U'] and pauses == [5] and live.monitor.attempt == 1
    assert status() == 'open_after_token' and json.loads(renew._path().read_bytes())['step']['misses'] == 1
    assert [r['step'] for r in live.requests] == ['renew'] and not remote._state_connector('candidate')
    assert remote._read_pid() == live.pid and get('active', '/digest').text == digest(live.old)
    assert get('active', '/visit').text == 'ok'

    # The new UI restores the request, not an explicit Off/On. Its monitor
    # finishes the existing operation with the freshly registered survivor.
    live.monitor = renew.Monitor()
    result = remote.restore_connector()
    assert result['ok'] and result['started'] and replies == ['U', 'A']
    assert not runtime.pid_alive(live.pid) and get('active', '/digest').text == digest(live.new)
    assert remote.status()['network_policy']['state'] == 'applied'
    advance(live, 'finished')
    assert status() == 'renewed' and [r['step'] for r in live.requests] == ['renew', 'done']
    assert live.requests[-1]['connector_id'] == get('active', '/ready').json()['connectorId']
    with remote._connector_lifecycle(), remote._CONNECTOR_LOCK:
        spare, url = remote._start_candidate_connector(V2Config.load(), str(binary), 'auto')
    try:
        assert get('candidate', '/visit').text == 'ok' and replies == ['U', 'A', 'A']
        assert remote.status()['network_policy']['candidate'] == 'applied'
    finally:
        remote._discard_candidate_connector(spare, expected_url=url)


def test_failed_handover_only_replaces_a_confirmed_down_line_after_three_misses(live, monkeypatch):
    advance(live, 'token')

    def refuse(*args, **kwargs):
        raise remote.connector_policy.HandoverFailed()

    def busy(*args, **kwargs):
        raise RuntimeError('remote_access_busy')

    with monkeypatch.context() as patch:
        patch.setattr(remote, '_start_candidate_connector', busy)
        with pytest.raises(RuntimeError, match='remote_access_busy'):
            advance(live)
        assert json.loads(renew._path().read_bytes())['step']['misses'] == 0
        patch.setattr(remote, '_start_candidate_connector', refuse)
        for n in range(1, 4):
            with pytest.raises(remote.connector_policy.HandoverFailed):
                advance(live)
            assert json.loads(renew._path().read_bytes())['step']['misses'] == n
            assert runtime.pid_alive(live.pid) and not remote._state_connector('candidate')
    monkeypatch.setattr(renew, '_reachable', lambda config: True)
    live.monitor.down = live.active
    assert advance(live) == 15 and remote._read_pid() == live.pid  # Back up since the last sample.
    live.lines.write_text('0')
    assert advance(live) == 15 and not runtime.pid_alive(live.pid)
    assert get('active', '/digest').text == digest(live.new)
    advance(live, 'finished')
    assert status() == 'renewed'


def test_live_but_refused_old_child_does_not_hold_up_a_new_one(live, monkeypatch):
    with pytest.raises(renew._Retry):
        advance(live, 'lost')
    live.lines.write_text('0')
    sample = remote.tunnel_quality.scrape_metrics(live.active['metrics_url'])
    assert not sample.ready and sample.registered_connections == 0 and runtime.pid_alive(live.pid)
    monkeypatch.setattr(remote, '_tcp_tunnel_reachable', lambda *a, **kw: True)
    advance(live, 'token')
    advance(live)
    assert not runtime.pid_alive(live.pid) and get('active', '/digest').text == digest(live.new)


def test_partial_candidate_counts_as_a_miss_while_old_serves(live, monkeypatch):
    advance(live, 'token')
    monkeypatch.setenv('TEST_CONNECTOR_LINES', '2')
    monkeypatch.setattr(remote, 'RECOVERY_READY_TIMEOUT_SECONDS', 1.25)
    for n in range(1, 4):
        with pytest.raises(renew._Retry):
            advance(live)
        assert json.loads(renew._path().read_bytes())['step']['misses'] == n
        assert not remote._state_connector('candidate') and runtime.pid_alive(live.pid)
    assert advance(live) == 15 and live.probes == 0


def test_one_line_survivor_can_finish_after_ordinary_restart(live, monkeypatch):
    advance(live, 'token')
    assert remote.stop_connector()['ok']
    monkeypatch.setenv('TEST_CONNECTOR_LINES', '1')
    assert remote.restore_connector()['started']
    survivor = get('active', '/ready').json()['connectorId']
    advance(live, 'finished')
    assert status() == 'renewed' and live.requests[-1]['connector_id'] == survivor


@pytest.mark.parametrize('lines', ['1', '4'])
def test_dead_bridge_needs_no_public_probe(live, monkeypatch, lines):
    advance(live, 'token')
    live.lines.write_text('0')
    monkeypatch.setattr(remote, '_tcp_tunnel_reachable', lambda *a, **kw: True)
    monkeypatch.setattr(remote, 'RECOVERY_READY_TIMEOUT_SECONDS', 1.5)
    monkeypatch.setenv('TEST_CONNECTOR_LINES', lines)
    advance(live)
    assert not runtime.pid_alive(live.pid) and live.probes == 0
    assert get('active', '/digest').text == digest(live.new)
    advance(live, 'finished')
    assert status() == 'renewed'


def test_one_zero_sample_does_not_promote_a_single_registration(live, monkeypatch):
    advance(live, 'token')
    monkeypatch.setenv('TEST_CONNECTOR_LINES', '1')
    observations = []
    down = renew._down

    def registered():
        try:
            return get('candidate', '/ready').json()['readyConnections'] == 1
        except requests.ConnectionError:
            return False

    def sample(active):
        if not observations:
            wait_for(registered)
            live.lines.write_text('0')
        try:
            observations.append(down(active))
            return observations[-1]
        finally:
            live.lines.write_text('4')  # Back before the admission for promotion.

    monkeypatch.setattr(renew, '_down', sample)
    with pytest.raises(renew._Retry):
        advance(live)
    assert observations == [True, False] and not live.probes
    assert not remote._state_connector('candidate') and remote._read_pid() == live.pid
    assert get('active', '/ready').json()['readyConnections'] == 4


@pytest.mark.parametrize('shape', ['truncated', 'missing_generation', 'bad_misses', 'operation'])
def test_bad_journal_is_ignored_without_blocking_other_starts(live, caplog, shape):
    advance(live, 'token')
    doc = json.loads(renew._path().read_bytes())
    if shape == 'missing_generation':
        doc['step'].pop('generation')
    elif shape == 'bad_misses':
        doc['step']['misses'] = 'oops'
    elif shape == 'operation':
        doc['operation'] = []
    raw = json.dumps(doc)
    renew._path().write_text(raw[:-1] if shape == 'truncated' else raw)
    assert status() == status() == 'none'
    config = V2Config.load()
    with remote._connector_lifecycle():
        pid, url = remote._start_candidate_connector(config, remote._resolve_binary(config), 'auto')
    remote._discard_candidate_connector(pid, expected_url=url)
    assert len([r for r in caplog.records if r.name == renew.__name__]) == 1
    assert doc['epoch'] not in caplog.text
    live.lines.write_text('0')
    assert remote.start()['started'] and get('active', '/digest').text == digest(live.new)


def test_unreadable_journal_does_not_override_connector_health(live, monkeypatch):
    advance(live, 'token')
    read = Path.read_bytes

    def refuse(path):
        if path == renew._path():
            raise PermissionError
        return read(path)
    with monkeypatch.context() as patch:
        patch.setattr(Path, 'read_bytes', refuse)
        with pytest.raises(PermissionError):
            advance(live)
        assert remote.start()['started'] is False and runtime.pid_alive(live.pid)
        config = V2Config.load()
        with remote._connector_lifecycle():
            pid, url = remote._start_candidate_connector(config, remote._resolve_binary(config), 'auto')
        try:
            wait_for(lambda: remote._connector_ready_now(pid, url))
            assert get('candidate', '/digest').text == digest(live.new)
        finally:
            remote._discard_candidate_connector(pid, expected_url=url)
        live.lines.write_text('0')
        assert remote.start()['started'] and get('active', '/digest').text == digest(live.new)


def test_changed_protocol_is_not_mistaken_for_a_token_only_start(live):
    from config.v2_config import update_config_fields
    advance(live, 'token')
    update_config_fields(lambda cfg: setattr(cfg.remote_access.vibe_cloud, 'transport_protocol', 'http2'))
    assert remote.start()['started'] and not runtime.pid_alive(live.pid)
    assert remote._running_signature(remote._read_pid())['transport_protocol'] == 'http2'
    assert get('active', '/digest').text == digest(live.new)


def test_explicit_start_can_replace_a_silent_bridge(live):
    live.lines.write_text('silent')
    assert not remote.start()['started']  # unchanged credentials: ordinary Start checks argv, not the port
    live.lines.write_text('4')
    advance(live, 'token')
    live.lines.write_text('silent')
    assert not remote.restore_connector()['started']  # uncertainty alone is not an automatic stop
    assert remote.start()['started'] and get('active', '/digest').text == digest(live.new)


def test_ready_timeout_and_mismatched_metrics_owner_keep_the_old_pid(live, monkeypatch):
    advance(live, 'token')
    with monkeypatch.context() as patch:
        patch.setattr(remote, 'RECOVERY_READY_TIMEOUT_SECONDS', 0)
        with pytest.raises(renew._Retry):
            advance(live)
    assert not remote._state_connector('candidate') and not remote._candidate_pid_path().exists()
    assert remote._RECOVERY_THREAD is None and runtime.pid_alive(live.pid)
    with pytest.raises(renew._Retry):
        renew._metrics({**live.active, 'metrics_url': 'http://127.0.0.1:1'}, '/ready')


@pytest.mark.parametrize('at', ['token', 'proof', 'finished'])
@pytest.mark.parametrize('change', ['off', 'withdrawn', 'reset', 'pairing'])
def test_local_decisions_beat_late_answers_and_proof(live, at, change):
    # RA-TQ-041: a Stop during the actual candidate's proof still wins.
    def interrupt():
        if change == 'off':
            remote.stop()
        elif change == 'withdrawn':
            config = V2Config.load()
            binding_health._set(config, rejected=True, withdrawn=True)
            remote._stop_withdrawn_connector(pairing_epoch(config))
        elif change == 'reset':
            binding_admission.reset_intent_path().touch()
        else:
            remote._pending_pairing_path().touch()

    if at != 'token':
        advance(live, 'token')
    if at == 'finished':
        advance(live)
    if at == 'proof':
        def visit():
            reply = get('candidate', '/visit')
            interrupt()
            return reply
        live.visit = visit
    else:
        live.callback = interrupt
    try:
        with pytest.raises((renew._Retry, binding_admission.OperationBusy)):
            advance(live, *([] if at == 'proof' else [at]))
        assert status() == ('open_before_token' if at == 'token' else 'open_after_token')
        assert not remote._state_connector('candidate') and remote._RECOVERY_THREAD is None
        if change in ('off', 'withdrawn'):
            assert remote._read_pid() is None
            if change == 'off':
                assert remote.start()['started'] and remote.connector_requested()
            else:
                assert remote.start()['error'] == 'binding_rejected'
    finally:
        binding_admission.reset_intent_path().unlink(missing_ok=True)
        remote._pending_pairing_path().unlink(missing_ok=True)


@pytest.mark.parametrize('failure', ['journal', 'envelope', 'settings', 'seal', 'open'])
def test_failed_publication_retains_the_whole_old_binding_and_replays(live, monkeypatch, failure):
    from config import v2_config
    from vibe import api
    original = paths.get_config_path().read_bytes()
    with pytest.raises(renew._Retry):
        advance(live, 'lost')
    with monkeypatch.context() as patch:
        if failure in ('seal', 'open'):
            fn = 'avault_system_' + ('seal' if failure == 'seal' else 'unseal')
            real = getattr(api, fn)

            def refuse(key, value, **kwargs):
                if key.endswith('.tunnel_token'):
                    raise api.AvaultError('unavailable')
                return real(key, value, **kwargs)
            patch.setattr(api, fn, refuse)
        else:
            module = {'journal': renew, 'envelope': system, 'settings': v2_config}[failure]
            real = module.write_atomic

            def full(path, *args, **kwargs):
                if path in (renew._path(), paths.get_config_path()) or path.name.endswith('envelope.json'):
                    raise OSError('no space')
                return real(path, *args, **kwargs)
            patch.setattr(module, 'write_atomic', full)
        with pytest.raises((OSError, api.AvaultError)):
            advance(live, 'token')
    assert paths.get_config_path().read_bytes() == original and status() == 'open_before_token'
    assert get('active', '/digest').text == digest(live.old)
    assert advance(live, 'token') == 0 and status() == 'open_after_token'
    assert len({r['operation_id'] for r in live.requests}) == 1


def test_settings_lock_at_commit_leaves_the_same_operation_replayable(live):
    from config.v2_config import _config_file_lock
    held, release = threading.Event(), threading.Event()

    def writer():
        with _config_file_lock(paths.get_config_path(), timeout_seconds=1):
            held.set()
            release.wait(5)

    thread = threading.Thread(target=writer)
    before = paths.get_config_path().read_bytes()
    def start_writer():
        thread.start()
        assert held.wait(2)
    live.callback = start_writer  # after dispatch, before publication
    try:
        with pytest.raises(TimeoutError):
            advance(live, 'token')
        assert held.is_set() and thread.is_alive()
    finally:
        release.set()
        if thread.ident:
            thread.join(2)
    assert status() == 'open_before_token' and paths.get_config_path().read_bytes() == before
    assert get('active', '/digest').text == digest(live.old)
    live.callback = None
    assert advance(live, 'token') == 0 and live.requests[0] == live.requests[1]


def test_stored_token_survives_another_save_torn_settings_and_an_ordinary_start(live, monkeypatch):
    from config.v2_config import update_config_fields
    config = V2Config.load()
    cloud = config.remote_access.vibe_cloud
    previous = system.SystemSecretStore().path(cloud.tunnel_token_ref, cloud.tunnel_token_generation)
    advance(live, 'token')
    update_config_fields(lambda cfg: setattr(cfg.ui, 'setup_port', 5124))
    assert previous.exists() and not system.SystemSecretStore().gc_unreferenced_envelopes()
    generation = V2Config.load().remote_access.vibe_cloud.tunnel_token_generation
    saved = json.loads(paths.get_remote_binding_path().read_bytes())['remote_access']['vibe_cloud']
    assert saved['tunnel_token_generation'] == generation != cloud.tunnel_token_generation
    good = paths.get_config_path().read_bytes()
    paths.get_config_path().write_bytes(b'{')
    assert V2Config.load().has_saved_binding
    assert remote.stop_connector()['ok']
    with monkeypatch.context() as patch:
        patch.setattr(renew, 'ENABLED', False)  # The previous reader knows nothing of the journal.
        assert remote.restore_connector()['ok']
    assert get('active', '/digest').text == digest(live.new)
    advance(live, 'renewal_closed')
    assert status() == 'renewed' and live.probes == 0

    # Even offline after a reader-only restart and cleanup, our own completed
    # renewal must never be mistaken for an operation from a restored copy.
    terminal = renew._path().read_bytes()
    paths.get_config_path().write_bytes(good)
    assert remote.stop_connector()['ok']
    with monkeypatch.context() as patch:
        patch.setattr(renew, 'ENABLED', False)
        assert remote.restore_connector()['ok']
    system.SystemSecretStore().gc_unreferenced_envelopes(grace_seconds=0)
    active = remote._state_connector('active')
    (live.lines.parent / (active['metrics_url'].split(':')[-1] + '.lines')).write_text('0')
    assert get('active', '/ready').status_code == 503
    fresh = renew.Monitor()
    count = len(live.requests)
    live.responses.append('renewed_elsewhere')
    for now in (1000, 1180, 5000):
        monkeypatch.setattr(renew, 'time', SimpleNamespace(time=time.time, monotonic=lambda: now))
        fresh.tick(V2Config.load(), active, remote.tunnel_quality.scrape_metrics(active['metrics_url']))
        if fresh.worker:
            fresh.worker.join(4)
            assert not fresh.worker.is_alive()
    assert len(live.requests) == count and renew._path().read_bytes() == terminal


def test_availability_recovery_starts_while_renew_waits_for_the_issuer(live, monkeypatch):
    sent, release = threading.Event(), threading.Event()
    evaluating, finish = threading.Event(), threading.Event()
    deferred = []

    def stall():
        sent.set()
        release.wait(10)

    def renew_once():
        try:
            advance(live, 'token')
        except renew._Retry:
            deferred.append(True)

    def evaluate(url, **kw):
        # Only pause the comparison after ordinary recovery started a real child.
        evaluating.set()
        finish.wait(10)
        return None

    live.callback = stall
    monkeypatch.setattr(remote, '_validated_backend_connection', lambda *a: http.client.HTTPConnection(*live.address, timeout=12))
    monkeypatch.setattr(remote, '_candidate_average_snapshot', evaluate)
    worker = threading.Thread(target=renew_once)
    worker.start()
    recovery = None
    try:
        assert sent.wait(3)
        live.lines.write_text('0')
        sample = remote.tunnel_quality.scrape_metrics(live.active['metrics_url'])
        assert sample.registered_connections == 0
        result = remote.optimize_route(V2Config.load(), trigger='availability', automatic_snapshot={'ha_connections': 0})
        assert result.get('optimization_started')
        recovery = remote._RECOVERY_THREAD
        assert evaluating.wait(5) and worker.is_alive()
        assert get('candidate', '/digest').text == digest(live.old)
        release.set()
        worker.join(3)
        assert deferred == [True] and status() == 'open_before_token'
    finally:
        release.set()
        finish.set()
        worker.join(3)
        if recovery:
            recovery.join(5)
    assert remote._RECOVERY_THREAD is None and not remote._state_connector('candidate')
    live.callback = None
    assert advance(live, 'token') == 0 and live.requests[0] == live.requests[1]


def test_waits_release_the_lane_without_accepting_a_late_token(live, monkeypatch):
    release = threading.Event()
    returned = threading.Event()

    def stall():
        with binding_admission.admitted('reset'), remote._connector_lifecycle(timeout=0):
            assert remote._RECOVERY_THREAD is None
        release.wait(2)
        returned.set()
    with pytest.raises(renew._Retry):
        advance(live, 'lost')
    live.monitor = renew.Monitor()  # startup replay must fit inside the short restore budget
    live.callback = stall
    monkeypatch.setattr(renew, '_RESTORE_SECONDS', .25)
    try:
        with pytest.raises(renew._Retry):
            advance(live, 'token')
        assert remote._RECOVERY_THREAD is None and runtime.pid_alive(live.pid)
    finally:
        release.set()
    assert returned.wait(2) and status() == 'open_before_token'
    live.callback = None
    advance(live, 'token')
    assert status() == 'open_after_token'


def test_done_survives_an_issuer_that_cannot_answer(live):
    # Seen twice in avibe.bot's own tests on 2027-01-01, cause unknown: the line stays, the same question is repeated.
    advance(live, 'token')
    advance(live)
    serving = remote._read_pid()
    for _ in range(3):
        with pytest.raises(renew._Retry):
            advance(live, 'unavailable')
        assert status() == 'open_after_token' and remote._read_pid() == serving and remote._RECOVERY_THREAD is None
        assert get('active', '/ready').json()['readyConnections'] == 4
    assert advance(live, 'finished') and status() == 'renewed'
    assert remote._read_pid() == serving and get('active', '/digest').text == digest(live.new)
    done = [r for r in live.requests if r['step'] == 'done']
    assert len(done) == 4 and len({(r['operation_id'], r['connector_id']) for r in done}) == 1


def test_no_done_sent_if_final_check_leaves_less_than_ten_seconds(live, monkeypatch):
    advance(live, 'token')
    advance(live)
    config = V2Config.load()
    operation = renew._id(renew._read(pairing_epoch(config)))
    survivor = get('active', '/ready').json()['connectorId']
    live.responses.append('finished')
    clock = SimpleNamespace(monotonic=lambda: 0)
    monkeypatch.setattr(renew, 'time', clock)

    def slow_check(end):
        clock.monotonic = lambda: end - 9
    with pytest.raises(renew._Retry):
        renew._exchange(config, operation, survivor, 30, slow_check)
    assert len(live.requests) == 1 and clock.monotonic() == 21


@pytest.mark.parametrize('lease_expires', [False, True])
def test_late_done_holds_lane_until_worker_exit_or_lease(live, monkeypatch, lease_expires):
    advance(live, 'token')
    advance(live)
    sent, release, returned = threading.Event(), threading.Event(), threading.Event()
    expired = []

    def stall():
        sent.set()
        release.wait(4)
        returned.set()

    def attempt():
        try:
            advance(live, 'finished')
        except renew._Deadline:
            expired.append(True)

    live.callback = stall
    assert (renew._CALL_SECONDS, renew._LEASE_SECONDS) == (30, 20)
    monkeypatch.setattr(renew, '_CALL_SECONDS', .4)
    monkeypatch.setattr(renew, '_SEND_MARGIN', .05)
    monkeypatch.setattr(renew, '_LEASE_SECONDS', .8 if lease_expires else 10)
    thread = threading.Thread(target=attempt)
    thread.start()
    try:
        assert sent.wait(2)
        thread.join(.5)
        with remote._connector_lifecycle(timeout=0):
            refusal = remote._reserve_recovery(threading.current_thread(), manual=True, emergency=False, now=time.time())
        assert refusal == 'route_optimization_evaluating' and thread.is_alive()
        if not lease_expires:
            release.set()
        thread.join(1)
        assert expired == [True] and remote._RECOVERY_THREAD is None
        assert returned.is_set() != lease_expires
    finally:
        release.set()
        thread.join(3)
    assert returned.wait(2) and status() == 'open_after_token'
    live.callback = None
    advance(live, 'finished')
    assert status() == 'renewed'


def _other_ui(home, address, values):
    # Fresh interpreter, not a fork of a threaded issuer or its in-memory locks.
    from vibe import api
    assert paths.get_config_path().is_relative_to(home) and address[0] == '127.0.0.1'
    system.REMOTE_ACCESS_SEALING_ENABLED = renew.ENABLED = True
    api.avault_supports_system_secrets = lambda: True
    api.avault_system_unseal = lambda key, *a, **kw: values[key]
    remote._validated_backend_proxy_url = lambda *_: None
    remote._resolve_pairing_backend_addresses = lambda *_: ()
    remote._validated_backend_connections = lambda *_: [http.client.HTTPConnection(*address, timeout=8)]
    config = V2Config.load()
    epoch = pairing_epoch(config)
    assert renew.Monitor()._advance(config, epoch, renew._read(epoch)) == 60


def test_overlapping_ui_processes_have_only_one_owner(live, tmp_path):
    advance(live, 'token')
    advance(live)
    config = V2Config.load()
    cloud = system.require_remote_access(config)
    values = {item.key: getattr(cloud, item.field).encode() for item in system.REMOTE_FIELDS}
    values[renew._OPERATION] = renew._opened(renew._read(pairing_epoch(config))['operation'])
    sent, release = threading.Event(), threading.Event()

    def stall_first():
        if not sent.is_set():
            sent.set()
            release.wait(6)
    live.callback = stall_first
    live.responses.extend(['not_finished', 'not_finished'])
    other = multiprocessing.get_context('spawn').Process(target=_other_ui, args=(tmp_path, live.address, values))
    other.start()
    try:
        assert sent.wait(10)
        with pytest.raises((renew._Retry, TimeoutError)):
            advance(live)
        assert other.is_alive() and [r['step'] for r in live.requests] == ['renew', 'done']
        assert not remote._reconcile_orphan_candidate_when_free(before_listen=True)
        with remote._connector_lifecycle(), pytest.raises(RuntimeError, match='remote_access_busy'):
            remote._start_candidate_connector(config, remote._resolve_binary(config), 'auto')
    finally:
        release.set()
        other.join(5)
        if other.is_alive():
            other.terminate()
            other.join(2)
    assert other.exitcode == 0 and advance(live) == 60


@pytest.mark.parametrize('changed', ['generation', 'journal'])
def test_reply_cannot_overwrite_a_competing_generation_or_operation(live, changed):
    def race():
        if changed == 'generation':
            remote.rotate_session_secret(V2Config.load())
        else:
            doc = json.loads(renew._path().read_bytes())
            doc['operation'] = renew._checked((doc['epoch'] + ':' + secrets.token_urlsafe(32)).encode())
            renew._path().write_text(json.dumps(doc))
    system.note_new_home()
    live.callback = race
    with pytest.raises(renew._Retry):
        advance(live, 'token')
    assert status() == 'open_before_token' and system.require_remote_access(V2Config.load()).tunnel_token == live.old
    assert live.pid == remote._read_pid()


@pytest.mark.parametrize('failure', ['offline', 'connect', 'journal'])
def test_unsent_operation_does_not_delay_restore_or_update_and_first_404_retires_it(live, monkeypatch, failure):
    def offline(*_):
        raise OSError('offline')

    write = renew.write_atomic

    def refuse_dispatch(path, text):
        if path == renew._path():
            raise OSError('disk full')
        return write(path, text)

    with monkeypatch.context() as patch:
        if failure == 'journal':
            patch.setattr(renew, 'write_atomic', refuse_dispatch)
        elif failure == 'connect':
            create = remote._validated_backend_connection

            def disconnected(*args):
                connection = create(*args)
                connection.connect = offline
                return connection
            patch.setattr(remote, '_validated_backend_connection', disconnected)
        else:
            patch.setattr(remote, '_validated_backend_connection', offline)
        with pytest.raises(renew._Retry):
            advance(live, 'missing_route')
    assert status() == 'none' and not renew._path().exists()
    assert not live.requests and remote._RECOVERY_THREAD is None
    assert system.require_remote_access(V2Config.load()).tunnel_token == live.old
    assert_no_courtesy_wait(monkeypatch)
    live.monitor = renew.Monitor()
    assert advance(live) == 86400 and len(live.requests) == 1
    assert not renew._path().exists() and remote._read_pid() == live.pid


def test_possible_dispatch_survives_restart_and_legacy_journals_wait(live, monkeypatch, capfd):
    from vibe import cli
    observed = []
    live.callback = lambda: observed.append(renew._before_token())
    with pytest.raises(renew._Retry):
        advance(live, 'lost')
    assert observed == [True]
    doc = json.loads(renew._path().read_bytes())
    doc['step'] = {'name': 'open_before_token'}  # Older journal: cannot prove the operation was never sent.
    renew._path().write_text(json.dumps(doc))
    live.monitor = renew.Monitor()
    assert renew._before_token() and advance(live, 'missing_route') == 600
    assert status() == 'asleep' and json.loads(renew._path().read_bytes())['step']['asleep'] is True
    monkeypatch.setattr(remote, 'live_direct_status', lambda *_: None)
    assert cli.cmd_remote_status(SimpleNamespace(json=True)) == 0
    assert json.loads(capfd.readouterr().out)['renewal'] == 'asleep'
    assert renew.reporting(V2Config.load(), {}, 'cloudflared_exited') == 'cloudflared_exited'
    assert_no_courtesy_wait(monkeypatch)
    assert advance(live, 'token') == 0 and status() == 'open_after_token'
    assert live.requests[0] == live.requests[1] == live.requests[2]


def test_issuer_silent_past_the_first_awake_hour_no_longer_delays_anything(live, monkeypatch):
    now = time.monotonic()
    clock = SimpleNamespace(monotonic=lambda: now, time=time.time)
    monkeypatch.setattr(renew, 'time', clock)
    with pytest.raises(renew._Retry):
        advance(live, 'lost')
    now += 3599
    assert renew._before_token()
    now += 2
    assert status() == 'open_before_token' and not renew._before_token()
    assert_no_courtesy_wait(monkeypatch)
    live.monitor = renew.Monitor()
    assert advance(live, 'token') == 0 and live.requests[0] == live.requests[1]


def test_asleep_survives_network_failure_but_not_a_non_404_answer(live):
    with pytest.raises(renew._Retry):
        advance(live, 'lost')
    assert advance(live, 'not_enabled') == 600 and status() == 'asleep'
    with pytest.raises(renew._Retry):
        advance(live, 'lost')
    assert status() == 'asleep' and not renew._before_token()
    with pytest.raises(renew._Retry):
        advance(live, 'unavailable')
    assert status() == 'open_before_token' and renew._before_token()


def test_candidate_slot_write_failure_does_not_strand_a_child_or_lane(live, monkeypatch):
    advance(live, 'token')
    write = runtime.write_json
    children = []

    def fail(path, state):
        if path == remote._state_path() and state.get('candidate'):
            children.append(state['candidate']['pid'])
            raise OSError('disk full')
        return write(path, state)
    with monkeypatch.context() as patch:
        patch.setattr(runtime, 'write_json', fail)
        with pytest.raises(OSError):
            advance(live)
    assert len(children) == 1 and not runtime.pid_alive(children[0]) and not remote._candidate_pid_path().exists()
    assert runtime.pid_alive(live.pid) and remote._RECOVERY_THREAD is None
    advance(live)
    assert not runtime.pid_alive(live.pid)


def test_interrupted_pid_publication_never_stops_the_promoted_child(live, monkeypatch):
    advance(live, 'token')
    write = Path.write_text

    def fail(path, *args, **kw):
        if path == remote._pid_path():
            raise OSError('interrupted')
        return write(path, *args, **kw)
    with monkeypatch.context() as patch:
        patch.setattr(Path, 'write_text', fail)
        with pytest.raises(OSError):
            advance(live)
    assert remote._state_connector('draining')['pid'] == live.pid
    remote._reconcile_connector_lifecycle()
    assert get('active', '/digest').text == digest(live.new)
    assert remote._read_pid() != live.pid and not runtime.pid_alive(live.pid)
    assert not remote._candidate_pid_path().exists()
    advance(live, 'finished')
    assert status() == 'renewed'


def test_one_unreadable_look_does_not_end_a_healthy_trial(live, monkeypatch):
    # The child was identified at spawn. Its first look in the trial reads nothing.
    advance(live, 'token')
    command = runtime.get_process_command
    hidden = []

    def unreadable_once(pid):
        if not hidden and pid == (remote._state_connector('candidate') or {}).get('pid'):
            hidden.append(pid)
            return None
        return command(pid)

    monkeypatch.setattr(runtime, 'get_process_command', unreadable_once)
    assert advance(live) == 0
    assert hidden == [remote._read_pid()] and get('active', '/digest').text == digest(live.new)
    assert not runtime.pid_alive(live.pid) and not remote._candidate_pid_path().exists()


@pytest.mark.parametrize('end', ['dead', 'replaced'])
def test_trial_that_ends_early_names_its_reason(live, monkeypatch, caplog, end):
    advance(live, 'token')
    children = []

    def leave(record):
        # Called from the trial's own first look at the old line.
        children.append(remote._state_connector('candidate'))
        if end == 'dead':
            psutil.Process(children[0]['pid']).kill()
            wait_for(lambda: not runtime.pid_alive(children[0]['pid']))
        else:
            remote._replace_state_connector('candidate', {**children[0], 'pin_attempt': 'another owner'})
        return False

    monkeypatch.setattr(renew, '_down', leave)
    monkeypatch.setattr(renew, '_ready', lambda *a: (_ for _ in ()).throw(renew._Retry()))
    with caplog.at_level('INFO', logger='vibe.tunnel_renewal'), pytest.raises(renew._Retry):
        advance(live)
    expected = 'process=dead slot=same' if end == 'dead' else 'process=cloudflared slot=changed'
    assert [r.getMessage() for r in caplog.records if r.name == 'vibe.tunnel_renewal'] == [
        'Tunnel renewal trial ended early: ' + expected]
    assert len(children) == 1 and not runtime.pid_alive(children[0]['pid']) and runtime.pid_alive(live.pid)


def test_full_disk_at_both_pid_writes_leaves_stale_primary_pid(live, monkeypatch):
    advance(live, 'token')
    failed = []

    def refuse(write):
        def fail(path, *args, **kw):
            if path == remote._pid_path():
                failed.append(int(args[0]))
                raise OSError('disk full')
            return write(path, *args, **kw)
        return fail

    try:
        with monkeypatch.context() as patch:
            patch.setattr(Path, 'write_text', refuse(Path.write_text))
            patch.setattr(renew, 'write_atomic', refuse(renew.write_atomic))
            with pytest.raises(OSError):
                advance(live)
        promoted = remote._state_connector('active')['pid']
        assert failed == [promoted, promoted] and promoted != live.pid
        remote._reconcile_connector_lifecycle()
        assert remote._read_pid() == live.pid and not runtime.pid_alive(live.pid)
        assert runtime.pid_alive(promoted) and get('active', '/digest').text == digest(live.new)
        # An ordinary Start after the disk recovers trusts the stale primary PID.
        assert remote.start()['started']
        assert remote._read_pid() != promoted and runtime.pid_alive(promoted)
        assert all((remote._state_connector(slot) or {}).get('pid') != promoted for slot in ('active', 'candidate', 'draining'))
    finally:
        for pid in set(failed):
            if runtime.pid_alive(pid):
                runtime.stop_pid(pid, timeout=2)


def test_recheck_before_spawn_preserves_a_competing_child(live, monkeypatch):
    advance(live, 'token')
    lane = renew._lane
    children = []

    @contextmanager
    def race(config, doc, request):
        with lane(config, doc, request):
            # A different process published between the reservation and taking L again.
            with remote._connector_lifecycle():
                children.append(remote._start_candidate_connector(config, remote._resolve_binary(config), 'auto', renewal=True))
            yield
    monkeypatch.setattr(renew, '_lane', race)
    try:
        with pytest.raises(renew._Retry):
            advance(live)
        pid, url = children[0]
        wait_for(lambda: remote._connector_ready_now(pid, url))
        assert remote._state_connector('candidate')['pid'] == pid and remote._read_pid() == live.pid
        assert live.probes == 0
    finally:
        for pid, url in children:
            if runtime.pid_alive(pid):
                runtime.stop_pid(pid, timeout=2)
            remote._discard_candidate_connector(pid, expected_url=url)


def test_other_lane_owner_is_never_displaced_while_the_operation_is_open(live, monkeypatch):
    advance(live, 'token')
    with monkeypatch.context() as patch:
        owner = threading.Thread()
        patch.setattr(remote, '_RECOVERY_THREAD', owner)
        with pytest.raises(renew._Retry):
            advance(live)
        assert remote._RECOVERY_THREAD is owner and not remote._state_connector('candidate')
    advance(live)
    assert live.probes == 1


@pytest.mark.asyncio
async def test_candidate_is_remote_to_the_actual_origin_check(live, monkeypatch):
    from tests.test_ui_connector_origin import _listener, joined_origin_scans
    advance(live, 'token')
    observed = []
    with joined_origin_scans(monkeypatch):
        async with _listener() as listener:
            def visit():
                observed.append(get('candidate', f'/origin/{listener.base_url.port}').json())
                return get('candidate', '/visit')
            live.visit = visit
            await asyncio.to_thread(advance, live)
    code, text = observed[0]
    assert code == 503 and json.loads(text)['error'] == 'remote_access_host_mismatch'


@pytest.mark.parametrize('leftover', [False, True])
def test_another_pairing_retires_an_open_operation_and_fences_its_late_reply(live, monkeypatch, leftover):
    from tests.test_remote_access_vibe_cloud import _pair_redeem_response
    import ipaddress
    monkeypatch.setattr(remote, '_resolve_pairing_backend_addresses', lambda *a: (ipaddress.ip_address('93.184.216.34'),))
    monkeypatch.setattr(remote, '_json_request', lambda *a, **kw: _pair_redeem_response())
    monkeypatch.setattr(remote, '_stop_direct_lifecycle_before_pairing_discard', lambda *a: None)
    system.note_new_home()
    results = []
    if leftover:
        unlink = Path.unlink

        def refuse(path, *args, **kwargs):
            if path == renew._path():
                raise PermissionError
            return unlink(path, *args, **kwargs)
        monkeypatch.setattr(Path, 'unlink', refuse)

    def pair():
        remote.stop()
        results.append(remote.pair('vrp_test', 'https://backend.test')['ok'])
    live.callback = pair
    with pytest.raises(renew._Retry):
        advance(live, 'token')
    assert results == [True] and renew._path().exists() is leftover
    assert status() == 'none' and not renew._before_token()
    assert system.require_remote_access(V2Config.load()).instance_secret == 'new-instance-secret'


def test_backup_does_not_copy_the_operation_or_its_envelope(live):
    from config import v2_config
    from storage import backups, importer
    with pytest.raises(renew._Retry):
        advance(live, 'lost')
    copies = [v2_config._backup_config_file(paths.get_config_path(), 'fixture'), importer._backup_json_state(paths.get_state_dir()),
              backups.create_sqlite_migration_backup(paths.get_sqlite_state_path())]
    files = [f for copy in copies for f in ([copy] if copy.is_file() else [p for p in copy.rglob('*') if p.is_file()])]
    assert len(files) >= 3 and not any(f.name == 'renewal.json' for f in files)
    operation = json.loads(renew._path().read_bytes())['operation']['id'].encode()
    assert all(operation not in item.read_bytes() for item in files)


@pytest.mark.parametrize('skew', [-604800, 604800])
def test_competing_starts_use_the_stored_generation_after_clock_jump(live, monkeypatch, skew):
    old = V2Config.load()
    binary = remote._resolve_binary(old)
    advance(live, 'token')
    config = V2Config.load()
    with remote._connector_lifecycle():
        with pytest.raises(RuntimeError, match='remote_access_busy'):
            remote._start_candidate_connector(config, binary, 'auto')
        monkeypatch.setattr(renew, 'time', SimpleNamespace(time=lambda: time.time() + skew, monotonic=time.monotonic))
        with pytest.raises(RuntimeError, match='remote_access_settings_changed'):
            remote._start_candidate_connector(old, binary, 'auto')
        pid, url = remote._start_candidate_connector(config, binary, 'auto')
    wait_for(lambda: remote._connector_ready_now(pid, url))
    prior = remote._promote_candidate_connector(pid)
    assert remote._drain_tracked_connector(prior)
    assert remote._read_state()['tunnel_token_sha256'] == get('active', '/digest').text == digest(live.new)
    advance(live, 'finished')
    assert status() == 'renewed' and live.probes == 0


def test_interrupted_candidate_is_reconciled_before_solo_start(live):
    advance(live, 'token')
    config = V2Config.load()
    with remote._connector_lifecycle():
        pid, url = remote._start_candidate_connector(config, remote._resolve_binary(config), 'auto', renewal=True)
    wait_for(lambda: remote._connector_ready_now(pid, url))
    assert runtime.stop_pid(live.pid, timeout=2)
    assert remote._reconcile_orphan_candidate_when_free(before_listen=True)
    assert remote.restore_connector()['ok'] and remote._read_pid() == pid
    assert not remote._state_connector('candidate') and not remote._candidate_pid_path().exists()
    advance(live, 'finished')
    assert status() == 'renewed' and live.probes == 0


def test_restore_without_a_monitor_uses_what_is_stored(live, monkeypatch):
    with pytest.raises(renew._Retry):
        advance(live, 'lost')
    assert remote.stop_connector()['ok']
    monkeypatch.setattr(renew, '_RESTORE_SECONDS', .2)
    start = time.monotonic()
    assert remote.restore_connector()['ok']
    assert time.monotonic() - start >= .2 and len(live.requests) == 1
    assert get('active', '/digest').text == digest(live.old)


@pytest.mark.parametrize('collision', ['none', 'dispatch', 'commit'])
def test_restore_only_waits_for_the_monitors_replay_then_uses_what_is_stored(live, monkeypatch, collision):
    with pytest.raises(renew._Retry):
        advance(live, 'lost')
    assert remote.stop_connector()['ok']
    live.responses.append('token')
    monitor = renew.Monitor()
    config = V2Config.load()
    lifecycle, wait = remote._connector_lifecycle, renew.wait_before_restore
    busy, release = threading.Event(), threading.Event()

    @contextmanager
    def ordered(**kwargs):
        try:
            with lifecycle(**kwargs):
                if not kwargs and not busy.is_set() and collision != 'none':
                    # Restore owns L for its first look at saved intent.
                    if collision == 'dispatch':
                        monitor.tick(config, {}, None)
                    else:
                        release.set()  # The peer can now return the token.
                    assert busy.wait(5)
                yield
        except remote._ConnectorLifecycleBusy:
            busy.set()
            raise

    def after_intent():
        if collision == 'none':
            monitor.tick(config, {}, None)
        wait()

    monkeypatch.setattr(remote, '_connector_lifecycle', ordered)
    monkeypatch.setattr(renew, 'wait_before_restore', after_intent)
    # A normal backoff must not rescue a missed replay at the grace boundary.
    monkeypatch.setattr(monitor.wake, 'wait', lambda delay: monitor.stop.wait(15))
    try:
        if collision == 'commit':
            live.callback = lambda: release.wait(5)
            monitor.tick(config, {}, None)
            wait_for(lambda: len(live.requests) == 2)
        assert remote.restore_connector()['ok']
        assert get('active', '/digest').text == digest(live.new)
        assert len(live.requests) == 2 and live.requests[0] == live.requests[1]
    finally:
        release.set()
        monitor.close()
        if monitor.worker:
            monitor.worker.join(5)


@pytest.mark.parametrize('outcome', ['deadline', 'stop'])
def test_busy_replay_yields_to_pairing_and_cannot_outlast_restore(live, monkeypatch, outcome):
    with pytest.raises(renew._Retry):
        advance(live, 'lost')
    assert remote.stop_connector()['ok']
    monitor = renew.Monitor()
    start = now = time.monotonic()
    gap, resume = threading.Event(), threading.Event()
    attempts, pauses = [], []
    admitted = binding_admission.admitted

    def observe(kind):
        if kind == 'credential_migration':
            attempts.append(now)
        return admitted(kind)

    def pause(delay):
        pauses.append(delay)
        if len(pauses) == 2:
            gap.set()
            resume.wait(5)
        return monitor.stop.is_set()

    def restore_sleep(seconds):
        nonlocal now
        now += seconds

    monkeypatch.setattr(binding_admission, 'admitted', observe)
    monkeypatch.setattr(monitor.stop, 'wait', pause)
    monkeypatch.setattr(renew, 'time', SimpleNamespace(monotonic=lambda: now, time=time.time, sleep=restore_sleep))
    try:
        with remote._connector_lifecycle():
            monitor.tick(V2Config.load(), {}, None)
            assert gap.wait(5)
            with binding_admission.admitted('pairing'):
                assert len(attempts) == 2
            if outcome == 'deadline':
                # Only restore advances the clock; the replay wakes at its original deadline.
                assert remote.restore_connector()['ok'] and now == start + 5
                assert get('active', '/digest').text == digest(live.old)
            else:
                monitor.close()
            resume.set()
            wait_for(lambda: monitor.attempt == 1)
            assert attempts == [start, start] and pauses == [.1, .1]
            assert len(live.requests) == 1 and status() == 'open_before_token'
    finally:
        resume.set()
        monitor.close()
        monitor.worker.join(5)


def test_service_update_wait_is_bounded_and_ends_at_commit(live, monkeypatch):
    from config.v2_config import UpdateConfig
    from core.update_checker import UpdateChecker
    from vibe import api

    with pytest.raises(renew._Retry):
        advance(live, 'lost')
    elapsed = 0
    installs = []

    async def sleep(seconds):
        nonlocal elapsed
        elapsed += seconds
        assert elapsed <= 600

    def install(*a, **kw):
        installs.append(elapsed)
        return {'ok': True, 'message': 'test', 'restarting': False}

    monkeypatch.setattr(renew, 'time', SimpleNamespace(time=time.time, monotonic=lambda: elapsed))
    monkeypatch.setattr(renew, 'asyncio', SimpleNamespace(to_thread=asyncio.to_thread, sleep=sleep))
    monkeypatch.setattr(api, 'do_upgrade', install)
    checker = UpdateChecker(SimpleNamespace(), UpdateConfig())
    asyncio.run(checker._perform_update('test'))
    assert installs == [600]
    advance(live, 'token')
    asyncio.run(checker._perform_update('test'))
    assert installs == [600, 600]


def test_backoff_and_reporting_use_awake_time_not_lid_closed_time(live, monkeypatch):
    from vibe import connection_settings
    with pytest.raises(renew._Retry):
        advance(live, 'lost')
    doc = json.loads(renew._path().read_bytes())
    doc['started_at'] -= 3601
    renew._path().write_text(json.dumps(doc))
    config = V2Config.load()
    monitor = live.monitor
    assert [monitor._backoff() for _ in range(6)] == [5, 10, 20, 40, 60, 60]
    monitor.awake_from = time.monotonic() - 3601
    assert monitor._backoff() == 600
    quality = {'ha_connections': 0, 'state': 'degraded'}
    current = {'tunnel_quality': quality}
    assert renew.reporting(config, current, 'cloudflared_exited') == 'cloudflared_exited'
    monitor.epoch = pairing_epoch(config)
    monitor.last_tick = connection_settings.suspend_elapsed() - 7200
    live.responses.append('unavailable')
    monitor.tick(config, live.active, None)
    try:
        wait_for(lambda: len(live.requests) == 2)
        assert renew.reporting(config, current, 'cloudflared_exited') is None
        assert current['tunnel_quality']['state'] == 'recovering' and quality['state'] == 'degraded'
        assert renew.reporting(config, current, 'cloudflared_install_failed') == 'cloudflared_install_failed'
    finally:
        monitor.close()
        monitor.worker.join(3)
