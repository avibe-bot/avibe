"""Observe launches, not configuration or the last attempted replacement."""
import json
import os
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from config import paths
from core.process_isolation import PROCESS_HOME_ENV
from tests.test_remote_access_vibe_cloud import _config
from vibe import connector_policy, remote_access as remote, runtime


@pytest.fixture
def serving(tmp_path, monkeypatch):
    config = _config()
    monkeypatch.setenv('AVIBE_HOME', str(tmp_path))
    monkeypatch.setenv('VIBE_UI_PORT', '5013')
    binary = paths.get_runtime_dir() / 'cloudflared' / 'versions' / '2026.10.3' / 'darwin-arm64' / 'fixture' / 'cloudflared'
    binary.parent.mkdir(parents=True)
    binary.write_bytes(b'fixture')
    info = binary.stat()
    live = {}

    def slot(pid, port, outcome):
        process = SimpleNamespace(
            _proc=SimpleNamespace(exe=lambda: str(binary)),
            cmdline=lambda: [str(binary), 'tunnel', '--metrics', f'127.0.0.1:{port}', '--no-autoupdate', 'run'],
            environ=lambda: {PROCESS_HOME_ENV: str(tmp_path.resolve())},
            net_connections=lambda kind: [SimpleNamespace(status='LISTEN', laddr=('127.0.0.1', port))],
            token=f'birth-{pid}',
        )
        live[pid] = process
        return {'pid': pid, 'started_at': 10.0, 'metrics_url': f'http://127.0.0.1:{port}', 'network_policy': {
            'version': 1, 'state': outcome, 'ui_port': 5013, 'start': process.token,
            'binary': str(binary), 'device': info.st_dev, 'inode': info.st_ino,
        }}

    state = {'pid': 41, 'binary_path': str(binary), 'active': slot(41, 5151, 'applied'),
             'candidate': None, 'draining': None}
    remote._pid_path().write_text('41')
    runtime.write_json(remote._state_path(), state)
    monkeypatch.setattr(remote, '_cloudflared_pid_state', lambda pid: 'cloudflared' if pid in live else 'dead')
    monkeypatch.setattr(remote, '_resolve_binary', lambda config: str(binary))
    monkeypatch.setattr(remote, '_version', lambda binary: 'fixture')
    monkeypatch.setattr(remote, '_local_ui_healthy', lambda config: True)
    monkeypatch.setattr(remote, '_observed_cloudflared_origin_service', lambda: None)
    monkeypatch.setattr(remote, 'tunnel_quality_snapshot', lambda: {'schema_version': 2, 'state': 'healthy'})
    monkeypatch.setattr(runtime, 'process_start_token', lambda pid: live[pid].token)
    original = remote.psutil.Process
    monkeypatch.setattr(remote.psutil, 'Process', lambda pid=None: live[pid] if pid in live else original(pid))
    return SimpleNamespace(config=config, state=state, live=live, slot=slot, binary=binary)


@pytest.mark.parametrize('change', ['none', 'unprotected', 'reuse', 'file', 'image', 'home', 'command', 'socket',
                                   'unreadable', 'port', 'slot', 'birth_during_read', 'untracked', 'broken_pid',
                                   'unknown_version', 'legacy'])
def test_policy_report_is_bound_to_the_live_listener_and_slot(serving, monkeypatch, change):
    process = serving.live[41]
    receipt = serving.state['active']['network_policy']
    if change == 'unprotected':
        receipt['state'] = 'unprotected'
    elif change == 'reuse':
        process.token = 'different'
    elif change == 'file':
        serving.binary.rename(serving.binary.with_suffix('.old'))
        serving.binary.write_bytes(b'replacement')
    elif change == 'image':
        process._proc.exe = lambda: '/different/cloudflared'
    elif change == 'home':
        process.environ = lambda: {PROCESS_HOME_ENV: '/different'}
    elif change == 'command':
        process.cmdline = lambda: [str(serving.binary), 'tunnel', '--metrics', '127.0.0.1:5152', 'run']
    elif change == 'socket':
        process.net_connections = lambda kind: [SimpleNamespace(status='LISTEN', laddr=('0.0.0.0', 5151))]
    elif change == 'unreadable':
        def denied(kind):
            raise remote.psutil.AccessDenied(41)
        process.net_connections = denied
    elif change == 'port':
        monkeypatch.setenv('VIBE_UI_PORT', '5014')
    elif change in ('slot', 'birth_during_read'):
        def raced(kind):
            if change == 'slot':
                runtime.write_json(remote._state_path(), {**serving.state, 'active': serving.slot(42, 5152, 'applied')})
            else:
                process.token = 'different'
            return [SimpleNamespace(status='LISTEN', laddr=('127.0.0.1', 5151))]
        process.net_connections = raced
    elif change == 'untracked':
        remote._candidate_pid_path().write_text('43')
    elif change == 'broken_pid':
        remote._candidate_pid_path().write_text('invalid')
    elif change == 'legacy':
        serving.state['active'].pop('network_policy')
    elif change == 'unknown_version':
        receipt['version'] = 2
    runtime.write_json(remote._state_path(), serving.state)
    result = remote.runtime_status_payload(serving.config)
    assert result['tunnel_running'] is True
    assert result['tunnel_quality'] == {'schema_version': 2, 'state': 'healthy'}
    wanted = {'none': 'applied', 'unprotected': 'unprotected'}.get(change, 'unknown')
    assert result.get('network_policy') == {'schema_version': 1, 'state': wanted}


@pytest.mark.parametrize('slot', ['candidate', 'draining'])
@pytest.mark.parametrize('change', ['dead', 'missing_marker', 'unverified_spare'])
def test_sole_spare_keeps_its_own_policy_after_active_exit(serving, slot, change):
    serving.live.pop(41)
    serving.state[slot] = serving.slot(42, 5152, 'unprotected')
    if slot == 'candidate':
        remote._candidate_pid_path().write_text('42')
    if change == 'missing_marker':
        remote._pid_path().unlink()
    if change == 'unverified_spare':
        serving.live[42].token = 'different'
    runtime.write_json(remote._state_path(), serving.state)

    report = remote.runtime_status_payload(serving.config)
    assert report['tunnel_running'] is False
    assert report.get('network_policy') == {
        'schema_version': 1, 'state': 'unknown',
        slot: 'unknown' if change == 'unverified_spare' else 'unprotected',
    }


def test_promotion_moves_the_report_and_does_not_hide_a_second_process(serving, monkeypatch):
    serving.state['candidate'] = serving.slot(42, 5152, 'unprotected')
    runtime.write_json(remote._state_path(), serving.state)
    remote._candidate_pid_path().write_text('42')
    monkeypatch.setattr(remote, '_connector_ready_now', lambda pid, url: True)
    monkeypatch.setattr(remote.V2Config, 'load', lambda: serving.config)
    monkeypatch.setattr(remote.tunnel_renewal, 'promoted', lambda *args: None)
    assert remote.status(serving.config).get('network_policy') == {
        'schema_version': 1, 'state': 'applied', 'candidate': 'unprotected'}
    remote._promote_candidate_connector(42)
    assert remote.runtime_status_payload(serving.config)['network_policy'] == {
        'schema_version': 1, 'state': 'unprotected', 'draining': 'applied'}


@pytest.mark.parametrize('change', ['none', 'local_failure', 'port', 'legacy', 'old_version', 'wrong_slot', 'promoted'])
def test_reuse_compares_the_serving_launch_with_the_effective_listener(serving, monkeypatch, change):
    from vibe import connector_policy

    monkeypatch.setattr(connector_policy, 'platform', 'darwin', raising=False)
    binary = str(serving.binary)
    serving.config.remote_access.vibe_cloud.tunnel_token = 'fixture'
    # The saved request still matches what was asked for, even when the slot
    # moved by itself or predates the policy. It cannot stand in for the slot.
    serving.state.update(remote._runtime_signature(serving.config, binary))
    receipt = serving.state['active']['network_policy']
    if change == 'local_failure':
        receipt['state'] = 'unprotected'
    elif change == 'port':
        monkeypatch.setenv('VIBE_UI_PORT', '5014')
    elif change == 'legacy':
        serving.state['active'].pop('network_policy')
    elif change == 'old_version':
        receipt['version'] = 0
    elif change == 'wrong_slot':
        serving.state['active']['pid'] = 42
    elif change == 'promoted':
        serving.state['draining'] = serving.state['active']
        serving.state['active'] = serving.slot(42, 5152, 'applied')
        serving.state['active']['network_policy']['ui_port'] = 5014
        serving.state['pid'] = 42
        remote._pid_path().write_text('42')
        monkeypatch.setenv('VIBE_UI_PORT', '5014')
    runtime.write_json(remote._state_path(), serving.state)
    actual = remote._running_signature(remote._read_pid())
    desired = remote._runtime_signature(serving.config, binary)
    assert (actual == desired) is (change in ('none', 'local_failure', 'promoted'))


@pytest.mark.parametrize('platform', ['linux', 'win32', 'darwin'])
def test_only_managed_macos_launches_depend_on_the_ui_port(serving, monkeypatch, platform):
    from vibe import connector_policy

    monkeypatch.setattr(connector_policy, 'platform', platform, raising=False)
    binary = str(serving.binary)
    serving.config.remote_access.vibe_cloud.tunnel_token = 'fixture'
    if platform == 'darwin':
        serving.config.remote_access.vibe_cloud.cloudflared_path = binary
        serving.binary.chmod(0o700)
    before = remote._runtime_signature(serving.config, binary)
    monkeypatch.setenv('VIBE_UI_PORT', '5014')
    assert remote._runtime_signature(serving.config, binary) == before


@pytest.mark.parametrize(('status', 'error'), [(401, 'invalid_device_secret'), (422, 'other'), (503, 'invalid_request')])
def test_policy_never_retries_a_transport_or_authentication_failure(monkeypatch, status, error):
    calls = []

    def reject(url, payload, timeout):
        calls.append(payload)
        raise remote.BackendRequestError(status, {'error': error})

    monkeypatch.setattr(remote, '_json_request', reject)
    with pytest.raises(remote.BackendRequestError) as caught:
        remote._post_runtime_status('https://refused.invalid', {'network_policy': {'state': 'unknown'}})
    assert caught.value.status == status
    assert len(calls) == 1


@pytest.mark.parametrize('guest', [True, False])
def test_older_receiver_keeps_the_heartbeat_and_supported_fields(monkeypatch, guest):
    attempts = []
    baseline = {'event': 'heartbeat', 'tunnel_running': True, 'tunnel_quality': {'schema_version': 2}}
    policy = {'network_policy': {'schema_version': 1, 'state': 'unprotected'}}
    capability = {'guest_pass_generation_bound': True}

    def receive(url, payload, timeout):
        attempts.append(dict(payload))
        if 'network_policy' in payload or (not guest and 'guest_pass_generation_bound' in payload):
            raise remote.BackendRequestError(422, {'error': 'invalid_request'})
        return {'ok': True}

    monkeypatch.setattr(remote, '_json_request', receive)
    monkeypatch.setattr(remote, '_legacy_guest_pass_status_url', None)
    monkeypatch.setattr(remote, '_legacy_policy_status_url', None, raising=False)
    for _ in range(2):
        assert remote._post_runtime_status('https://receiver.invalid', baseline | policy)['ok']
    assert attempts == [baseline | policy | capability, baseline | capability] + (
        [baseline | capability] if guest else [baseline, baseline])


@pytest.fixture
def launch(serving, monkeypatch):
    """Use real pipes and owned-process rollback, with only the OS child simulated."""
    if os.name != 'posix':
        pytest.skip('POSIX child pipes')
    monkeypatch.setattr(connector_policy, 'platform', 'darwin')
    monkeypatch.setattr('platform.mac_ver', lambda: ('26.6.2', (), 'arm64'))
    monkeypatch.setattr(remote.tunnel_renewal, '_metrics', lambda *args: b'{}')
    monkeypatch.setattr(remote.psutil, 'net_if_stats', lambda: {'test0': SimpleNamespace(isup=True)})
    monkeypatch.setattr(remote.psutil, 'net_if_addrs', lambda: {
        'test0': [SimpleNamespace(family=remote.socket.AF_INET, address='192.0.2.10')],
    })
    monkeypatch.setenv('UNRELATED_PARENT_VALUE', 'not-for-the-connector')
    serving.config.remote_access.vibe_cloud.tunnel_token = 'synthetic-child-only'
    serving.config.remote_access.vibe_cloud.edge_ip_version = '4'
    serving.config.save()
    serving.binary.chmod(0o700)
    monkeypatch.setattr(remote, '_allocate_metrics_url', lambda: 'http://127.0.0.1:5152')
    monkeypatch.setattr(remote, '_report_runtime_status_async', lambda *a, **k: None)
    monkeypatch.setattr(remote, '_ensure_cloudflared_pin', lambda *a: None)
    monkeypatch.setattr(remote, '_retire_legacy_cloudflared', lambda *a: None)
    monkeypatch.setattr(remote, '_initial_connector_protocol', lambda config: 'quic')
    monkeypatch.setattr(remote.tunnel_renewal, 'candidate_hash', lambda *a, **kw: 'candidate-identity')
    monkeypatch.setattr(runtime, '_spawn_runtime_log_sinks', lambda *a: tuple(
        SimpleNamespace(stdin=open(os.devnull, 'wb')) for _ in range(2)))
    monkeypatch.setattr(runtime, 'get_working_dir', lambda: serving.binary.parent)
    child = SimpleNamespace(reply=b'A', defect=None, attempts=[], reaped=[], admitted=[], fds=[], pid=42,
                            before_exec=None, during_exec=None)
    command = remote._connector_command(str(serving.binary), 'http://127.0.0.1:5152')

    class Process:
        returncode = None

        def __init__(self, argv, **kw):
            assert argv[:4] == [sys.executable, '-I', '-S', '-B']
            fallback = argv[4] == '-c'
            if fallback:
                argv = [*argv[:4], *argv[5:]]
            else:
                assert Path(argv[4]) == Path(connector_policy.__file__).with_name('connector_macos.py')
            assert argv[7:] == ['5013', *command]
            self.pid = child.pid
            self.fallback = fallback
            result, permit = map(int, argv[5:7])
            assert set(kw['pass_fds']) == {result, permit} and kw['close_fds']
            child.fds.extend(kw['pass_fds'])
            assert kw['env'][PROCESS_HOME_ENV] == str(paths.physical_home(paths.get_vibe_remote_dir()))
            assert kw['env']['TUNNEL_TOKEN'] == 'synthetic-child-only'
            assert set(kw['env']) == {PROCESS_HOME_ENV, 'TUNNEL_TOKEN', 'TUNNEL_TRANSPORT_PROTOCOL', 'TUNNEL_EDGE_IP_VERSION'}
            child.attempts.append(kw['env']['TUNNEL_TRANSPORT_PROTOCOL'])
            self.gate = os.dup(permit)
            os.set_blocking(self.gate, False)
            serving.slot(self.pid, 5152, 'applied')
            self.pipe = os.dup(result) if not fallback and child.defect in ('timeout', 'lost_exec') else None
            if fallback:
                os.write(result, b'U')
            elif child.defect != 'timeout':
                os.write(result, child.reply)
            if child.defect == 'gone':
                os.close(self.gate)
                self.gate = None
            if child.before_exec:
                child.before_exec(self.pid)

        def poll(self):
            if self.gate is not None:
                try:
                    self._gate()
                except BlockingIOError:
                    pass
            return self.returncode

        def _gate(self):
            if self.gate is None:
                return
            data = os.read(self.gate, 2)
            os.close(self.gate)
            self.gate = None
            if data:
                assert data == b'G'
                child.admitted.append(self.pid)
                if child.during_exec:
                    child.during_exec(self.pid)
                if child.defect == 'birth':
                    serving.live[self.pid].token = 'reused'
                elif child.defect == 'image':
                    serving.live[self.pid]._proc.exe = lambda: '/not-the-connector'
                elif child.defect == 'exited' and not self.fallback:
                    self.returncode = 1

        def kill(self):
            try:
                self._gate()
            except BlockingIOError:
                os.close(self.gate)
                self.gate = None
            if self.pipe is not None:
                os.close(self.pipe)
            serving.live.pop(self.pid, None)

        def wait(self, timeout):
            self.returncode = -9
            child.reaped.append(self.pid)

    monkeypatch.setattr(runtime, 'subprocess', SimpleNamespace(Popen=Process))
    yield child
    for fd in child.fds:
        with pytest.raises(OSError):
            os.fstat(fd)


@pytest.mark.skipif(os.name != 'posix', reason='descriptor inheritance')
@pytest.mark.parametrize('permit,expected', [(b'G', 23), (b'', 4), (b'X', 4)])
def test_independent_ordinary_launcher_still_needs_the_publication_gate(tmp_path, permit, expected):
    # The simulated process cannot expose a wrong -c argv offset, an inherited
    # pipe or an unconditional exec when the installed policy script is absent.
    result, reply = os.pipe()
    gate, release = os.pipe()
    try:
        probe = ('import os, sys\n'
                 'for fd in sys.argv[1:]:\n'
                 '    try: os.fstat(int(fd))\n'
                 '    except OSError: continue\n'
                 '    sys.exit(24)\n'
                 'sys.exit(23)')
        argv = [sys.executable, '-I', '-S', '-B', '-c', connector_policy._ORDINARY_GATE,
                str(reply), str(gate), '5013', sys.executable, '-I', '-S', '-B', '-c', probe, str(reply), str(gate)]
        child = subprocess.Popen(argv, cwd=tmp_path, env={}, pass_fds=(reply, gate), stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            os.close(reply)
            reply = None
            assert connector_policy._receive(result, connector_policy.time.monotonic() + 5) == b'U'
            assert child.poll() is None
            if permit:
                os.write(release, permit)
            os.close(release)
            release = None
            assert child.wait(timeout=5) == expected
            assert os.read(result, 1) == b''
        finally:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=5)
    finally:
        for fd in (result, reply, gate, release):
            if fd is not None:
                os.close(fd)


def test_handover_uses_one_fifteen_second_budget_for_both_reads(serving, launch, monkeypatch):
    deadlines = []
    receive = connector_policy._receive

    def observe(fd, deadline):
        deadlines.append(deadline)
        return receive(fd, deadline)

    monkeypatch.setattr(connector_policy, '_receive', observe)
    before = connector_policy.time.monotonic()
    remote._start_candidate_connector(serving.config, str(serving.binary), 'http2')
    assert len(deadlines) == 2 and deadlines[0] == deadlines[1]
    assert before + 15 <= deadlines[0] <= connector_policy.time.monotonic() + 15


@pytest.mark.parametrize('reply', [b'A', b'U'])
def test_managed_start_reports_the_same_process_even_after_a_local_refusal(serving, launch, reply, monkeypatch):
    remote._pid_path().unlink()
    remote._state_path().unlink()
    launch.reply = reply
    monkeypatch.setattr(remote, '_wait_connector_ready', lambda *a, **kw: True)
    if reply == b'U':
        for _ in range(2):
            assert not remote.start(serving.config)['ok'] and not launch.admitted
    result = remote.start(serving.config)
    assert result['ok'] and result['pid'] == 42
    assert launch.admitted == [42]
    assert launch.reaped == ([42] * 3 if reply == b'U' else [])
    expected = 'applied' if reply == b'A' else 'unprotected'
    assert result['network_policy']['state'] == expected
    if reply == b'U':
        assert result['network_policy']['reason'] == 'launcher'
    assert remote._state_connector('active')['network_policy']['start'] == 'birth-42'
    assert remote.runtime_status_payload(serving.config)['network_policy']['state'] == expected
    assert remote.start(serving.config)['started'] is False
    assert launch.attempts == ['quic'] * (4 if reply == b'U' else 1)


@pytest.mark.parametrize('event', ['new_os', 'new_pin', 'new_rule', 'unreadable', 'write_error', 'ordinary'])
def test_one_registration_keeps_this_os_protected_across_restarts(serving, launch, monkeypatch, event):
    path = paths.get_state_dir() / 'connector-macos-26.6.2.json'
    active = serving.state['active']
    with monkeypatch.context() as m:
        m.setattr(remote.tunnel_renewal, '_metrics', lambda *a: b'{"status":200,"readyConnections":1}')
        if event == 'write_error':
            m.setattr(connector_policy, 'write_atomic', lambda *a, **k: (_ for _ in ()).throw(OSError()))
        assert connector_policy.registration(active) is True
    if event == 'write_error':
        assert not path.exists()
    else:
        assert json.loads(path.read_bytes()) == {'binary_version': '2026.10.3', 'policy_version': 1}
    remote._pid_path().unlink()
    remote._state_path().unlink()
    if event == 'new_os':
        monkeypatch.setattr('platform.mac_ver', lambda: ('26.7', (), 'arm64'))
    elif event == 'new_pin':
        serving.binary.unlink()
        serving.binary.write_bytes(b'a different stock executable')
    elif event == 'new_rule':
        monkeypatch.setattr(connector_policy, 'VERSION', 2)
    elif event == 'unreadable':
        path.write_bytes(b'\xff')
    monkeypatch.setattr(remote, '_initial_connector_protocol', lambda cfg: 'auto')
    launch.reply = b'U'
    for _ in range(2):
        assert not remote.start(serving.config)['ok']
    result = remote.start(serving.config)
    assert result['ok'] == (event == 'new_os')
    assert launch.admitted == ([42] if event == 'new_os' else [])


@pytest.mark.parametrize('fault', ['unknown', 'zero', 'reused', 'unprotected', 'not_owner', 'wrong_slot'])
def test_only_a_live_confined_registration_counts(serving, launch, monkeypatch, fault):
    record = serving.state['active']
    if fault == 'unprotected':
        record['network_policy']['state'] = 'unprotected'
    elif fault == 'not_owner':
        serving.live[41].net_connections = lambda kind: []
    elif fault == 'wrong_slot':
        remote._pid_path().write_text('99')

    def metrics(record, path):
        if path == '/metrics':
            return b'cloudflared_tunnel_total_requests 0\n'
        if fault == 'reused':
            serving.live[41].token = 'other'
        if fault == 'zero':
            return b'{"status":503,"readyConnections":0}'
        return b'{}' if fault == 'unknown' else b'{"status":200,"readyConnections":1}'

    monkeypatch.setattr(remote.tunnel_renewal, '_metrics', metrics)
    assert connector_policy.registration(record) is (False if fault == 'zero' else None)
    assert not (paths.get_state_dir() / 'connector-macos-26.6.2.json').exists()


@pytest.mark.parametrize('mode', ['three', 'recover', 'unknown', 'late_success', 'busy', 'denied', 'cut', 'not_stopped',
                                  'offline', 'unknown_link'])
def test_unregistered_managed_start_retries_only_its_own_empty_generations(serving, launch, monkeypatch, mode):
    remote._pid_path().unlink()
    remote._state_path().unlink()
    monkeypatch.setattr(remote, '_initial_connector_protocol', lambda cfg: 'auto')
    monkeypatch.setattr(remote.time, 'sleep', lambda _: None)
    monkeypatch.setattr(remote.tunnel_renewal, 'lane_busy', lambda **kw: False)
    monkeypatch.setattr(remote, '_RECOVERY_THREAD', object() if mode == 'busy' else None)
    counts = []

    def metrics(record, path):
        if path == '/metrics':
            return b'cloudflared_tunnel_total_requests 0\n'
        assert path == '/ready'
        if mode == 'unknown':
            raise OSError
        counts.append(record['pid'])
        connected = (mode == 'recover' and record['pid'] == 43) or (mode == 'late_success' and len(counts) > 1)
        return b'{"status":200,"readyConnections":1}' if connected else b'{"status":503,"readyConnections":0}'

    stopped = []

    def stop(pid, *, timeout, process):
        assert process is serving.live[pid]
        if mode == 'not_stopped':
            return False
        stopped.append(pid)
        serving.live.pop(pid)
        launch.pid = pid + 1
        return True

    monkeypatch.setattr(remote.tunnel_renewal, '_metrics', metrics)
    monkeypatch.setattr(runtime, 'stop_pid', stop)
    assert remote.start(serving.config)['ok']
    original = remote._state_connector('active')
    assert not remote._retry_unregistered_connector(original)
    if mode == 'denied':
        monkeypatch.setattr('vibe.binding_health.connector_start_denial', lambda cfg: 'binding_rejected')
    elif mode == 'cut':
        monkeypatch.setattr('vibe.binding_cut.held', lambda: True)
    elif mode == 'offline':
        monkeypatch.setattr(remote.psutil, 'net_if_stats', lambda: {'test0': SimpleNamespace(isup=False)})
    elif mode == 'unknown_link':
        monkeypatch.setattr(remote.psutil, 'net_if_stats', lambda: {})
    monkeypatch.setattr(remote, 'RECOVERY_READY_TIMEOUT_SECONDS', 0)
    for _ in range(4):
        remote._retry_unregistered_connector(remote._state_connector('active'))
    assert not remote._retry_unregistered_connector(original)
    assert stopped == ([42, 43, 44] if mode == 'three' else [42] if mode == 'recover' else [])
    report = remote.status(serving.config)['network_policy']
    if mode == 'three':
        assert report == {'schema_version': 1, 'state': 'unprotected', 'reason': 'registration'}
        assert launch.admitted == [42, 43, 44, 45]
    else:
        assert report['state'] == 'applied'
    if mode in ('recover', 'late_success'):
        assert not connector_policy.first_use()
        monkeypatch.setattr(remote.tunnel_renewal, '_metrics', lambda *a: b'{"status":503,"readyConnections":0}')
        for _ in range(10):
            assert not remote._retry_unregistered_connector(remote._state_connector('active'))
        assert remote.status(serving.config)['network_policy']['state'] == 'applied'


@pytest.mark.parametrize('still_serving', [False, True])
def test_preferred_transport_requires_current_registration_but_remembers_past_success(
    serving, launch, monkeypatch, still_serving,
):
    remote._pid_path().unlink()
    remote._state_path().unlink()
    monkeypatch.setattr(remote, '_wait_connector_ready', lambda *a, **kw: False)
    monkeypatch.setattr(remote, '_set_preferred_protocol', lambda *a: None)

    def retire(pid, timeout):
        assert pid == 42
        serving.live.pop(pid)
        launch.pid = 43
        return True

    def metrics(record, path):
        if path == '/ready':
            if still_serving:
                return b'{"status":200,"readyConnections":1}'
            return b'{"status":503,"readyConnections":0}'
        assert path == '/metrics'
        return b'cloudflared_tunnel_tunnel_register_success{rpcName="registerConnection"} 1\n'

    monkeypatch.setattr(remote.tunnel_renewal, '_metrics', metrics)
    monkeypatch.setattr(runtime, 'stop_pid', retire)
    result = remote.start(serving.config)
    assert not connector_policy.first_use()
    assert result['ok'] and result['network_policy']['state'] == 'applied'
    assert launch.attempts == (['quic'] if still_serving else ['quic', 'auto'])


@pytest.mark.parametrize('phase', ['before_exec_observed', 'after_handover'])
def test_dead_first_launch_counts_once_even_when_status_cleans_up(serving, launch, monkeypatch, phase):
    remote._pid_path().unlink()
    remote._state_path().unlink()
    monkeypatch.setattr(remote, '_initial_connector_protocol', lambda cfg: 'auto')
    monkeypatch.setattr(remote.time, 'sleep', lambda _: None)
    # A cold boot can see only loopback and link-local addresses for many
    # consecutive starts. Even an exit just after exec can be a DNS failure.
    with monkeypatch.context() as offline:
        offline.setattr(remote.psutil, 'net_if_addrs', lambda: {'test0': [
            SimpleNamespace(family=remote.socket.AF_INET, address='127.0.0.1'),
            SimpleNamespace(family=remote.socket.AF_INET, address='169.254.1.2'),
            SimpleNamespace(family=remote.socket.AF_INET6, address='fe80::2%test0'),
        ]})
        for pid in range(50, 60):
            launch.pid = pid
            launch.defect = 'exited' if phase == 'before_exec_observed' else None
            result = remote.start(serving.config)
            if phase == 'after_handover':
                assert result['ok'] and result['network_policy']['state'] == 'applied'
                serving.live.pop(pid)
                assert not remote.status(serving.config)['running']
            else:
                assert not result['ok']
        assert not (paths.get_runtime_dir() / 'connector-first-start.json').exists()
    assert launch.attempts == ['auto'] * 10
    launch.attempts.clear()
    for pid in (42, 43, 44):
        launch.pid = pid
        launch.defect = 'exited' if phase == 'before_exec_observed' else None
        result = remote.start(serving.config)
        if phase == 'after_handover':
            assert result['ok'] and result['network_policy']['state'] == 'applied'
            serving.live.pop(pid)
            for _ in range(2):
                assert not remote.status(serving.config)['running']
    if phase == 'after_handover':
        # Even a previously earned registration fallback is not used offline.
        with monkeypatch.context() as offline:
            offline.setattr(remote.psutil, 'net_if_stats', lambda: {})
            assert connector_policy.failures() is None
        launch.pid = 45
        result = remote.start(serving.config)
    assert result['ok'] and result['network_policy']['state'] == 'unprotected'
    assert result['network_policy']['reason'] == 'registration'
    assert launch.attempts == ['auto'] * 4


@pytest.mark.parametrize('fault', ['unreaped', 'request_changed', 'blocked', 'previous_success', 'unreadable'])
def test_incomplete_reap_or_changed_admission_never_authorizes_the_ordinary_gate(serving, launch, monkeypatch, fault):
    remote._pid_path().unlink()
    remote._state_path().unlink()
    launch.reply = b'U'
    monkeypatch.setattr(remote, '_initial_connector_protocol', lambda cfg: 'auto')
    for _ in range(2):
        assert not remote.start(serving.config)['ok']
    path = paths.get_state_dir() / 'connector-macos-26.6.2.json'
    if fault == 'unreaped':
        # Close the test descriptors, but do not let the owner observe exit.
        monkeypatch.setattr(runtime, 'discard_spawned_child', lambda p: p.kill())
    elif fault == 'request_changed':
        request = remote._connector_requested_path()
        request.rename(request.with_suffix('.retired'))
        request.touch()
    elif fault == 'blocked':
        monkeypatch.setattr('vibe.binding_health.connector_start_denial', lambda cfg: 'binding_rejected')
    elif fault == 'previous_success':
        launch.before_exec = lambda pid: runtime.write_json(path, {'policy_version': 1, 'binary_version': '2026.10.3'})
    else:
        original = Path.lstat

        def inspect(self):
            if self == path:
                raise PermissionError
            return original(self)

        monkeypatch.setattr(Path, 'lstat', inspect)
    assert not remote.start(serving.config)['ok']
    assert not launch.admitted and not remote._read_pid()
    assert not connector_policy.failures()


@pytest.mark.parametrize('fault', ['timeout', 'eof', 'malformed'])
def test_only_three_reaped_launcher_failures_can_start_without_the_script(serving, launch, monkeypatch, fault):
    remote._pid_path().unlink()
    remote._state_path().unlink()
    launch.reply = b'?' if fault == 'malformed' else b''
    launch.defect = fault
    # This failure precedes stock execution and is independent of the link.
    monkeypatch.setattr(remote.psutil, 'net_if_addrs', lambda: {})
    monkeypatch.setattr(connector_policy, '_HANDOVER_SECONDS', .08)
    monkeypatch.setattr(remote, '_initial_connector_protocol', lambda cfg: 'auto')
    for _ in range(2):
        assert not remote.start(serving.config)['ok']
        assert not launch.admitted and not remote._read_pid()
    result = remote.start(serving.config)
    assert result['ok'] and launch.reaped == [42] * 3 and launch.admitted == [42]
    assert result['network_policy'] == {'schema_version': 1, 'state': 'unprotected', 'reason': 'launcher'}
    assert remote._state_connector('active')['network_policy']['start'] == 'birth-42'


@pytest.mark.parametrize('reply,defect', [(b'U', None), (b'', None), (b'?', None), (b'AA', None),
                                         (b'A', 'image'), (b'A', 'birth'), (b'A', 'exited'), (b'A', None)])
def test_managed_candidate_gate_and_failed_handover(serving, launch, reply, defect, monkeypatch):
    monkeypatch.setattr(connector_policy, '_HANDOVER_SECONDS', .4)
    launch.reply, launch.defect = reply, defect
    before = remote._read_state()
    if reply == b'A' and not defect:
        assert remote._start_candidate_connector(serving.config, str(serving.binary), 'http2') == (42, 'http://127.0.0.1:5152')
        candidate = remote._state_connector('candidate')
        assert candidate['network_policy']['state'] == 'applied'
        assert candidate['network_policy']['start'] == 'birth-42'
        assert candidate['tunnel_token_sha256'] == 'candidate-identity'
        assert remote.status(serving.config)['network_policy']['candidate'] == 'applied'
    else:
        with pytest.raises(RuntimeError):
            remote._start_candidate_connector(serving.config, str(serving.binary), 'http2')
        assert remote._read_state() == before and not remote._candidate_pid_path().exists()
        assert launch.reaped == [42]
    assert launch.admitted == ([42] if reply == b'A' else [])
    assert launch.attempts == ['http2'] and remote._read_pid() == 41


@pytest.mark.parametrize('renewal', [False, True])
@pytest.mark.parametrize('current', ['unprotected', 'legacy', 'applied', 'damaged', 'reused'])
def test_candidate_never_weakens_the_active_launch_or_strands_an_unprotected_host(serving, launch, current, renewal):
    launch.reply = b'U'
    active = serving.state['active']
    if current == 'legacy':
        active.pop('network_policy')
    elif current == 'damaged':
        active['network_policy'] = None
    elif current in ('unprotected', 'reused'):
        active['network_policy']['state'] = 'unprotected'
        if current == 'reused':
            serving.live[41].token = 'newer'
    runtime.write_json(remote._state_path(), serving.state)

    def attempt():
        return remote._start_candidate_connector(serving.config, str(serving.binary), 'quic', renewal=renewal)

    if current in ('unprotected', 'legacy'):
        pid, _ = attempt()
        assert pid == 42 and launch.admitted == [42]
        assert remote._state_connector('candidate')['network_policy']['state'] == 'unprotected'
        assert remote.status(serving.config)['network_policy']['candidate'] == 'unprotected'
    else:
        with pytest.raises(connector_policy.HandoverFailed):
            attempt()
        assert not launch.admitted and launch.reaped == [42]
        assert not remote._candidate_pid_path().exists()
    assert remote._state_connector('active') == active and remote._read_pid() == 41


@pytest.mark.parametrize('issue', ['timeout', 'lost_exec', 'gone', 'pid_write', 'slot_write', 'image_change', 'pid_change'])
def test_failed_launch_does_not_lose_the_parent_or_a_different_pid(serving, launch, monkeypatch, issue):
    monkeypatch.setattr(connector_policy, '_HANDOVER_SECONDS', .4)
    launch.defect = issue
    before = remote._read_state()

    def refuse(*a, **kw):
        raise OSError('synthetic storage error')

    if issue == 'pid_write':
        monkeypatch.setattr(connector_policy, 'write_atomic', refuse)
    elif issue == 'slot_write':
        monkeypatch.setattr(remote, '_replace_state_connector', refuse)
    elif issue == 'image_change':
        def replace(pid):
            serving.binary.rename(serving.binary.with_suffix('.old'))
            serving.binary.write_bytes(b'changed')
        launch.before_exec = replace
    elif issue == 'pid_change':
        launch.during_exec = lambda pid: remote._candidate_pid_path().write_text('85')
    with pytest.raises(RuntimeError, match='^connector_handover_failed$'):
        remote._start_candidate_connector(serving.config, str(serving.binary), 'http2')
    assert remote._read_state() == before and remote._read_pid() == 41
    assert launch.reaped == [42]
    assert launch.admitted == ([42] if issue in ('lost_exec', 'pid_change') else [])
    if issue == 'pid_change':
        assert remote._candidate_pid_path().read_text() == '85'
    else:
        assert not remote._candidate_pid_path().exists()


@pytest.mark.parametrize('reply', [b'A', b'U'])
def test_preferred_timeout_does_not_grant_permission_to_remove_a_policy(serving, launch, monkeypatch, reply):
    remote._pid_path().unlink()
    remote._state_path().unlink()

    def retire(pid, timeout):
        assert pid == 42
        serving.live.pop(pid)
        launch.pid, launch.reply = 43, reply
        return True

    monkeypatch.setattr(runtime, 'stop_pid', retire)
    monkeypatch.setattr(remote, '_set_preferred_protocol', lambda *a: None)
    monkeypatch.setattr(remote, '_wait_connector_ready', lambda *a, **kw: False)
    result = remote.start(serving.config)
    assert launch.attempts == ['quic', 'auto']
    if reply == b'U':
        assert launch.admitted == [42] and launch.reaped == [43]
        assert result['error'] == 'cloudflared_spawn_failed' and not remote._read_pid()
    else:
        assert launch.admitted == [42, 43] and result['pid'] == 43
        assert result['network_policy']['state'] == 'applied'


@pytest.mark.parametrize('candidate,ordinary', [(False, False), (True, False), (False, True)])
def test_scan_during_exec_knows_the_connector_before_the_first_request(serving, launch, monkeypatch, candidate, ordinary):
    from vibe import local_origin as origin

    if not candidate:
        remote._pid_path().unlink()
        remote._state_path().unlink()
    if ordinary:
        launch.reply = b'U'
        for _ in range(2):
            assert not remote.start(serving.config)['ok']
    seen = []
    monkeypatch.setattr(remote, '_wait_connector_ready', lambda *a, **kw: True)
    monkeypatch.setattr(origin, '_process', lambda pid: serving.live[pid])
    monkeypatch.setattr(origin, 'sys', SimpleNamespace(platform='darwin'))
    monkeypatch.setattr(origin.psutil, 'pids', lambda: [])
    monkeypatch.setattr(origin, '_connected', lambda sock: True)
    monkeypatch.setattr(origin, '_unread', lambda sock: 0)
    monkeypatch.setattr(origin.V2Config, 'read_network', lambda **kw: serving.config)
    table = origin._Connectors()
    client, server = ('127.0.0.1', 40997), ('127.0.0.1', 5013)

    class Process:
        def __init__(self, pid):
            self.__dict__.update(vars(serving.live[pid]))
            self.pid = pid
            self._ident = (pid, float(pid))

        def create_time(self):
            return 1.0  # Outside the two-second window in another process's clock.

        def is_running(self):
            return True

    def transition(pid):
        # The first lookup sees the interpreter. Let its scan settle before exec.
        process = serving.live[pid] = Process(pid)
        original = process._proc.exe
        process._proc.exe = lambda: sys.executable
        process.net_connections = lambda kind: []
        # This Process already captured the kernel identity. Reopening the PID
        # during exec can fail even though its lifetime is known.
        with monkeypatch.context() as fault:
            fault.setattr(runtime, 'process_start_token', lambda pid: None)
            table._refresh()
            assert scanned.wait(2)
            seen.append(table.local(None, client, server))
        process._proc.exe = original
        process.net_connections = lambda kind: [SimpleNamespace(laddr=client, raddr=server)]
        seen.append(table.local(None, client, server))

    scanned = threading.Event()
    scan = table._scan

    def scan_once():
        scan()
        scanned.set()

    monkeypatch.setattr(table, '_scan', scan_once)
    serving.live[41] = Process(41)
    serving.live[41].net_connections = lambda kind: []
    launch.before_exec = lambda pid: setattr(serving.live[pid], 'token', '42.0')
    launch.during_exec = transition
    if candidate:
        remote._start_candidate_connector(serving.config, str(serving.binary), 'http2')
    else:
        assert remote.start(serving.config)['ok']
    assert seen == [origin._Origin.LOCAL, origin._Origin.CONNECTOR]

    # A different lifetime behind a fresh marker is not the recorded launch.
    replacement = serving.live[42] = Process(42)
    replacement.token = '42.5'
    replacement._ident = (42, 42.5)
    slot = 'candidate' if candidate else 'active'
    replacement.create_time = lambda: remote._state_connector(slot)['started_at']
    replacement._proc = SimpleNamespace(exe=lambda: sys.executable)
    path = remote._candidate_pid_path() if candidate else remote._pid_path()
    path.write_text('42')

    def verdict():
        nonlocal scan
        fresh = origin._Connectors()
        scanned.clear()
        scan = fresh._scan
        monkeypatch.setattr(fresh, '_scan', scan_once)
        fresh._refresh()
        assert scanned.wait(2)
        return fresh.local(None, client, server)

    assert verdict() is origin._Origin.LOCAL
    # A missing or malformed token cannot disprove the older wall-clock evidence.
    state = remote._read_state()
    policy = state[slot]['network_policy']
    for bad in (None, 42, 'broken', 'nan', 'inf', '0.0', '42.50'):
        if bad is None:
            policy.pop('start')
        else:
            policy['start'] = bad
        runtime.write_json(remote._state_path(), state)
        assert verdict() is origin._Origin.CONNECTOR


@pytest.mark.parametrize('fault', ['birth', 'image', 'denied', 'final_birth'])
def test_brief_post_exec_inspection_failure_does_not_discard_the_launch(serving, launch, monkeypatch, fault):
    def transition(pid):
        process = serving.live[pid]
        original = runtime.process_start_token
        calls = []

        def read_start(number):
            if number == pid:
                calls.append(number)
                if (fault == 'birth' and len(calls) == 1) or (fault == 'final_birth' and len(calls) == 2):
                    return None
            return original(number)

        def read_image():
            process._proc.exe = lambda: str(serving.binary)
            if fault == 'denied':
                raise remote.psutil.AccessDenied(pid)
            if fault == 'image':
                raise OSError('temporary')
            return str(serving.binary)

        process._proc.exe = read_image
        monkeypatch.setattr(runtime, 'process_start_token', read_start)

    launch.during_exec = transition
    pid, _ = remote._start_candidate_connector(serving.config, str(serving.binary), 'quic')
    assert pid == 42 and launch.admitted == [42] and not launch.reaped
    assert remote.status(serving.config)['network_policy']['candidate'] == 'applied'


@pytest.mark.parametrize('replacement', [None, 'other_pid', 'same_pid', 'other_slot'])
def test_post_publish_read_failure_withdraws_only_our_own_generation(serving, launch, monkeypatch, replacement):
    read = remote._read_state
    initial = read()
    fault = []

    def fail_once():
        state = read()
        if not fault and state.get('candidate'):
            fault.append(True)
            if replacement == 'other_pid':
                state['candidate'] = serving.slot(43, 5153, 'applied')
                remote._candidate_pid_path().write_text('43')
            elif replacement == 'same_pid':
                state['candidate']['network_policy']['start'] = 'new-lifetime'
                remote._candidate_pid_path().write_text('42')
            elif replacement == 'other_slot':
                state['draining'] = serving.slot(44, 5154, 'applied')
            if replacement:
                runtime.write_json(remote._state_path(), state)
            return None
        return state

    monkeypatch.setattr(remote, '_read_state', fail_once)
    with pytest.raises(connector_policy.HandoverFailed):
        remote._start_candidate_connector(serving.config, str(serving.binary), 'quic')
    assert fault and not launch.admitted and launch.reaped == [42]
    assert read()['active'] == initial['active']
    if replacement == 'other_pid':
        assert read()['candidate']['pid'] == 43 and remote._candidate_pid_path().read_text() == '43'
    elif replacement == 'same_pid':
        assert read()['candidate']['network_policy']['start'] == 'new-lifetime'
        assert remote._candidate_pid_path().read_text() == '42'
    elif replacement == 'other_slot':
        assert read()['draining']['pid'] == 44 and read()['candidate'] is None
        assert not remote._candidate_pid_path().exists()
    else:
        assert read() == initial and not remote._candidate_pid_path().exists()


@pytest.mark.parametrize('case', ['invalid', 'restore_non_object', 'invalid_utf8', 'candidate', 'marker', 'io'])
def test_only_an_uncontested_primary_recovers_damaged_state(serving, launch, monkeypatch, case):
    remote._pid_path().unlink()
    path = remote._state_path()
    data = {'restore_non_object': b'[]', 'invalid_utf8': b'\xff'}.get(case, b'{')
    path.write_bytes(data)
    monkeypatch.setattr(remote, '_wait_connector_ready', lambda *a, **kw: True)
    if case == 'candidate':
        with pytest.raises(connector_policy.HandoverFailed):
            remote._start_candidate_connector(serving.config, str(serving.binary), 'quic')
    else:
        if case == 'marker':
            remote._candidate_pid_path().write_text('41')
        if case == 'io':
            read = Path.read_text

            def denied(self, *args, **kw):
                if self == path:
                    raise PermissionError
                return read(self, *args, **kw)

            monkeypatch.setattr(Path, 'read_text', denied)
        if case == 'restore_non_object':
            remote._connector_requested_path().touch()
            monkeypatch.setattr(remote.tunnel_renewal, 'wait_before_restore', lambda: None)
            result = remote.restore_connector()
        else:
            result = remote.start(serving.config)
        if case not in ('io', 'marker'):
            assert result['ok'] and result['started'] and launch.admitted == [42]
            assert remote._read_pid() == 42 and remote._state_connector('active')['pid'] == 42
            assert result['network_policy']['state'] == 'applied'
            return
        assert not result['ok']
    assert path.read_bytes() == data and not launch.attempts
    if case == 'marker':
        assert remote._candidate_pid_path().read_text() == '41'


@pytest.mark.parametrize('stage', ['prior', 'candidate'])
def test_unreadable_active_record_is_never_replaced_by_a_candidate(serving, launch, monkeypatch, stage):
    initial = remote._read_state()
    read = Path.read_text
    fault = []

    def fail_once(self, *args, **kw):
        if self == remote._state_path() and not fault and remote._candidate_pid_path().exists() == (stage == 'candidate'):
            fault.append(True)
            raise OSError('temporary')
        return read(self, *args, **kw)

    monkeypatch.setattr(Path, 'read_text', fail_once)
    with pytest.raises(connector_policy.HandoverFailed):
        remote._start_candidate_connector(serving.config, str(serving.binary), 'quic')
    assert fault and not launch.admitted and remote._read_state() == initial
    assert not remote._candidate_pid_path().exists() and remote._read_pid() == 41


@pytest.mark.parametrize('older', ['applied', 'unprotected', 'legacy', 'reused', 'unmanaged'])
def test_rollback_cannot_trade_an_applied_launch_for_a_weaker_drain(serving, monkeypatch, older):
    pending = {'active_pid': 41, 'previous_protocol': 'quic'}
    state = serving.state
    drain = serving.slot(42, 5152, 'unprotected' if older == 'unprotected' else 'applied')
    drain['requested_protocol'] = 'quic'
    if older in ('legacy', 'unmanaged'):
        drain.pop('network_policy')
    if older == 'unmanaged':
        state['active'].pop('network_policy')
        state['binary_path'] = '/fixture/other'
    if older == 'reused':
        serving.live[42].token = 'newer'
    state.update(draining=drain, pending_tail_rollback=pending)
    runtime.write_json(remote._state_path(), state)
    monkeypatch.setattr(connector_policy, 'platform', 'darwin')
    monkeypatch.setattr(remote.V2Config, 'load', lambda: serving.config)
    monkeypatch.setattr(remote, '_RECOVERY_CANCEL_EVENT', threading.Event())
    monkeypatch.setattr(remote, '_connector_ready_now', lambda pid, url: pid == 42 and url == drain['metrics_url'])
    drained = []
    monkeypatch.setattr(remote, '_drain_tracked_connector', drained.append)
    allow = older in ('applied', 'unmanaged')
    assert remote._restore_tracked_rollback_connector(pending, drain) is allow
    assert remote._read_pid() == (42 if allow else 41)
    assert drained == ([state['active']] if allow else [])
    if not allow:
        assert remote._read_state() == state
