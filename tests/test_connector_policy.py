"""Observe launches, not configuration or the last attempted replacement."""
import os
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
    binary = paths.get_runtime_dir() / 'cloudflared' / 'versions' / 'fixture' / 'cloudflared'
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
    monkeypatch.setattr(connector_policy, '_HANDOVER_SECONDS', .4)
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
            assert Path(argv[4]) == Path(connector_policy.__file__).with_name('connector_macos.py')
            assert argv[7:] == ['5013', *command]
            self.pid = child.pid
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
            self.pipe = os.dup(result) if child.defect in ('timeout', 'lost_exec') else None
            if child.defect != 'timeout':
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
                elif child.defect == 'exited':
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


@pytest.mark.parametrize('reply', [b'A', b'U'])
def test_managed_start_reports_the_same_process_even_after_a_local_refusal(serving, launch, reply, monkeypatch):
    remote._pid_path().unlink()
    remote._state_path().unlink()
    launch.reply = reply
    monkeypatch.setattr(remote, '_wait_connector_ready', lambda *a, **kw: True)
    result = remote.start(serving.config)
    assert result['ok'] and result['pid'] == 42
    assert launch.attempts == ['quic'] and launch.admitted == [42] and not launch.reaped
    expected = 'applied' if reply == b'A' else 'unprotected'
    assert result['network_policy']['state'] == expected
    assert remote._state_connector('active')['network_policy']['start'] == 'birth-42'
    assert remote.runtime_status_payload(serving.config)['network_policy']['state'] == expected
    assert remote.start(serving.config)['started'] is False
    assert launch.attempts == ['quic']


@pytest.mark.parametrize('reply,defect', [(b'U', None), (b'', None), (b'?', None), (b'AA', None),
                                         (b'A', 'image'), (b'A', 'birth'), (b'A', 'exited'), (b'A', None)])
def test_managed_candidate_gate_and_failed_handover(serving, launch, reply, defect):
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


@pytest.mark.parametrize('candidate', [False, True])
def test_scan_during_exec_knows_the_connector_before_the_first_request(serving, launch, monkeypatch, candidate):
    from vibe import local_origin as origin

    if not candidate:
        remote._pid_path().unlink()
        remote._state_path().unlink()
    seen = []
    monkeypatch.setattr(remote, '_wait_connector_ready', lambda *a, **kw: True)
    monkeypatch.setattr(origin, '_process', lambda pid: serving.live[pid])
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
    launch.during_exec = transition
    if candidate:
        remote._start_candidate_connector(serving.config, str(serving.binary), 'http2')
    else:
        assert remote.start(serving.config)['ok']
    assert seen == [origin._Origin.LOCAL, origin._Origin.CONNECTOR]

    # A different lifetime behind a fresh marker is not the recorded launch.
    replacement = serving.live[42] = Process(42)
    replacement.token = 'a-new-process'
    replacement._proc = SimpleNamespace(exe=lambda: sys.executable)
    path = remote._candidate_pid_path() if candidate else remote._pid_path()
    path.write_text('42')
    fresh = origin._Connectors()
    scanned.clear()
    scan = fresh._scan
    monkeypatch.setattr(fresh, '_scan', scan_once)
    fresh._refresh()
    assert scanned.wait(2)
    assert fresh.local(None, client, server) is origin._Origin.LOCAL
