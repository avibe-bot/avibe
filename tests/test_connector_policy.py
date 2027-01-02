"""Observe launches, not configuration or the last attempted replacement."""
import asyncio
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
from vibe import connector_comparison as comparison, connector_delivery as delivery, connector_policy, local_origin, remote_access as remote, runtime


@pytest.fixture
def serving(tmp_path, monkeypatch):
    # Exercise both build configurations even on a release with the policy off.
    monkeypatch.setattr(connector_policy, 'ENABLED', True, raising=False)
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
    monkeypatch.setattr(runtime, 'process_start_token', lambda pid: live[pid].token if pid in live else None)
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


@pytest.mark.parametrize('case, expected', [('both', True), ('mixed', False), ('reused', None),
                                            ('explicit', None), ('disabled', None)])
def test_limit_covers_every_serving_process_or_remains_unknown(serving, monkeypatch, case, expected):
    monkeypatch.setattr(connector_policy, 'platform', 'darwin')
    serving.state['draining'] = serving.slot(42, 5152, 'unprotected' if case == 'mixed' else 'applied')
    if case == 'reused':
        serving.live[42].token = 'newer'
    elif case == 'disabled':
        monkeypatch.setattr(connector_policy, 'ENABLED', False)
    elif case == 'explicit':
        # An explicit executable is unmarked, even when it names the same file.
        serving.config.remote_access.vibe_cloud.cloudflared_path = str(serving.binary)
        serving.state['active'].pop('network_policy')
    runtime.write_json(remote._state_path(), serving.state)
    assert connector_policy.limited(remote.status(serving.config)) is expected


def test_promotion_moves_the_report_and_does_not_hide_a_second_process(serving, monkeypatch):
    serving.state['candidate'] = serving.slot(42, 5152, 'unprotected')
    runtime.write_json(remote._state_path(), serving.state)
    remote._candidate_pid_path().write_text('42')
    monkeypatch.setattr(remote, '_connector_ready_now', lambda pid, url: True)
    monkeypatch.setattr(remote.V2Config, 'load', lambda: serving.config)
    monkeypatch.setattr(remote.tunnel_renewal, 'promoted', lambda *args: None)
    monkeypatch.setattr(connector_policy, 'platform', 'darwin')
    current = remote.status(serving.config)
    assert current['network_policy'] == {'schema_version': 1, 'state': 'applied', 'candidate': 'unprotected'}
    assert connector_policy.limited(current) is False
    remote._promote_candidate_connector(42)
    assert connector_policy.limited(remote.status(serving.config)) is False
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


def _configured_origin(service='http://127.0.0.1:5013', *, version=1, extra=()):
    return json.dumps({'version': version, 'config': {'warp-routing': {}, 'ingress': [
        {'hostname': 'alex.avibe.bot', 'service': service}, *extra, {'service': 'http_status:404'}]}}).encode()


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
    child.comparisons = []
    monkeypatch.setattr(comparison, '_boot', lambda: 'boot-a')
    serving.live[71] = SimpleNamespace(token='owner')
    monkeypatch.setattr(runtime, 'pid_alive', lambda pid: pid in serving.live)
    monkeypatch.setattr(comparison, 'owner', lambda: [71, 'owner'])
    child.start_worker = comparison.start
    monkeypatch.setattr(comparison, 'start', lambda *args: child.comparisons.append(args))
    monkeypatch.setattr(remote, 'origin_service_for_pairing', lambda cfg: 'http://127.0.0.1:5013')

    class Process:
        returncode = None

        def __init__(self, argv, **kw):
            assert argv[:4] == [sys.executable, '-I', '-S', '-B']
            fallback = argv[4] == '-c'
            if fallback:
                argv = [*argv[:4], *argv[5:]]
            else:
                assert Path(argv[4]) == Path(connector_policy.__file__).with_name('connector_macos.py')
            command = remote._connector_command(str(serving.binary), 'http://127.0.0.1:5152')
            assert argv[7:] == [os.environ['VIBE_UI_PORT'], *command]
            self.pid = child.pid
            self.fallback = fallback
            result, permit = map(int, argv[5:7])
            assert set(kw['pass_fds']) == {result, permit} and kw['close_fds']
            child.fds.extend(kw['pass_fds'])
            assert kw['env'][PROCESS_HOME_ENV] == str(paths.physical_home(paths.get_vibe_remote_dir()))
            assert kw['env']['TUNNEL_TOKEN'] == serving.config.remote_access.vibe_cloud.tunnel_token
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
                elif (child.defect == 'exited' and not self.fallback) or (child.defect == 'ordinary_exit' and self.fallback):
                    self.returncode = 1
                elif child.defect == 'between_polls' and not self.fallback:
                    def gone(kind):
                        self.returncode = 1
                        raise remote.psutil.NoSuchProcess(self.pid)
                    serving.live[self.pid].net_connections = gone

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
    result = remote.start(serving.config)
    assert result['ok'] and result['pid'] == 42
    assert launch.admitted == [42]
    assert launch.reaped == ([42] if reply == b'U' else [])
    expected = 'applied' if reply == b'A' else 'unprotected'
    assert result['network_policy']['state'] == expected
    if reply == b'U':
        assert result['network_policy']['reason'] == 'launcher'
    assert remote._state_connector('active')['network_policy']['start'] == 'birth-42'
    assert remote.runtime_status_payload(serving.config)['network_policy'] == result['network_policy']
    assert remote.start(serving.config)['started'] is False
    assert launch.attempts == (['quic', 'auto'] if reply == b'U' else ['quic'])


@pytest.fixture
def outside(serving, launch, monkeypatch):
    """The real health handler and probe. Only the wire and OS socket table are fixtures."""
    from vibe import ui_server as ui

    async def payload():
        return {'ok': True}

    monkeypatch.setattr(ui.ui_liveness, 'payload', payload)
    monkeypatch.setattr(ui, '_DEVICE_LISTENER', None)
    monkeypatch.setattr(remote, '_initial_connector_protocol', lambda cfg: 'auto')
    remote._pid_path().unlink()
    remote._state_path().unlink()
    assert remote.start(serving.config)['ok']
    url = 'https://alex.avibe.bot/health'
    wire = SimpleNamespace(url=url, fault=None, questions=[], answers=[], during_return=None)
    client, listener = ('127.0.0.1', 50505), ('127.0.0.1', 5013)
    sock = SimpleNamespace(getpeername=lambda: client, getsockname=lambda: listener)
    wire.sock, wire.client = sock, client
    monkeypatch.setattr(local_origin, '_connected', lambda s: s is sock and wire.fault != 'closed')

    def get(target, *, headers, timeout, allow_redirects):
        assert not allow_redirects and target == wire.url
        challenge = headers.get(delivery.CHALLENGE)
        if challenge:
            assert challenge not in wire.questions
            wire.questions.append(challenge)
        if wire.fault == 'setup':
            raise remote.requests.Timeout()
        if wire.fault in ('gateway', 'proxy_reply', 'partial') or type(wire.fault) is int:
            status = wire.fault if type(wire.fault) is int else 502
            attributed = wire.fault != 'proxy_reply' and not (wire.fault == 'partial' and len(wire.questions) % 3 == 2)
            return SimpleNamespace(status_code=status, headers={'CF-Ray': '1234-XYZ'} if attributed else {}, close=lambda: None)
        if wire.fault in ('lost', 'short'):
            raise remote.tunnel_quality._HealthResponseTimeout(3100 if wire.fault == 'lost' else 15)
        if wire.fault == 'echo':
            return SimpleNamespace(status_code=200, headers={delivery.ANSWER: challenge}, close=lambda: None)
        if wire.fault == 'cache':
            return wire.cached
        if wire.fault == 'mismatch':
            headers[delivery.CHALLENGE] = 'different'
        active = remote._state_connector('active')
        listening = SimpleNamespace(status='LISTEN', laddr=('127.0.0.1', 5152))
        connection = SimpleNamespace(status='ESTABLISHED', laddr=client, raddr=listener)
        if wire.fault == 'another_connection':
            connection.laddr = ('127.0.0.1', 50506)
        if wire.fault == 'other_listener':
            connection.raddr = ('127.0.0.1', 5014)
        rows = [listening] if wire.fault == 'other_process' else [listening, connection]
        serving.live[active['pid']].net_connections = lambda kind: rows
        if wire.fault == 'asgi':
            import httpx

            async def app(scope, receive, send):
                scope['state'] = {local_origin._KEY: SimpleNamespace(sock=sock)}
                await ui.app(scope, receive, send)

            async def request_health():
                transport = httpx.ASGITransport(app=app, client=client)
                async with httpx.AsyncClient(transport=transport) as http:
                    return await http.get(target, headers={**headers, 'X-Forwarded-Proto': 'https'})

            result = asyncio.run(request_health())
            assert result.headers['Cache-Control'] == 'no-store'
            assert result.status_code == 200
            wire.answers.append(result.headers[delivery.ANSWER])
            return SimpleNamespace(status_code=result.status_code, headers=result.headers, close=lambda: None)
        with ui.app.test_request_context('/health', headers=headers) as request:
            if wire.fault != 'missing_socket':
                request._request.scope['state'] = {local_origin._KEY: SimpleNamespace(sock=sock)}
            reply = asyncio.run(ui.health())
            assert reply.headers['Cache-Control'] == 'no-store'
            if delivery.ANSWER in reply.headers:
                assert reply.headers[delivery.ANSWER] != challenge
                wire.answers.append(reply.headers[delivery.ANSWER])
                assert delivery.ANSWER not in asyncio.run(ui.health()).headers  # one use, even before return
        if wire.during_return:
            wire.during_return()
        if wire.fault == 'lost_reply':
            raise remote.requests.Timeout()
        status = 204 if wire.fault == 'status' else reply.status_code
        wire.cached = SimpleNamespace(status_code=status, headers=reply.headers, close=lambda: None)
        return wire.cached

    probe = delivery.PublicProbe(1)
    wire.session = SimpleNamespace(get=get, close=lambda: None)
    wire.probe = probe
    wire.arm = lambda registered=True: probe.arm(remote._state_connector('active') or {}, url, registered=registered)
    wire.pause = lambda: probe.arm({}, None)
    def ask():
        wire.tick = delivery.time.monotonic()
        return remote.tunnel_quality.probe_request_path(probe.window(wire.session, wire.tick), wire.url, attempts=1)

    def retry(trial):
        now = delivery.time.monotonic()
        local = remote.tunnel_quality.RequestPathSample(now, (5,), (True,), getattr(wire, 'tick', now), now)
        return remote._retry_undelivered_connector(trial, local)

    wire.ask, wire.retry = ask, retry
    wire.arm(registered=None)  # No transport sample before the first tick.
    yield wire
    wire.pause()


def test_public_health_middleware_returns_the_receipt_without_a_session(outside, serving, monkeypatch):
    # Exercise the public authority and liveness middleware, not just the route
    # function. A generic fallback 200 or stripped header must not suffice.
    from vibe import ui_server as ui

    monkeypatch.setattr(ui, 'position_snapshot', lambda **kw: (serving.config, ui.BindingState.BOUND))
    outside.fault = 'asgi'
    assert outside.ask().successes == (True,)
    assert len(outside.answers) == 1 and outside.questions != outside.answers
    assert not connector_policy.first_use()


@pytest.mark.parametrize('event', ['new_os', 'new_pin', 'new_rule', 'unreadable', 'write_error', 'ordinary'])
def test_one_delivery_keeps_this_os_protected_across_restarts(serving, launch, outside, monkeypatch, event):
    path = paths.get_state_dir() / 'connector-macos-26.6.2.json'
    with monkeypatch.context() as m:
        m.setattr(remote.tunnel_renewal, '_metrics', lambda *a: b'{"status":200,"readyConnections":1}')
        if event == 'write_error':
            m.setattr(connector_policy, 'write_atomic', lambda *a, **k: (_ for _ in ()).throw(OSError()))
        assert connector_policy.registration(remote._state_connector('active')) is True
        assert not path.exists()
        assert outside.ask().successes == (True,)
        assert len(outside.answers) == 1
        assert not connector_policy.first_use()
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
    serving.live.pop(42)
    launch.pid = 43
    launch.admitted.clear()
    launch.reply = b'U'
    result = remote.start(serving.config)
    assert result['ok'] == (event == 'new_os')
    assert launch.admitted == ([43] if event == 'new_os' else [])


@pytest.mark.parametrize('primary', ['alive', 'exited', 'unverified_spare', 'live_with_reused_spare',
                                     'ordinary_spare', 'old_profile', 'marker_only'])
def test_build_switch_replaces_live_generations_in_both_directions(serving, launch, outside, monkeypatch, primary):
    assert outside.ask().successes == (True,) and len(outside.answers) == 1
    history = connector_policy._history()
    original = history.read_bytes()
    binary = str(serving.binary)
    monkeypatch.setattr(runtime, 'get_process_command', lambda pid: ' '.join(serving.live[pid].cmdline()))
    stopped = []

    def stop(pid, **kw):
        if pid in (42, 43) and primary != 'ordinary_spare':
            assert kw.get('process') is serving.live[pid]
        serving.live.pop(pid)
        stopped.append(pid)
        return True

    def ordinary(command, marker, *args, **kw):
        assert command == remote._connector_command(binary, 'http://127.0.0.1:5152')
        assert kw['bind_process_home'] and marker == remote._pid_path()
        assert stopped == expected
        serving.slot(44, 5152, 'unprotected')
        marker.write_text('44')
        return 44

    monkeypatch.setattr(runtime, 'stop_pid', stop)
    monkeypatch.setattr(runtime, 'spawn_background', ordinary)
    launch.pid = 43
    assert remote._start_candidate_connector(serving.config, binary, 'http2')[0] == 43
    assert remote.status()['network_policy']['candidate'] == 'applied'
    expected = [43, 42] if primary == 'alive' else [43]
    if primary not in ('alive', 'live_with_reused_spare', 'marker_only'):
        serving.live.pop(42)
    state = remote._read_state()
    if primary in ('unverified_spare', 'live_with_reused_spare'):
        serving.live[43].token = 'different'
    elif primary == 'ordinary_spare':
        state['candidate'].pop('network_policy')
    elif primary == 'old_profile':
        state['candidate']['network_policy'].update(ui_port=5014, version=2)
        state['draining'] = serving.slot(47, 5153, 'applied')
        serving.live.pop(47)
    elif primary == 'marker_only':
        state['candidate'] = None
    runtime.write_json(remote._state_path(), state)
    receipt = remote.connector_recovery._path()
    runtime.write_json(receipt, {'version': 1, 'phase': 'delivered', 'intent': 'a' * 64, 'launch': 'b' * 64})
    with monkeypatch.context() as off:
        off.setattr(connector_policy, 'ENABLED', False)
        assert outside.arm() is None
        result = remote.restore_connector()
        if primary in ('unverified_spare', 'live_with_reused_spare', 'marker_only'):
            assert not result['ok'] and result['error'] == 'cloudflared_process_unknown'
            assert not stopped and 43 in serving.live and remote._candidate_pid_path().read_text() == '43'
            assert remote._state_connector('candidate') == state['candidate']
            return
        assert result['ok'] and result['started'] and result['pid'] == 44
        assert not receipt.exists()
        assert 'network_policy' not in remote._state_connector('active')
        assert not remote._candidate_pid_path().exists() and not remote._state_connector('candidate')
        assert not remote.restore_connector()['started']
        assert outside.arm() is None and outside.ask().successes == (True,)
        assert len(outside.questions) == 1 and launch.admitted == [42, 43]
    launch.pid = 45
    result = remote.restore_connector()
    assert result['ok'] and result['pid'] == 45 and result['network_policy']['state'] == 'applied'
    assert stopped == [*expected, 44] and launch.admitted == [42, 43, 45]
    assert history.read_bytes() == original and not launch.comparisons


@pytest.fixture
def later_failure(serving, launch, outside, monkeypatch):
    """A prior round trip, a later restart, and a positively unavailable launcher."""
    serving.config.remote_access.vibe_cloud.instance_secret = 'fixture-only'
    serving.config.save()
    runtime._write_runtime_pid(paths.get_runtime_ui_pid_path(), 71)
    monkeypatch.setattr(remote, '_record_device_access_switch', lambda *a: None)
    monkeypatch.setattr(runtime, 'get_process_command', lambda pid: ' '.join(serving.live[pid].cmdline()))

    def stop(pid, **kwargs):
        assert pid in serving.live and pid >= 42 and pid != 71
        serving.live.pop(pid)
        return True

    monkeypatch.setattr(runtime, 'stop_pid', stop)
    assert outside.ask().successes == (True,) and len(outside.answers) == 1
    history = connector_policy._history()
    original = history.read_bytes()
    assert remote.stop_connector()['ok'] and remote.connector_requested()
    assert 42 not in serving.live
    launch.admitted.clear()
    launch.pid = 43
    launch.reply = b'U'
    result = remote.restore_connector()
    assert not result['ok'] and result['error'] == 'cloudflared_spawn_failed'
    assert launch.reaped == [43] and not launch.admitted and 43 not in serving.live
    assert result['paired'] and result['enabled'] and not result['running']
    assert result['connector_presence'] == 'stopped'
    assert remote.status()['local_reconnect_available'] is True
    launch.pid = 44
    yield lambda: 'terminal:fixture'
    assert history.read_bytes() == original and not launch.comparisons


@pytest.mark.parametrize('exit_during_install', [False, True])
def test_personal_restart_needs_delivery_and_returns_to_protection(
    later_failure, serving, launch, outside, monkeypatch, exit_during_install,
):
    # A URL in the settings or even a running ordinary process is not a receipt.
    assert remote.stop(personal=later_failure)['ok'] and not remote.connector_requested()
    assert not remote.status().get('local_reconnect_available')
    result = remote.start(personal=later_failure)
    assert result['ok'] and result['network_policy']['state'] == 'unprotected'
    assert launch.admitted == [44] and launch.reaped == [43]
    outside.arm()
    assert outside.ask().successes == (True,) and len(outside.answers) == 2
    # The process may survive the UI, or exit while restore has dropped L.
    def collect(config):
        serving.live.pop(44)
        assert not remote.status(config)['running'] and not remote._state_connector('active')
        # The startup monitor is already running. A due retry must not spend
        # the delivered receipt as a routine restart while the pin is checked.
        monkeypatch.setattr(remote, '_ensure_cloudflared_pin', lambda _: None)
        due = remote._ConnectorRestartSchedule(due_at=1)
        assert not remote._restart_exited_connector(config, due, 2)

    launch.pid = 45
    with monkeypatch.context() as install:
        if exit_during_install:
            install.setattr(remote, '_ensure_cloudflared_pin', collect)
        result = remote.restore_connector()
    assert result['ok'] and result['network_policy']['state'] == 'unprotected'
    assert launch.reaped == [43, 45] and launch.admitted == [44, 45]
    assert 44 not in serving.live
    outside.arm()
    assert outside.ask().successes == (True,) and len(outside.answers) == 3
    launch.pid = 46
    launch.reply = b'A'
    result = remote.restore_connector()
    assert result['ok'] and result['network_policy']['state'] == 'applied'
    assert launch.admitted == [44, 45, 46] and 45 not in serving.live
    outside.arm()
    assert outside.ask().successes == (True,) and len(outside.answers) == 4
    assert remote.stop_connector()['ok']
    launch.pid = 47
    launch.reply = b'U'
    result = remote.restore_connector()
    assert not result['ok'] and result['local_reconnect_available'] is True
    assert launch.reaped == [43, 45, 47] and launch.admitted == [44, 45, 46]


@pytest.mark.parametrize('overlap', ['denied', 'finished', 'exited', 'stale_receipt'])
def test_two_restores_share_only_the_exact_delivered_generation(
    later_failure, serving, launch, outside, monkeypatch, overlap,
):
    assert remote.stop(personal=later_failure)['ok'] and remote.start(personal=later_failure)['ok']
    outside.arm()
    assert outside.ask().successes == (True,) and len(outside.answers) == 2
    launch.pid = 45

    def during_install(config):
        # Start-up and the authorization wake can both be between their two
        # lifecycle sections. Drive the second one to completion in that gap.
        monkeypatch.setattr(remote, '_ensure_cloudflared_pin', lambda _: None)
        if overlap in ('finished', 'exited'):
            assert remote.restore_connector()['pid'] == 45
            outside.arm()
            assert outside.ask().successes == (True,) and len(outside.answers) == 3
            if overlap == 'exited':
                serving.live.pop(45)
                assert not remote.status(config)['running']
            launch.pid = 46
        elif overlap == 'denied':
            with monkeypatch.context() as wake:
                def busy(_):
                    raise remote._ConnectorLifecycleBusy()
                wake.setattr(remote, '_ensure_cloudflared_pin', busy)
                assert remote.restore_connector()['error'] == 'remote_access_busy'
            serving.live.pop(44)
            assert not remote.status(config)['running']
            assert not remote._restart_exited_connector(config, remote._ConnectorRestartSchedule(due_at=1), 2)
            with remote._connector_lifecycle():
                assert remote._start(config, record_request=False)['error'] == 'remote_access_busy'
        else:
            receipt = remote.connector_recovery._path()
            runtime.write_json(receipt, {**runtime.read_json(receipt), 'launch': '0' * 64})

    monkeypatch.setattr(remote, '_ensure_cloudflared_pin', during_install)
    result = remote.restore_connector()
    if overlap == 'stale_receipt':
        assert not result['ok'] and result['local_reconnect_available'] and launch.admitted == [44]
    elif overlap == 'exited':
        assert not result['started'] and launch.admitted == [44, 45]
        assert runtime.read_json(remote.connector_recovery._path())['phase'] == 'delivered'
    else:
        assert result['ok'] and result['pid'] == 45 and launch.admitted == [44, 45]
    assert launch.reaped == [43, 45]


def test_queued_restore_cannot_replace_a_new_personal_request(later_failure, serving, launch, outside, monkeypatch):
    assert remote.stop(personal=later_failure)['ok'] and remote.start(personal=later_failure)['ok']
    outside.arm()
    assert outside.ask().successes == (True,) and len(outside.answers) == 2

    def replace(config):
        monkeypatch.setattr(remote, '_ensure_cloudflared_pin', lambda _: None)
        assert remote.stop()['ok']
        launch.pid = 45
        assert remote.start()['local_reconnect_available']
        assert remote.stop(personal=later_failure)['ok']
        launch.pid = 46
        assert remote.start(personal=later_failure)['ok']
        outside.arm()
        assert outside.ask().successes == (True,) and len(outside.answers) == 3
        launch.pid = 47

    monkeypatch.setattr(remote, '_ensure_cloudflared_pin', replace)
    result = remote.restore_connector()
    assert result['ok'] and not result['started'] and result['pid'] == 46
    assert 46 in serving.live and launch.admitted == [44, 46] and launch.reaped == [43, 45]


@pytest.mark.parametrize('fault', ['no_off', 'indirect_off', 'indirect_on', 'second_off', 'new_ui', 'new_pairing',
                                   'busy', 'offline', 'stale_on', 'lost_caller', 'new_request', 'write_failed'])
def test_reconnect_never_opens_the_gate_after_an_interrupted_switch(
    later_failure, serving, launch, monkeypatch, fault,
):
    from vibe import connector_recovery

    def denied(**kwargs):
        raise OSError

    if fault == 'write_failed':
        monkeypatch.setattr(connector_recovery, '_write', denied)
    if fault == 'stale_on':
        # On was dispatched before Off, but its installer only returned afterwards.
        monkeypatch.setattr(remote, '_ensure_cloudflared_pin', lambda _: remote.stop(personal=later_failure) and None)
    elif fault != 'no_off':
        assert remote.stop(personal=None if fault == 'indirect_off' else later_failure)['ok']
    if fault == 'second_off':
        assert remote.stop()['ok']
    elif fault == 'new_ui':
        serving.live[71].token = 'replacement'
        runtime._write_runtime_pid(paths.get_runtime_ui_pid_path(), 71)
    elif fault == 'new_pairing':
        serving.config.remote_access.vibe_cloud.instance_secret = 'another-fixture'
        serving.config.save()
    elif fault == 'busy':
        remote._candidate_pid_path().write_text('invalid')
    elif fault == 'offline':
        monkeypatch.setattr(remote.psutil, 'net_if_stats', dict)
    elif fault == 'new_request':
        launch.before_exec = lambda pid: remote._connector_requested_path().unlink()
    elif fault == 'lost_caller':
        # Change the answer only after the ordinary child has been created.
        hand = later_failure()
        def leave(pid):
            nonlocal hand
            hand = None
        launch.before_exec = leave
        later_failure = lambda: hand
    assert not remote.start(personal=None if fault == 'indirect_on' else later_failure)['ok']
    assert not launch.admitted and launch.reaped == [43, 44]


@pytest.mark.parametrize('fault', ['no_return', 'another_connection', 'off_during_return', 'launch_failed'])
def test_an_attempt_is_not_a_reusable_reconnect(later_failure, launch, outside, fault):
    assert remote.stop(personal=later_failure)['ok']
    if fault == 'launch_failed':
        launch.defect = 'ordinary_exit'
    result = remote.start(personal=later_failure)
    assert result['ok'] == (fault != 'launch_failed')
    if result['ok']:
        outside.arm()
        if fault == 'another_connection':
            outside.fault = fault
            outside.ask()
            assert len(outside.answers) == 1
        elif fault == 'off_during_return':
            outside.during_return = remote.stop_connector
            outside.ask()
            assert len(outside.answers) == 2
    launch.defect = None
    launch.pid = 45
    assert not remote.restore_connector()['ok']
    assert launch.admitted == [44] and launch.reaped[-1] == 45


@pytest.mark.parametrize('source', ['local', 'forwarded', 'delegated', 'remote', 'agent', 'unknown', 'indirect_stop',
                                    'unavailable', 'connector'])
def test_reconnect_web_admission_uses_both_actual_callers(later_failure, launch, outside, monkeypatch, source):
    from vibe import authorization, local_caller, ui_server as ui

    monkeypatch.setattr(ui, '_ensure_remote_access_monitoring', lambda: None)
    base = 'http://127.0.0.1:5013'
    seen = []

    def caller(client, server, *, require_identity=False):
        assert require_identity and client == outside.client and server == ('127.0.0.1', 5013)
        seen.append(action)
        if blocked and source == 'unknown':
            raise local_caller.CallerGone
        return local_caller.Caller('fixture', 'started by Avibe' if blocked and source == 'agent' else None)

    monkeypatch.setattr(local_caller, 'local_caller', caller)
    for action, endpoint in [('stop', ui.remote_access_stop), ('start', ui.remote_access_start)]:
        blocked = action == ('stop' if source == 'indirect_stop' else 'start')
        headers = {'Origin': base}
        if blocked and source in ('forwarded', 'indirect_stop'):
            headers['X-Forwarded-For'] = '192.0.2.10'
        if blocked and source == 'delegated':
            headers['X-Avibe-Delegated-Caller'] = 'fixture'
        with ui.app.test_request_context('/api/remote-access/' + action, base_url=base, method='POST', headers=headers,
                                         json={'personal': True, 'local_reconnect_available': True}) as request:
            request._request.scope['client'] = outside.client
            origin = local_origin._Origin.LOCAL
            if blocked and source in ('unavailable', 'connector'):
                origin = local_origin._Origin[source.upper()]
            request._request.scope['state'] = {local_origin._KEY: SimpleNamespace(sock=outside.sock),
                                               local_origin._RESULT: origin}
            ui.g.authorization_context = authorization.AuthorizationContext(instance_role='owner',
                                                                          is_remote=blocked and source == 'remote')
            _, status = endpoint()
            assert status == (200 if action == 'stop' or source == 'local' else 400)
    assert launch.admitted == ([44] if source == 'local' else [])
    if source == 'local':
        assert set(seen) == {'stop', 'start'}


@pytest.mark.parametrize('source', ['terminal', 'ssh', 'agent', 'pages', 'unknown', 'another_terminal'])
def test_reconnect_cli_admission_uses_the_existing_terminal_check(later_failure, launch, monkeypatch, source):
    from vibe import cli, local_caller, remote_login_agent, remote_rebind

    monkeypatch.setattr(remote_login_agent, '_inside_avibe', lambda: False)
    monkeypatch.setattr(remote_login_agent, 'still_runs', lambda: False)
    monkeypatch.setattr(remote, 'avibe_state', lambda: None)
    monkeypatch.setattr(remote_rebind, '_interactive', lambda: source != 'agent')
    monkeypatch.setattr(cli, '_in_ssh_session', lambda: source == 'ssh')
    monkeypatch.setattr(cli.os, 'getsid', lambda pid: 71)

    def agent():
        if source == 'unknown':
            raise local_caller.CallerGone
        return source == 'pages'

    monkeypatch.setattr(local_caller, 'agent_at_terminal', agent)
    args = SimpleNamespace(json=False)
    assert cli.cmd_remote_stop(args) == 0
    if source == 'another_terminal':
        monkeypatch.setattr(cli.os, 'getsid', lambda pid: 41)
    assert cli.cmd_remote_start(args) == (0 if source == 'terminal' else 1)
    assert launch.admitted == ([44] if source == 'terminal' else [])


@pytest.mark.parametrize('fault', ['echo', 'mismatch', 'another_connection', 'other_listener', 'closed', 'missing_socket',
                                   'other_process', 'lost_reply', 'status', 'reused', 'withdrawn', 'rebound', 'paused', 'late'])
def test_only_the_matching_round_trip_counts(outside, serving, monkeypatch, fault):
    now = [10.0]
    monkeypatch.setattr(delivery, 'time', SimpleNamespace(monotonic=lambda: now[0]))

    def during_return():
        if fault == 'reused':
            serving.live[42].token = 'different'
        if fault == 'withdrawn':
            remote._pid_path().unlink()
        if fault == 'rebound':
            serving.config.remote_access.vibe_cloud.public_url = 'https://different.invalid'
            serving.config.save()
        if fault == 'paused':
            outside.pause()
            outside.arm()
        if fault == 'late':
            now[0] += 4

    outside.fault = fault
    outside.during_return = during_return
    assert outside.ask().successes == (fault != 'lost_reply',)
    assert len(outside.questions) == 1
    assert bool(outside.answers) == (fault in {'lost_reply', 'status', 'reused', 'withdrawn', 'rebound', 'paused', 'late'})
    assert connector_policy.first_use()


def test_a_cached_answer_does_not_confirm_a_later_challenge(outside):
    outside.during_return = outside.pause
    outside.ask()
    assert len(outside.answers) == 1 and connector_policy.first_use()
    outside.arm()
    outside.fault = 'cache'
    assert outside.ask().successes == (True,)
    assert len(outside.questions) == 2 and connector_policy.first_use()
    outside.fault = outside.during_return = None
    outside.ask()
    assert not connector_policy.first_use()
    assert outside.arm() is None
    outside.ask()
    assert len(outside.questions) == 3


@pytest.mark.parametrize('fault', ['pause', 'contended', 'pending', 'cut', 'denied'])
def test_delivery_and_retirement_share_one_decision(outside, monkeypatch, fault):
    trial = outside.arm()
    outside.fault = 'gateway'
    outside.ask()  # Retirement must be otherwise eligible, even with a question pending.
    outside.fault = None
    trial.since -= 121
    stopped = []
    monkeypatch.setattr(runtime, 'stop_pid', lambda pid, **kw: stopped.append(pid) or False)
    monkeypatch.setattr(remote.tunnel_renewal, '_metrics', lambda rec, path: _configured_origin()
                        if path == '/config' else b'{"status":200,"readyConnections":1}')
    monkeypatch.setattr(remote.tunnel_renewal, 'lane_busy', lambda **kw: False)
    monkeypatch.setattr(remote, '_RECOVERY_THREAD', None)
    if fault == 'pause':
        # The delayed worker was dispatched before an ABA change on the same URL.
        window = outside.probe.window(outside.session)
        outside.pause()
        assert outside.arm() is not trial
        remote.tunnel_quality.probe_request_path(window, outside.url, attempts=1)
        assert len(outside.questions) == 1 and connector_policy.first_use()
        assert not outside.retry(trial)
    else:
        def before_return():
            if fault == 'cut':
                monkeypatch.setattr('vibe.binding_cut.held', lambda: True)
            elif fault == 'denied':
                monkeypatch.setattr('vibe.binding_health.connector_start_denial', lambda cfg: 'binding_rejected')
            elif fault == 'pending':
                assert not outside.retry(trial)

        outside.during_return = before_return
        if fault == 'contended':
            with monkeypatch.context() as m:
                def busy(**kwargs):
                    raise remote._ConnectorLifecycleBusy()
                m.setattr(remote, '_connector_lifecycle', busy)
                outside.ask()
            assert connector_policy.first_use()
            assert not outside.retry(trial)
            outside.arm()
        else:
            outside.ask()
        assert len(outside.answers) == 1
        assert connector_policy.first_use() == (fault in ('cut', 'denied'))
    assert stopped == []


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


@pytest.mark.parametrize('mode', ['unregistered', 'ready', 'unknown', 'late_success', 'busy', 'denied',
                                  'cut', 'not_stopped', 'offline', 'unknown_link', 'spare_marker', 'spare_record',
                                  'wrong_origin', 'not_configured', 'unreadable', 'claim_failed', 'wrong_unregistered',
                                  'late_registration', 'success_race', 'changed_launch', 'late_inspection',
                                  'lost_link', 'stop_sent', 'claim_read', 'claim_replaced'])
def test_only_a_confirmed_undeliverable_launch_allows_one_switch(
    serving, launch, outside, monkeypatch, mode,
):
    monkeypatch.setattr(remote.tunnel_renewal, 'lane_busy', lambda **kw: False)
    monkeypatch.setattr(remote, '_RECOVERY_THREAD', object() if mode == 'busy' else None)

    never = mode in ('unregistered', 'wrong_unregistered', 'late_registration')
    reads = []

    def metrics(record, path):
        reads.append(path)
        if path == '/config':
            if mode in ('wrong_origin', 'wrong_unregistered'):
                return _configured_origin('http://127.0.0.1:5014')
            if mode == 'unreadable':
                raise OSError
            return _configured_origin(version=-1 if never or mode == 'not_configured' else 1)
        assert path == '/ready'
        if mode == 'unknown':
            raise OSError
        if never and not (mode == 'late_registration' and reads.count('/ready') > 1):
            return b'{"status":503,"readyConnections":0}'
        return b'{"status":200,"readyConnections":1}'

    stopped = []

    def stop(pid, *, timeout, process, on_signaled=None):
        assert process is serving.live[pid]
        if mode == 'not_stopped':
            return False
        if on_signaled:
            on_signaled()
        if mode == 'stop_sent':
            return False
        stopped.append(pid)
        serving.live.pop(pid)
        launch.pid = pid + 1
        return True

    monkeypatch.setattr(remote.tunnel_renewal, '_metrics', metrics)
    monkeypatch.setattr(runtime, 'stop_pid', stop)
    outside.pause()
    original = outside.arm(registered=not never)
    if never:
        original.unregistered_since -= 121
    assert not outside.retry(original)
    if mode == 'denied':
        monkeypatch.setattr('vibe.binding_health.connector_start_denial', lambda cfg: 'binding_rejected')
    elif mode == 'cut':
        monkeypatch.setattr('vibe.binding_cut.held', lambda: True)
    elif mode == 'offline':
        monkeypatch.setattr(remote.psutil, 'net_if_stats', lambda: {'test0': SimpleNamespace(isup=False)})
    elif mode == 'unknown_link':
        monkeypatch.setattr(remote.psutil, 'net_if_stats', lambda: {})
    elif mode == 'spare_marker':
        remote._candidate_pid_path().write_text('invalid')
    elif mode == 'spare_record':
        runtime.write_json(remote._state_path(), {**remote._read_state(), 'draining': 'invalid'})
    elif mode in ('claim_failed', 'success_race', 'changed_launch', 'late_inspection', 'lost_link', 'claim_read', 'claim_replaced'):
        write = runtime.write_json

        def reserve(path, data):
            if path.name == 'connector-comparison.json':
                if mode == 'claim_failed':
                    raise OSError
                if mode == 'success_race':
                    connector_policy.remember_delivery(original.active)
                if mode == 'changed_launch':
                    serving.live[42].token = 'replacement'
                if mode == 'late_inspection':
                    monkeypatch.setattr(delivery, '_inspecting', 1)
                if mode == 'lost_link':
                    monkeypatch.setattr(remote.psutil, 'net_if_stats', lambda: {})
                if mode == 'claim_replaced':
                    data = {'boot': 'another'}
                if mode == 'claim_read':
                    read = runtime.read_json

                    def unreadable(marker):
                        if marker == path:
                            monkeypatch.setattr(runtime, 'read_json', read)
                            return None
                        return read(marker)
                    monkeypatch.setattr(runtime, 'read_json', unreadable)
            write(path, data)
        monkeypatch.setattr(runtime, 'write_json', reserve)
    outside.fault = None if mode == 'late_success' else 'gateway'
    outside.ask()
    original.since -= 119
    assert not outside.retry(original) and not stopped
    original.since -= 1
    outside.retry(original)
    assert not outside.retry(original)
    fallback = mode in ('unregistered', 'ready')
    assert stopped == ([42] if fallback else [])
    report = remote.status(serving.config)['network_policy']
    if fallback:
        reason = 'delivery' if mode == 'ready' else 'registration'
        assert report == {'schema_version': 1, 'state': 'unprotected', 'reason': reason}
        assert remote.runtime_status_payload(serving.config)['network_policy'] == report
        assert launch.admitted == [42, 43]
        assert connector_policy.first_use() and len(launch.comparisons) == 1
        assert not connector_policy.tried_unreachable(str(serving.binary))
    elif mode == 'changed_launch':
        assert report['state'] == 'unknown'
    elif mode not in ('spare_marker', 'spare_record'):
        assert report['state'] == 'applied'
    claim = paths.get_state_dir() / 'connector-comparison.json'
    if mode == 'claim_replaced':
        assert runtime.read_json(claim) == {'boot': 'another'}
    else:
        assert claim.exists() is (fallback or mode == 'stop_sent')
    if mode == 'late_success':
        assert not connector_policy.first_use() and outside.arm() is None


@pytest.fixture
def ordinary(serving, launch, outside, monkeypatch):
    """Drive the real comparison, including the publication barrier and restart."""
    from tests.test_tunnel_recovery_budget import Clock

    clock = Clock()
    clock.sleep = lambda seconds: setattr(clock, 'now', clock.now + seconds)
    ctx = SimpleNamespace(stopped=[], reads=[], clock=clock, registered=True, config=_configured_origin())
    monkeypatch.setattr(remote.tunnel_renewal, 'lane_busy', lambda **kw: False)
    monkeypatch.setattr(remote, '_RECOVERY_THREAD', None)
    monkeypatch.setattr(delivery, '_ordinary_return', None)

    def stop(pid, *, timeout, process, on_signaled=None):
        assert process is serving.live[pid] and process.token == f'birth-{pid}'
        if on_signaled:
            on_signaled()
        serving.live.pop(pid)
        ctx.stopped.append(pid)
        launch.pid = pid + 1
        return True

    def metrics(record, path):
        assert record == remote._state_connector('active')
        if path == '/config':
            ctx.reads.append(clock.now)
            return ctx.config() if callable(ctx.config) else ctx.config
        assert path == '/ready'
        return (b'{"status":200,"readyConnections":1}' if ctx.registered else b'{"status":503,"readyConnections":0}')

    def begin(reason='launcher'):
        def admitted(pid):
            record = remote._state_connector('active')
            if record['network_policy']['state'] == 'unprotected':
                assert comparison.pending(record) and record['network_policy']['comparing'] == [71, 'owner']
                ctx.published = record

        launch.during_exec = admitted
        if reason in ('registration', 'delivery'):
            ctx.registered = reason == 'delivery'
            outside.pause()
            trial = outside.arm(registered=ctx.registered)
            trial.since -= 121
            if not ctx.registered:
                trial.unregistered_since -= 121
            outside.fault = 'gateway'
            outside.ask()
            assert outside.retry(trial) and ctx.stopped == [42]
            outside.fault = None
            ctx.registered = True
        else:
            serving.live.pop(42)
            assert not remote.status(serving.config)['running']
            launch.pid = 43
            if reason == 'early_exit':
                launch.defect = 'exited'
                for _ in range(2):
                    assert not remote.start(serving.config)['ok']
            else:
                launch.reply = b'U'
            assert remote.start(serving.config)['ok']
            launch.defect, launch.reply = None, b'A'
        (ctx.args,) = launch.comparisons
        launch.during_exec = None
        active = ctx.args[0]
        assert ctx.published == active == remote._state_connector('active')
        assert active['network_policy']['reason'] == reason
        assert not comparison.available(str(serving.binary))
        clock.now = ctx.begin_at = active['network_policy']['launched_at']
        # Keep monotonic deadlines separate from the persistent wall clock.
        clock.time = lambda: 1_800_000_000 + clock.now - ctx.begin_at
        monkeypatch.setattr(comparison, 'time', clock)
        monkeypatch.setattr(connector_policy, 'time', clock)
        ctx.reads.clear()
        ctx.stopped.clear()
        return active

    ctx.begin = begin
    monkeypatch.setattr(runtime, 'stop_pid', stop)
    monkeypatch.setattr(remote.tunnel_renewal, '_metrics', metrics)
    return ctx


@pytest.mark.parametrize('reason', ['launcher', 'early_exit', 'registration', 'delivery'])
def test_only_a_successful_comparison_keeps_the_ordinary_launch(ordinary, serving, launch, outside, reason):
    ctx = ordinary
    active = ctx.begin(reason)
    if reason == 'delivery':
        outside.arm()
        outside.ask()
        assert len(outside.answers) == 1 and delivery.comparison_returned(active, outside.url)
    comparison._run(*ctx.args)
    assert ctx.reads and not ctx.stopped and remote._read_pid() == 43
    assert not comparison.pending(remote._state_connector('active'))
    assert remote.status(serving.config)['network_policy']['reason'] == 'tried_unreachable'
    assert connector_policy.first_use() and connector_policy.tried_unreachable(str(serving.binary))
    for days, expected in [(29, 'unprotected'), (30, 'applied')]:
        serving.live.pop(launch.pid)
        launch.pid += 1
        ctx.clock.now = ctx.begin_at + days * 86400
        assert remote.start(serving.config)['network_policy']['state'] == expected
        assert len(launch.comparisons) == 1


@pytest.mark.parametrize('gap', ['config', 'birth', 'image', 'history', 'request', 'lock', 'publication',
                                 'commit_config', 'commit_birth', 'commit_ready', 'commit_state'])
def test_delivery_comparison_waits_out_a_missing_local_read(ordinary, serving, outside, monkeypatch, gap):
    ctx = ordinary
    active = ctx.begin('delivery')
    outside.arm()
    sleep = ctx.clock.sleep
    missed = []

    def advance(seconds):
        sleep(seconds)
        if len(ctx.reads) >= 1 and not outside.answers:
            outside.ask()  # A real return, after the first matching config.

    ctx.clock.sleep = advance
    metrics = remote.tunnel_renewal._metrics
    birth = runtime.process_start_token
    image = serving.live[43]._proc.exe
    signature = remote._running_signature

    def skip(kind):
        if gap == kind and not missed and outside.answers:
            missed.append(ctx.clock.now)
            return True
        return False

    def interrupted(record, path):
        if path == '/config' and skip('config' if len(ctx.reads) == 1 else 'commit_config'):
            raise OSError
        if path == '/ready' and len(ctx.reads) >= 3 and skip('commit_ready'):
            raise OSError
        return metrics(record, path)

    def token(pid):
        if pid == 43 and skip('birth' if len(ctx.reads) == 1 else 'commit_birth'):
            return None
        return birth(pid)

    def executable():
        if skip('image'):
            raise remote.psutil.AccessDenied(43)
        return image()

    if gap in ('history', 'request'):
        path = connector_policy._history() if gap == 'history' else remote._connector_requested_path()
        stat = Path.stat

        def unavailable(self, *args, **kwargs):
            if self == path and skip(gap):
                raise PermissionError
            return stat(self, *args, **kwargs)
        monkeypatch.setattr(Path, 'stat', unavailable)
        # Python 3.15's Path.lstat no longer goes through Path.stat.
        monkeypatch.setattr(Path, 'lstat', lambda self: unavailable(self, follow_symlinks=False))
    if gap in ('lock', 'publication'):
        name = '_connector_lifecycle' if gap == 'lock' else '_launch_state'
        original = getattr(remote, name)

        def inaccessible(*args, **kwargs):
            if skip(gap):
                raise OSError
            return original(*args, **kwargs)
        monkeypatch.setattr(remote, name, inaccessible)
    monkeypatch.setattr(remote.tunnel_renewal, '_metrics', interrupted)
    monkeypatch.setattr(runtime, 'process_start_token', token)
    monkeypatch.setattr(serving.live[43]._proc, 'exe', executable)
    monkeypatch.setattr(remote, '_running_signature', lambda pid: None if skip('commit_state') else signature(pid))
    comparison._run(*ctx.args)
    assert missed and delivery.comparison_returned(active, outside.url)
    assert not ctx.stopped and remote._read_pid() == 43
    assert missed[0] < ctx.clock.now < ctx.begin_at + 2
    assert not comparison.pending(remote._state_connector('active'))
    assert connector_policy.tried_unreachable(str(serving.binary)) and connector_policy.first_use()


@pytest.mark.parametrize('failure', [
    'not_ready', 'wrong_port', 'other_host', 'second_origin', 'only_status', 'other_name', 'malformed',
    'no_config', 'late_config', 'not_configured', 'lost_config', 'changed_at_commit', 'lost_ready',
    'late_registration', 'no_answer', 'wrong_socket', 'stopped', 'new_port', 'protected_success', 'owner_exit',
    'other_url', 'contradictory_ready', 'lost_ui', 'changed_final_birth',
])
def test_failed_comparison_reclaims_only_its_launch_without_a_second_try(ordinary, serving, launch, outside, failure, monkeypatch):
    ctx = ordinary
    active = ctx.begin('delivery' if failure in ('no_answer', 'wrong_socket', 'lost_config', 'other_url') else 'launcher')
    if failure in ('not_ready', 'wrong_port'):
        ctx.registered = False
    if failure == 'wrong_port':
        ctx.config = _configured_origin('http://127.0.0.1:5014')
    elif failure == 'other_host':
        ctx.config = _configured_origin('http://192.0.2.1:5013')
    elif failure == 'second_origin':
        ctx.config = _configured_origin(extra=[{'service': 'ssh://127.0.0.1:22'}])
    elif failure == 'only_status':
        ctx.config = _configured_origin('http_status:503')
    elif failure == 'other_name':
        ctx.config = _configured_origin().replace(b'alex.', b'other.')
    elif failure == 'malformed':
        ctx.config = _configured_origin(version=True)
    elif failure == 'not_configured':
        ctx.config = _configured_origin(version=-1)
    elif failure == 'no_config':
        def unavailable():
            raise OSError
        ctx.config = unavailable
    elif failure in ('late_config', 'late_registration', 'lost_config', 'changed_at_commit', 'lost_ready'):
        def changed():
            if failure == 'late_config':
                if len(ctx.reads) == 1:
                    return _configured_origin(version=-1)
                ctx.clock.sleep(5)
            if failure == 'late_registration':
                ctx.clock.sleep(120)
            if len(ctx.reads) > 1:
                if failure == 'lost_config':
                    raise OSError
                if failure == 'changed_at_commit':
                    return _configured_origin('http_status:503')
                if failure == 'lost_ready':
                    ctx.registered = False
            return _configured_origin()
        ctx.config = changed
    elif failure == 'changed_final_birth':
        birth = runtime.process_start_token

        def changed_once(pid):
            if pid == 43 and len(ctx.reads) == 2:
                monkeypatch.setattr(runtime, 'process_start_token', birth)
                return 'another-lifetime'
            return birth(pid)
        monkeypatch.setattr(runtime, 'process_start_token', changed_once)
    elif failure == 'other_url':
        outside.url = 'https://other.avibe.bot/health'
        outside.probe.arm(active, outside.url, registered=True)
        outside.ask()
        assert len(outside.answers) == 1
    elif failure == 'contradictory_ready':
        monkeypatch.setattr(remote.tunnel_renewal, '_metrics', lambda rec, path: _configured_origin()
                            if path == '/config' else b'{"status":503,"readyConnections":1}')
    elif failure == 'lost_ui':
        monkeypatch.setattr(remote, 'origin_service_for_pairing', lambda cfg: 'http://[::1]:5013')
    elif failure == 'wrong_socket':
        outside.fault = 'other_process'
        outside.arm()
        outside.ask()
        assert outside.questions and not delivery.comparison_returned(active, outside.url)
    elif failure == 'stopped':
        remote._connector_requested_path().unlink()
    elif failure == 'new_port':
        monkeypatch.setenv('VIBE_UI_PORT', '5014')
    elif failure == 'protected_success':
        connector_policy.remember_delivery(serving.state['active'])
    if failure == 'owner_exit':
        serving.live.pop(71)
        remote._reconcile_connector_lifecycle()
    else:
        comparison._run(*ctx.args)
    assert ctx.stopped == [43]
    if failure == 'stopped':
        assert remote._read_pid() is None
    else:
        assert remote._read_pid() == 44 and remote._state_connector('active')['network_policy']['state'] == 'applied'
    assert 'passed_at' not in runtime.read_json(paths.get_state_dir() / 'connector-comparison.json')
    assert not comparison.available(str(serving.binary)) and len(launch.comparisons) == 1
    elapsed = round(ctx.clock.now - ctx.begin_at, 6)  # 0.2 s steps do not add up to exactly 120.
    if failure in ('wrong_port', 'changed_at_commit', 'no_config', 'not_ready', 'no_answer'):
        ctx.clock.sleep(601)
        assert not comparison.available(str(serving.binary))
    if failure == 'wrong_port':
        assert len(ctx.reads) == 1
    elif failure in ('not_configured', 'no_config'):
        assert 5 <= elapsed < 5.3 and 24 <= len(ctx.reads) <= 26
    elif failure in ('not_ready', 'wrong_socket', 'no_answer'):
        assert 120 <= elapsed < 120.3
    elif failure in ('lost_config', 'lost_ready'):
        assert 120 <= elapsed < 120.3
    elif failure in ('changed_at_commit', 'changed_final_birth'):
        assert len(ctx.reads) == 2 and elapsed < 1


@pytest.mark.parametrize('unreadable', ['owner', 'child'])
def test_monitor_does_not_end_a_live_comparison_on_a_missing_read(ordinary, serving, monkeypatch, unreadable):
    active = ordinary.begin()
    with monkeypatch.context() as incomplete:
        if unreadable == 'owner':
            incomplete.setattr(serving.live[71], 'token', None)
        else:
            inspect = remote._cloudflared_pid_state
            incomplete.setattr(remote, '_cloudflared_pid_state', lambda pid: 'unknown' if pid == 43 else inspect(pid))
        remote._reconcile_connector_lifecycle()
        assert not ordinary.stopped and remote._state_connector('active') == active
    comparison._run(*ordinary.args)
    assert not ordinary.stopped and connector_policy.tried_unreachable(str(serving.binary))


@pytest.mark.parametrize('case', ['reused_child', 'reused_owner', 'expired', 'other_slot', 'changed_slot',
                                  'lost_birth', 'launch_again', 'spare', 'thread_failed', 'state_write', 'cache_write'])
def test_pending_comparison_is_not_an_ordinary_active(case, ordinary, serving, launch, monkeypatch):
    ctx = ordinary
    active = ctx.begin()
    if case == 'reused_child':
        serving.live[43].token = 'replacement'
        serving.live.pop(71)
    elif case == 'lost_birth':
        serving.live[43].token = None
        serving.live.pop(71)
    elif case == 'reused_owner':
        serving.live[71].token = 'replacement'
    elif case == 'expired':
        ctx.clock.sleep(121)
    elif case == 'other_slot':
        remote._replace_state_connector('draining', serving.slot(49, 5154, 'applied'))
        serving.live.pop(71)
    elif case == 'changed_slot':
        remote._replace_state_connector('active', serving.slot(49, 5154, 'applied'))
    elif case == 'launch_again':
        assert not remote.start(serving.config)['started']
    elif case == 'spare':
        with remote._RECOVERY_LOCK:
            assert remote._connector_lane_reserved_locked()
        launch.pid = 49
        with pytest.raises(connector_policy.HandoverFailed):
            remote._start_candidate_connector(serving.config, str(serving.binary), 'quic')
    if case == 'thread_failed':
        def failed(**kwargs):
            raise RuntimeError
        monkeypatch.setattr(comparison, 'threading', SimpleNamespace(Thread=failed))
        with remote._connector_lifecycle(required=True), remote._CONNECTOR_LOCK:
            with pytest.raises(connector_policy.HandoverFailed):
                launch.start_worker(*ctx.args)
        assert ctx.stopped == [43] and not remote._read_pid()
        return
    if case in ('state_write', 'cache_write'):
        write = runtime.write_json
        def fails(path, data):
            if case == 'state_write' and path == remote._state_path() and data.get('pid') == 43:
                raise OSError
            if case == 'cache_write' and path.name == 'connector-comparison.json':
                raise OSError
            write(path, data)
        monkeypatch.setattr(runtime, 'write_json', fails)
        comparison._run(*ctx.args)
    else:
        comparison.reconcile(active)
    if case in ('state_write', 'cache_write', 'expired'):
        ctx.clock.sleep(601)
        assert comparison.available(str(serving.binary)) is (case != 'expired')
    if case in ('reused_owner', 'expired', 'state_write'):
        assert ctx.stopped == [43] and remote._read_pid() == 44
        assert remote._state_connector('active')['network_policy']['state'] == 'applied'
    elif case == 'other_slot':
        assert ctx.stopped == [43] and remote._state_connector('draining')['pid'] == 49
    else:
        assert not ctx.stopped and 43 in serving.live
        if case == 'cache_write':
            assert not comparison.pending(remote._state_connector('active'))
    assert not connector_policy.tried_unreachable(str(serving.binary))


def test_withdrawal_retries_only_the_pending_lifetime_without_restarting(ordinary, serving, launch, monkeypatch):
    from vibe import binding_health

    ctx = ordinary
    active = ctx.begin()
    reports = []
    monkeypatch.setattr(remote, '_report_runtime_status_async', lambda cfg, **kw: reports.append(kw))
    monkeypatch.setattr(runtime, 'database_migration_in_progress', lambda: False)
    serving.config.remote_access.vibe_cloud.instance_secret = 'fixture-only'
    serving.config.save()
    epoch = binding_health.pairing_epoch(serving.config)
    assert epoch
    binding_health._set(serving.config, rejected=True, withdrawn=True)
    assert binding_health.connector_start_denial(serving.config) == 'binding_rejected'
    serving.live[43].token = None
    remote._stop_withdrawn_connector(epoch)
    assert not ctx.stopped and remote._state_connector('active') == active
    assert reports == [{'event': 'stop_failed', 'last_error': 'cloudflared_process_unknown'}]
    serving.live[43].token = 'birth-43'
    comparison._run(*ctx.args)
    assert ctx.stopped == [43] and not remote._read_pid() and remote.connector_requested()
    assert 44 not in launch.admitted and not connector_policy.tried_unreachable(str(serving.binary))


@pytest.mark.parametrize('lifetime', ['same', 'unknown', 'replacement', 'spare', 'spare_marker'])
def test_pairing_change_can_replace_only_its_verified_pending_launch(ordinary, serving, launch, lifetime):
    ctx = ordinary
    active = ctx.begin()
    serving.config.remote_access.vibe_cloud.tunnel_token = 'new-fixture'
    serving.config.save()
    if lifetime == 'spare':
        remote._replace_state_connector('candidate', serving.slot(49, 5154, 'applied'))
    elif lifetime == 'spare_marker':
        remote._candidate_pid_path().write_text('invalid')
    elif lifetime != 'same':
        serving.live[43].token = None if lifetime == 'unknown' else 'replacement'
    result = remote.start(serving.config)
    if lifetime == 'same':
        assert result['ok'] and result['started'] and result['network_policy']['state'] == 'applied'
        assert ctx.stopped == [43] and remote._read_pid() == 44
        comparison._run(*ctx.args)
        assert ctx.stopped == [43] and remote._read_pid() == 44 and len(launch.comparisons) == 1
    else:
        assert not result['ok'] and not ctx.stopped and remote._state_connector('active') == active


@pytest.mark.parametrize('event', ['new_boot', 'late_exit', 'missing_marker', 'revoked', 'hold', 'unknown_boot'])
def test_interrupted_trial_does_not_block_a_requested_protected_restart(ordinary, serving, launch, monkeypatch, event):
    ctx = ordinary
    ctx.begin()
    serving.live.pop(71)
    if event in ('late_exit', 'missing_marker'):
        serving.live.pop(43)
        launch.pid = 44
        if event == 'missing_marker':
            remote._pid_path().unlink()
    if event == 'hold':
        monkeypatch.setattr('vibe.binding_cut.held', lambda: True)
    if event == 'revoked':
        monkeypatch.setattr('vibe.binding_health.connector_start_denial', lambda config: 'binding_rejected')
    remote._reconcile_connector_lifecycle()
    if event in ('revoked', 'hold'):
        assert ctx.stopped == [43] and remote._read_pid() is None
    else:
        assert remote._read_pid() == 44
        assert remote._state_connector('active')['network_policy']['state'] == 'applied'
    binary = str(serving.binary)
    if event in ('new_boot', 'unknown_boot'):
        monkeypatch.setattr(comparison, '_boot', lambda: 'boot-b' if event == 'new_boot' else None)
    assert comparison.available(binary) is (event == 'new_boot')


@pytest.mark.parametrize('fault', ['before_permit', 'future', 'bad_start', 'bad_id', 'clock_jump', 'reboot'])
def test_reservation_survives_owner_exit_before_permission(ordinary, serving, launch, monkeypatch, fault):
    from tests.test_tunnel_recovery_budget import Clock

    clock = Clock()
    clock.now = 100
    monkeypatch.setattr(comparison, 'time', clock)
    binary = str(serving.binary)
    path = paths.get_state_dir() / 'connector-comparison.json'
    with comparison.reservation(binary):
        data = runtime.read_json(path)
    assert not path.exists()  # A normal return before permission refunds the reservation.
    if fault == 'future':
        data['started'] = 101
    if fault == 'bad_start':
        data['started'] = True
    if fault == 'bad_id':
        data['reservation'] = 'broken'
    if fault == 'reboot':
        monkeypatch.setattr(comparison, '_boot', lambda: 'boot-b')
    runtime.write_json(path, data)  # Abrupt exit: no finally or in-memory worker.
    if fault in ('future', 'bad_start', 'bad_id', 'reboot'):
        assert comparison.available(binary)
    else:
        if fault == 'clock_jump':
            clock.time = lambda: 1_900_000_000
        clock.now = 699
        assert not comparison.available(binary)
        clock.now = 700
        assert comparison.available(binary)


@pytest.mark.parametrize('event', ['off_on', 'new_pair', 'pause', 'owner_exit', 'late_restart', 'withdrawal',
                                   'during_commit', 'slow_stop', 'failed_write', 'failed_verdict'])
def test_interruption_cools_down_before_another_comparison(ordinary, serving, launch, monkeypatch, event):
    from vibe import binding_health

    monkeypatch.setattr(remote, '_record_device_access_switch', lambda *a, **kw: None)
    ordinary.begin()
    original = ordinary.args
    binary = str(serving.binary)
    launch.reply = b'U'  # The protected launcher still cannot serve after the interruption.
    clock = ordinary.clock
    claim = paths.get_state_dir() / 'connector-comparison.json'
    started = runtime.read_json(claim)['started']
    clock.sleep(38)
    if event == 'off_on':
        assert remote.stop(serving.config)['ok'] and not remote.connector_requested()
    elif event == 'new_pair':
        serving.config.remote_access.vibe_cloud.tunnel_token = 'changed-fixture'
        serving.config.save()
        assert not remote.start(serving.config)['ok']
    elif event == 'pause':
        with monkeypatch.context() as paused:
            paused.setattr('vibe.binding_cut.held', lambda: True)
            comparison._run(*original)
    elif event == 'withdrawal':
        with monkeypatch.context() as paused:
            paused.setattr(binding_health, 'connector_start_denial', lambda cfg: 'binding_rejected')
            comparison._run(*original)
    elif event == 'during_commit':
        def pause():
            if len(ordinary.reads) == 2:
                remote._connector_requested_path().unlink()
            return _configured_origin()
        ordinary.config = pause
        comparison._run(*original)
        assert len(ordinary.reads) == 2 and not remote.connector_requested()
        ordinary.config = _configured_origin()
    elif event == 'slow_stop':
        with monkeypatch.context() as slow:
            slow.setattr(runtime, 'stop_pid', lambda *args, **kw: False)
            assert not remote.stop(serving.config)['ok']
        clock.sleep(100)
        assert remote.stop(serving.config)['ok']
    elif event in ('failed_write', 'failed_verdict'):
        write = runtime.write_json
        failed = []

        def fail(path, data):
            if path == (remote._state_path() if event == 'failed_write' else claim):
                failed.append(path)
                clock.sleep(100)
                raise OSError
            write(path, data)
        if event == 'failed_verdict':
            ordinary.config = _configured_origin('http_status:404')
        with monkeypatch.context() as disk:
            disk.setattr(runtime, 'write_json', fail)
            comparison._run(*original)
        assert len(failed) == 1
        ordinary.config = _configured_origin()
    else:
        serving.live.pop(71)
        if event == 'late_restart':
            clock.sleep(150)
        remote._reconcile_connector_lifecycle()
        serving.live[71] = SimpleNamespace(token='owner')
    assert ordinary.stopped == [43] and not remote._read_pid()
    assert not remote.start(serving.config)['ok'] and not comparison.available(binary)
    assert len(launch.comparisons) == 1
    clock.now = started + 599
    assert not comparison.available(binary)
    clock.now = started + 600
    assert comparison.available(binary)
    assert remote.start(serving.config)['ok'] and len(launch.comparisons) == 2
    second = remote._state_connector('active')
    assert comparison.pending(second)
    assert not comparison.available(binary)
    assert remote.stop(serving.config)['ok']
    clock.sleep(601)
    assert remote.start(serving.config)['ok'] and len(launch.comparisons) == 3
    comparison._run(*launch.comparisons[-1])
    assert connector_policy.tried_unreachable(binary)


def test_ordinary_exit_after_permission_before_observed_exec_ends_the_comparison(serving, launch, monkeypatch):
    from tests.test_tunnel_recovery_budget import Clock

    remote._pid_path().unlink()
    remote._state_path().unlink()
    launch.reply, launch.defect = b'U', 'ordinary_exit'
    clock = Clock()
    clock.now = 100
    monkeypatch.setattr(comparison, 'time', clock)
    assert not remote.start(serving.config)['ok'] and launch.admitted == [42] and not launch.comparisons
    clock.now += 601
    assert not comparison.available(str(serving.binary))


@pytest.mark.parametrize('failure', ['bad_origin', 'deadline', 'dead_child', 'status'])
def test_a_decision_is_not_an_interruption_even_after_off(ordinary, serving, launch, monkeypatch, failure):
    monkeypatch.setattr(remote, '_record_device_access_switch', lambda *a, **kw: None)
    ordinary.begin()
    launch.reply = b'U'
    if failure == 'bad_origin':
        ordinary.config = _configured_origin('http_status:404')
        with monkeypatch.context() as busy:
            busy.setattr(runtime, 'stop_pid', lambda *a, **kw: False)
            comparison._run(*ordinary.args)
        assert remote._read_pid() == 43  # Off is the first successful stop, not the decision.
    elif failure == 'deadline':
        ordinary.clock.sleep(121)
    else:
        serving.live.pop(43)
        if failure == 'status':
            assert not remote.status(serving.config)['running'] and remote._state_connector('active') is None
    assert remote.stop(serving.config)['ok']
    serving.config.remote_access.vibe_cloud.tunnel_token = 'replacement-fixture'
    serving.config.save()
    ordinary.clock.sleep(601)
    assert not comparison.available(str(serving.binary))
    assert not remote.start(serving.config)['ok'] and len(launch.comparisons) == 1


@pytest.mark.parametrize('later', ['new_reservation', 'same_launch'])
def test_late_comparison_worker_cannot_reverse_a_decision(ordinary, serving, launch, monkeypatch, later):
    monkeypatch.setattr(remote, '_record_device_access_switch', lambda *a, **kw: None)
    original = ordinary.begin()
    claim = paths.get_state_dir() / 'connector-comparison.json'
    sampled, release = threading.Event(), threading.Event()
    read = comparison.origin_matches

    def delayed(*args):
        result = read(*args)
        if threading.current_thread() is worker:
            sampled.set()
            assert release.wait(10)
        return result

    monkeypatch.setattr(comparison, 'origin_matches', delayed)
    worker = threading.Thread(target=comparison._run, args=ordinary.args)
    worker.start()
    try:
        assert sampled.wait(10)
        if later == 'new_reservation':
            assert remote.stop(serving.config)['ok']
            ordinary.clock.sleep(600)
            launch.reply = b'U'
            assert remote.start(serving.config)['ok'] and len(launch.comparisons) == 2
            current = remote._state_connector('active')
            assert comparison.pending(current) and current != original
        else:
            monkeypatch.setattr(runtime, 'stop_pid', lambda *args, **kwargs: False)
            ordinary.config = _configured_origin('http_status:404')
            comparison._run(*ordinary.args)
            current = original
            ordinary.config = _configured_origin()
        saved = claim.read_bytes()
        now = ordinary.clock.now
    finally:
        release.set()
        worker.join(10)
    assert not worker.is_alive() and ordinary.clock.now - now < 1
    assert claim.read_bytes() == saved and remote._state_connector('active') == current
    assert not connector_policy.tried_unreachable(str(serving.binary))
    ordinary.clock.sleep(601)
    assert comparison.available(str(serving.binary)) is (later == 'new_reservation')


@pytest.mark.parametrize('passed,change', [(True, 'expiry'), (True, 'system'), (True, 'binary'), (True, 'policy'),
                                           (True, 'backwards'), (False, 'binary'), (False, 'policy'), (False, 'same')])
def test_comparison_verdict_is_scoped_to_the_group_it_tested(ordinary, serving, launch, monkeypatch, passed, change):
    ordinary.begin()
    if not passed:
        ordinary.config = _configured_origin('http_status:404')
    comparison._run(*ordinary.args)
    binary = str(serving.binary)
    assert connector_policy.tried_unreachable(binary) is passed
    claim = paths.get_state_dir() / 'connector-comparison.json'
    started = runtime.read_json(claim)['started']
    clock = ordinary.clock
    wall = clock.time()
    if change == 'expiry':
        clock.time = lambda: wall + 30 * 86400 - 1
        assert connector_policy.tried_unreachable(binary)
        clock.time = lambda: wall + 30 * 86400
    elif change == 'backwards':
        clock.time = lambda: wall - 10
    elif change == 'binary':
        binary = binary.replace('2026.10.3', '2026.11.1')
    elif change == 'system':
        monkeypatch.setattr('platform.mac_ver', lambda: ('26.6.3', (), 'arm64'))
    elif change == 'policy':
        monkeypatch.setattr(connector_policy, 'VERSION', 2)
    assert not connector_policy.tried_unreachable(binary)  # Never lend another group the 30 days.
    clock.now = started + 599
    assert not comparison.available(binary)
    clock.now = started + 600
    if change == 'same':
        clock.sleep(60 * 86400)
        assert not comparison.available(binary)
        monkeypatch.setattr(comparison, '_boot', lambda: 'boot-b')
    assert comparison.available(binary)
    if change == 'policy':
        with comparison.reservation(binary):
            pass  # Cancel before permission. The other group's answer must survive.
        with monkeypatch.context() as rollback:
            rollback.setattr(connector_policy, 'VERSION', 1)
            assert connector_policy.tried_unreachable(binary) is passed
            assert comparison.available(binary) is passed
    if change in ('expiry', 'policy'):
        # The previous active line exits; protection still cannot start.
        serving.live.pop(remote._read_pid())
        launch.pid, launch.reply = 45, b'U'
        ordinary.config = _configured_origin()
        assert remote.start(serving.config)['ok'] and len(launch.comparisons) == 2
        assert comparison.pending(remote._state_connector('active'))
        comparison._run(*launch.comparisons[-1])
        assert connector_policy.tried_unreachable(binary)
        if change == 'policy':
            monkeypatch.setattr(connector_policy, 'VERSION', 1)
            clock.sleep(601)
            assert connector_policy.tried_unreachable(binary) is passed
            assert comparison.available(binary) is passed  # Only a negative rules out a fresh comparison.


@pytest.mark.parametrize('gap', ['read', 'clock', 'pin_changed'])
def test_retirement_checks_the_actual_launch_not_just_the_start_preference(ordinary, serving, launch, outside, monkeypatch, gap):
    binary = str(serving.binary)
    path = paths.get_state_dir() / 'connector-comparison.json'
    if gap == 'pin_changed':
        updated = Path(binary.replace('2026.10.3', '2026.11.1'))
        updated.parent.mkdir(parents=True)
        updated.write_bytes(b'fixture')
        updated.chmod(0o700)
        stop = runtime.stop_pid

        def installed(pid, **kwargs):
            result = stop(pid, **kwargs)
            serving.binary = updated
            monkeypatch.setattr(remote, '_resolve_binary', lambda cfg: str(updated))
            return result
        monkeypatch.setattr(runtime, 'stop_pid', installed)
    else:
        ordinary.begin()
        comparison._run(*ordinary.args)
        prior = runtime.read_json(path)
        assert connector_policy.tried_unreachable(binary)
        serving.live.pop(43)
        launch.pid = 44
        ordinary.clock.sleep(480)
        with monkeypatch.context() as missed:
            if gap == 'read':
                read = Path.read_bytes

                def unreadable(self):
                    if self == path:
                        raise OSError
                    return read(self)
                missed.setattr(Path, 'read_bytes', unreadable)
            else:
                missed.setattr(ordinary.clock, 'time', lambda: prior['passed_at'] - 1)
            assert remote.start(serving.config)['network_policy']['state'] == 'applied'
        ordinary.clock.sleep(121)
        assert connector_policy.tried_unreachable(binary)
        with comparison.reservation(binary):
            assert not connector_policy.tried_unreachable(binary)
        assert runtime.read_json(path) == prior  # Admission lost before signalling: no renewal or erasure.
    ordinary.registered = False
    outside.pause()
    trial = outside.arm(registered=False)
    trial.since -= 121
    trial.unregistered_since -= 121
    outside.fault = 'gateway'
    outside.ask()
    assert outside.retry(trial)
    if gap == 'pin_changed':
        assert serving.binary == updated and ordinary.stopped == [42]
        assert launch.admitted == [42] and not launch.comparisons
        ordinary.clock.now = runtime.read_json(path)['started'] + 599
        monkeypatch.setattr(comparison, 'time', ordinary.clock)
        assert not comparison.available(str(updated))
        ordinary.clock.sleep(1)
        assert comparison.available(str(updated)) and comparison.available(binary)
    else:
        assert ordinary.stopped == [44] and len(launch.comparisons) == 2
        assert not connector_policy.tried_unreachable(binary)
        ordinary.registered = True
        comparison._run(*launch.comparisons[-1])
        assert remote._read_pid() == 45 and connector_policy.tried_unreachable(binary)
        assert runtime.read_json(path)['passed_at'] > prior['passed_at']


@pytest.mark.parametrize('change', ['success', 'bad_date', 'unreadable', 'read_error', 'future', 'missing_group',
                                    'bad_other', 'reboot', 'valid'])
def test_exception_is_only_a_start_preference_for_the_same_shipped_pair(ordinary, serving, monkeypatch, change):
    ctx = ordinary
    ctx.begin()
    comparison._run(*ctx.args)
    binary = str(serving.binary)
    assert connector_policy.tried_unreachable(binary)
    path = paths.get_state_dir() / 'connector-comparison.json'
    if change == 'success':
        connector_policy.remember_delivery(serving.state['active'])
    elif change == 'read_error':
        read = Path.read_bytes

        def missing(self):
            if self == path:
                raise OSError
            return read(self)
        monkeypatch.setattr(Path, 'read_bytes', missing)
    elif change == 'bad_date':
        saved = runtime.read_json(path)
        saved['passed_at'] = True
        runtime.write_json(path, saved)
    elif change == 'unreadable':
        path.write_bytes(b'\xff')
    elif change == 'future':
        runtime.write_json(path, {**runtime.read_json(path), 'started': ctx.clock.now + 1})
    elif change == 'missing_group':
        runtime.write_json(path, {**runtime.read_json(path), 'group': {}})
    elif change == 'bad_other':
        runtime.write_json(path, {**runtime.read_json(path), 'others': [{}]})
    elif change == 'reboot':
        monkeypatch.setattr(comparison, '_boot', lambda: 'boot-b')
        ctx.clock.now = 1
        ctx.clock.time = lambda: 1_800_000_100
    assert connector_policy.tried_unreachable(binary) is (change in ('valid', 'reboot'))
    if change in ('future', 'bad_date', 'unreadable', 'missing_group', 'bad_other', 'read_error'):
        other = binary.replace('2026.10.3', '2026.11.1')
        assert not connector_policy.tried_unreachable(other)
        assert comparison.available(other) is (change != 'read_error')
    if change == 'valid':
        ctx.clock.now += 30 * 86400
        assert not connector_policy.tried_unreachable(binary) and comparison.available(binary)


@pytest.mark.parametrize('outcome', ['outside', 'no_return', 'gateway', 'dns_stalled', 'setup', 'short',
                                     500, 503, 504, 520, 530, 531, 'busy', 'missing', 'mismatch', 'blind',
                                     'late_registration', 'unknown_start', 'proxy_reply', 'partial', 'not_registered'])
def test_monitor_uses_its_existing_public_windows_and_skips_offline_time(outside, serving, launch, monkeypatch, outcome):
    """Complete public and local windows on the same launch across a registration change."""
    from tests.test_tunnel_recovery import _metrics_sample, _StopMonitor
    from tests.test_tunnel_recovery_budget import Clock
    from vibe import connection_runtime

    quality = remote.tunnel_quality
    clock = Clock()
    begin = clock.now
    stopped = []
    workers = []

    class Worker:
        def __init__(self, target, args, **kwargs):
            self.run = lambda: target(*args)
            self.public = target.__self__._label == 'public'
            self.alive = True

        def start(self):
            workers.append(self)

        def is_alive(self):
            return self.alive

    def stop(pid, *, timeout, process, on_signaled=None):
        assert process is serving.live.pop(pid)
        if on_signaled:
            on_signaled()
        stopped.append((pid, clock.now - begin))
        launch.pid = pid + 1
        return True

    def tick(seconds):
        for worker in workers:
            if worker.alive and not (worker.public and outcome == 'dns_stalled'):
                worker.run()
                worker.alive = False
        if clock.now - begin >= 180:
            raise _StopMonitor
        clock.now += seconds

    clock.sleep = tick
    outside.pause()
    state = remote._read_state()
    state['active']['network_policy']['launched_at'] = begin
    runtime.write_json(remote._state_path(), state)
    if outcome != 'outside':
        outside.fault = ('lost' if outcome == 'no_return' else 'gateway'
                         if outcome in ('busy', 'missing', 'mismatch', 'blind', 'not_registered') else
                         530 if outcome in ('late_registration', 'unknown_start') else outcome)
    monkeypatch.setattr(remote, 'time', clock)
    monkeypatch.setattr(quality, 'time', clock)
    monkeypatch.setattr(delivery, 'time', clock)
    monkeypatch.setattr(quality, 'threading', SimpleNamespace(Thread=Worker, Lock=threading.Lock))
    monkeypatch.setattr(remote, '_public_probe_session', lambda: outside.session)
    monkeypatch.setattr(remote, '_RECOVERY_STATE', quality.empty_recovery())
    monkeypatch.setattr(remote, '_RECOVERY_THREAD', None)
    monkeypatch.setattr(remote, '_QUALITY_MONITOR_STARTED', True)
    monkeypatch.setattr(remote, '_observe_quality_context', lambda *a, **kw: False)
    monkeypatch.setattr(remote, '_reconcile_connector_lifecycle', lambda: None)
    monkeypatch.setattr(remote.tunnel_renewal, 'ENABLED', False)
    monkeypatch.setattr(remote.tunnel_renewal, 'lane_busy', lambda **kw: False)
    def connections():
        if outcome == 'not_registered' or (outcome == 'late_registration' and clock.now - begin < 120):
            return 0
        return 1

    def scrape(url):
        from dataclasses import replace
        count = None if outcome == 'unknown_start' else connections()
        return replace(_metrics_sample(connections=connections()), registered_connections=count)

    monkeypatch.setattr(remote.tunnel_renewal, '_metrics', lambda rec, path: _configured_origin()
                        if path == '/config' else json.dumps({
                            'status': 200 if connections() else 503, 'readyConnections': connections()}).encode())
    monkeypatch.setattr(quality, 'scrape_metrics', scrape)

    def local_window(probe, target):
        if outcome == 'missing':
            return
        if outcome == 'mismatch':
            probe._window_start -= 1
        latency = 260 if outcome == 'busy' else 5
        blind = 400 if outcome == 'blind' else 0
        probe._samples.append(quality.RequestPathSample(clock.now, (latency,), (True,),
                                                       probe._window_start, clock.now, blind))

    monkeypatch.setattr(quality.BackgroundOriginControl, '_measure', local_window)
    monkeypatch.setattr(connection_runtime, 'observe_pins', lambda *a, **kw: None)
    monkeypatch.setattr(connection_runtime, 'observe_public_path', lambda *a, **kw: None)
    monkeypatch.setattr(remote.psutil, 'net_if_stats', lambda: {'test0': SimpleNamespace(isup=clock.now - begin >= 60)})
    monkeypatch.setattr(runtime, 'stop_pid', stop)
    with pytest.raises(_StopMonitor):
        remote._quality_monitor_loop(15, remote._quality_state_path())
    if outcome in ('gateway', 504, 520, 530, 'late_registration', 'not_registered'):
        # The T+105 responses belong to a still-unregistered line in this case.
        # T+120 must leave it alone. Only the *next* matched window can decide.
        late = outcome == 'late_registration'
        never = outcome == 'not_registered'
        assert stopped == [(42, 180 if never else 135 if late else 120)]
        assert remote._state_connector('active')['network_policy']['reason'] == ('registration' if never else 'delivery')
        assert connector_policy.first_use() and len(launch.comparisons) == 1
        assert not connector_policy.tried_unreachable(str(serving.binary))
    elif outcome == 'outside':
        assert not stopped and len(outside.answers) == 1
        assert not connector_policy.first_use()
    else:
        assert not stopped and connector_policy.first_use()
        assert not (paths.get_runtime_dir() / 'connector-first-start.json').exists()
        if outcome == 'dns_stalled':
            public = [worker for worker in workers if worker.public]
            assert len(public) == 1
            public[0].run()  # Late, closed worker cannot ask or confirm anything.
            assert not outside.questions
        else:
            assert outside.questions


def test_origin_lookup_budget_is_per_transport_even_for_a_non_connector(outside, monkeypatch):
    reads = []
    monkeypatch.setattr(connector_policy, 'owns_active', lambda *a, **kw: reads.append(1) or False)
    transport = SimpleNamespace(sock=outside.sock)

    async def request():
        for _ in range(6):
            await delivery.observe({'state': {local_origin._KEY: transport}})

    asyncio.run(request())
    assert len(reads) == 3


@pytest.mark.parametrize('source', ['this_process', 'previous_process'])
def test_confirmed_delivery_skips_queuing_visitors_only_in_this_home_and_os(outside, monkeypatch, source):
    home = paths.get_vibe_remote_dir()
    if source == 'previous_process':
        runtime.write_json(paths.get_state_dir() / 'connector-macos-26.6.2.json', {'policy_version': 1, 'binary_version': '2026.10.3'})
    else:
        assert outside.ask().successes == (True,) and outside.answers
    jobs = []

    async def check():
        loop = asyncio.get_running_loop()

        def submit(pool, fn):
            jobs.append(1)
            future = loop.create_future()
            future.set_result(fn())
            return future

        async def visit():
            await delivery.observe({'state': {local_origin._KEY: SimpleNamespace(sock=outside.sock)}})

        monkeypatch.setattr(loop, 'run_in_executor', submit)
        await visit()
        await visit()
        assert len(jobs) == int(source == 'previous_process')
        with monkeypatch.context() as m:
            m.setenv('AVIBE_HOME', str(home / 'other'))
            await visit()
        assert not connector_policy.first_use()  # The monitor sees the original home again.
        await visit()
        assert len(jobs) == int(source == 'previous_process') + 1
        monkeypatch.setattr('platform.mac_ver', lambda: ('26.7', (), 'arm64'))
        assert connector_policy.first_use()  # A new OS launch rechecks its own history.
        await visit()
        assert len(jobs) == int(source == 'previous_process') + 2

    asyncio.run(check())


def test_origin_lookup_deadline_does_not_free_a_running_read(outside, monkeypatch):
    # No real delay or competing threads: hold the four submissions in the
    # executor, let every waiter leave and then complete the actual work.
    jobs = []

    async def check():
        loop = asyncio.get_running_loop()

        def submit(pool, fn, *args):
            future = loop.create_future()
            jobs.append((future, lambda: fn(*args)))
            return future

        original = asyncio.wait_for
        monkeypatch.setattr(loop, 'run_in_executor', submit)
        monkeypatch.setattr(delivery.asyncio, 'wait_for', lambda job, timeout: original(job, 0.001))

        async def inspect():
            await delivery.observe({'state': {local_origin._KEY: SimpleNamespace(sock=outside.sock)}})

        for _ in range(5):
            await inspect()
        count = len(jobs)
        for future, execute in jobs:
            value = execute()
            if not future.done():
                future.set_result(value)
        await asyncio.sleep(0)
        assert count == 4
        assert delivery._inspecting == 0

    asyncio.run(check())


def test_an_offline_pause_cannot_clear_a_registration_on_the_same_launch(outside, serving, monkeypatch):
    stopped = []
    outside.arm(registered=True)
    outside.pause()
    trial = outside.arm(registered=False)
    trial.since -= 121
    if trial.unregistered_since is not None:
        trial.unregistered_since -= 121
    monkeypatch.setattr(remote.tunnel_renewal, 'lane_busy', lambda **kw: False)
    monkeypatch.setattr(remote, '_RECOVERY_THREAD', None)
    monkeypatch.setattr(runtime, 'stop_pid', lambda pid, **kw: stopped.append(pid) or False)
    monkeypatch.setattr(remote.tunnel_renewal, '_metrics', lambda rec, path: _configured_origin()
                        if path == '/config' else b'{"status":503,"readyConnections":0}')
    outside.fault = 'gateway'
    outside.ask()
    assert not outside.retry(trial) and not stopped
    assert comparison.available(str(serving.binary))


@pytest.mark.parametrize('later', ['proxy', 'tls', 'dns', 'unrelated', 'stale', 'short'])
def test_inconclusive_probe_cannot_spend_an_old_gateway_failure(outside, monkeypatch, later):
    now = [10.0]
    monkeypatch.setattr(delivery, 'time', SimpleNamespace(monotonic=lambda: now[0]))
    trial = outside.arm()
    trial.since = now[0] - 121
    stopped = []
    monkeypatch.setattr(runtime, 'stop_pid', lambda pid, **kw: stopped.append(pid) or False)
    monkeypatch.setattr(remote.tunnel_renewal, '_metrics', lambda rec, path: _configured_origin()
                        if path == '/config' else b'{"status":200,"readyConnections":1}')
    monkeypatch.setattr(remote.tunnel_renewal, 'lane_busy', lambda **kw: False)
    monkeypatch.setattr(remote, '_RECOVERY_THREAD', None)
    outside.fault = 'gateway'
    outside.ask()
    if later == 'stale':
        now[0] += 31
    elif later in ('short', 'unrelated'):
        outside.fault = 'short' if later == 'short' else 'echo'
        outside.ask()
    else:
        def failed(*a, **kw):
            errors = remote.requests.exceptions
            raise {'proxy': errors.ProxyError, 'tls': errors.SSLError, 'dns': errors.ConnectionError}[later]()

        with monkeypatch.context() as m:
            m.setattr(outside.session, 'get', failed)
            outside.ask()
    assert not outside.retry(trial)
    assert not stopped and connector_policy.first_use()
    outside.fault = 'gateway'
    outside.ask()
    outside.retry(trial)
    assert stopped == [42]


@pytest.mark.parametrize('source', ['active', 'other', 'closed', 'next_generation'])
def test_real_ingress_preserves_only_its_launch_without_acknowledging_delivery(outside, serving, monkeypatch, source):
    import httpx
    from vibe import ui_server as ui

    stopped = []
    monkeypatch.setattr(runtime, 'stop_pid', lambda pid, **kw: stopped.append(pid) or False)
    monkeypatch.setattr(remote.tunnel_renewal, '_metrics', lambda rec, path: _configured_origin()
                        if path == '/config' else b'{"status":200,"readyConnections":1}')
    monkeypatch.setattr(remote.tunnel_renewal, 'lane_busy', lambda **kw: False)
    monkeypatch.setattr(remote, '_RECOVERY_THREAD', None)
    monkeypatch.setattr(ui, 'position_snapshot', lambda **kw: (serving.config, ui.BindingState.BOUND))
    outside.pause()  # A phone can beat the first monitor tick.
    outside.fault = 'closed' if source == 'closed' else 'setup'
    process = serving.live[42]
    rows = process.net_connections('tcp')
    rows.append(SimpleNamespace(status='ESTABLISHED', laddr=outside.client,
                                raddr=('127.0.0.1', 5014 if source == 'other' else 5013)))
    process.net_connections = lambda kind: rows

    async def reply(scope, receive, send):
        await send({'type': 'http.response.start', 'status': 204, 'headers': []})
        await send({'type': 'http.response.body', 'body': b''})

    async def app(scope, receive, send):
        scope['state'] = {local_origin._KEY: SimpleNamespace(sock=outside.sock)}
        await ui._SetupNetworkMiddleware(reply)(scope, receive, send)

    async def phone():
        transport = httpx.ASGITransport(app=app, client=outside.client)
        async with httpx.AsyncClient(transport=transport) as http:
            return await http.get(outside.url.replace('/health', '/api/files/content'), headers={'X-Forwarded-Proto': 'https'})

    assert asyncio.run(phone()).status_code == 204
    if source == 'next_generation':
        state = remote._read_state()
        state['active']['network_policy']['start'] = process.token = 'new-lifetime'
        runtime.write_json(remote._state_path(), state)
    outside.arm()
    outside.fault = 'setup'
    outside.ask()
    outside.pause()
    trial = outside.arm()
    outside.fault = 'gateway'
    outside.ask()
    trial.since -= 121
    outside.retry(trial)
    assert stopped == ([] if source == 'active' else [42])
    assert connector_policy.first_use()


@pytest.mark.parametrize('prior', ['absent', 'dead', 'other', 'still_running', 'unknown', 'bad_pid', 'mismatch', 'bad_spare'])
def test_ordinary_start_survives_slow_preference_and_only_a_proven_dead_residue(serving, launch, monkeypatch, prior):
    remote._pid_path().unlink()
    state = serving.state
    if prior == 'absent':
        remote._state_path().unlink()
    else:
        if prior != 'still_running':
            serving.live.pop(41)
        if prior in ('unknown', 'other'):
            inspect = remote._cloudflared_pid_state
            monkeypatch.setattr(remote, '_cloudflared_pid_state', lambda pid: prior if pid == 41 else inspect(pid))
        if prior == 'bad_pid':
            state['pid'] = state['active']['pid'] = -1
        if prior == 'mismatch':
            state['pid'] = 43
        if prior == 'bad_spare':
            state['draining'] = {}
        runtime.write_json(remote._state_path(), state)
    launch.reply = b'U'
    monkeypatch.setattr(remote, '_wait_connector_ready', lambda *a, **kw: False)
    stopped = []
    monkeypatch.setattr(runtime, 'stop_pid', lambda pid, **kw: stopped.append(pid) or False)
    result = remote.start(serving.config)
    if prior in ('absent', 'dead', 'other'):
        assert result['ok'] and result['network_policy']['state'] == 'unprotected'
        assert launch.admitted == [42] and not stopped
        assert launch.attempts == ['quic', 'auto']
        assert remote._state_connector('active')['requested_protocol'] == 'auto'
    else:
        assert not result['ok'] and not launch.admitted and not stopped
        assert remote._read_state() == state


@pytest.mark.parametrize('still_serving', [False, True])
def test_preferred_transport_uses_current_registration_without_claiming_public_delivery(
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
    assert result['ok'] and result['network_policy']['state'] == 'applied'
    assert launch.attempts == (['quic'] if still_serving else ['quic', 'auto'])
    # Neither a live registration nor the cumulative register counter saw
    # a request come back through the public address.
    assert connector_policy.first_use()


@pytest.mark.parametrize('event', ['early_exit', 'between_polls', 'already_listening', 'offline', 'different_request', 'worked_before', 'reboot'])
def test_only_consecutive_pre_listener_exits_allow_a_single_comparison(serving, launch, monkeypatch, event):
    remote._pid_path().unlink()
    remote._state_path().unlink()
    monkeypatch.setattr(remote, '_initial_connector_protocol', lambda cfg: 'auto')
    if event == 'worked_before':
        connector_policy.remember_delivery(serving.state['active'])
    if event == 'offline':
        monkeypatch.setattr(remote.psutil, 'net_if_addrs', lambda: {})
    for pid in (42, 43, 44):
        launch.pid = pid
        launch.defect = None if event == 'already_listening' else 'between_polls' if event == 'between_polls' else 'exited'
        if event == 'different_request' and pid == 44:
            remote._connector_requested_path().unlink()
        if event == 'reboot' and pid == 44:
            monkeypatch.setattr(comparison, '_boot', lambda: 'boot-b')
        result = remote.start(serving.config)
        if event == 'already_listening':
            assert result['ok'] and result['network_policy']['state'] == 'applied'
            serving.live.pop(pid)
            assert not remote.status(serving.config)['running']
        elif pid != 44 or event not in ('early_exit', 'between_polls'):
            assert not result['ok']
    assert not connector_policy.tried_unreachable(str(serving.binary))
    if event in ('early_exit', 'between_polls'):
        assert result['network_policy']['reason'] == 'early_exit'
        assert launch.admitted == [42, 43, 44, 44] and len(launch.comparisons) == 1
    else:
        assert launch.admitted == [42, 43, 44] and not launch.comparisons


@pytest.mark.parametrize('fault', ['unreaped', 'request_changed', 'blocked', 'previous_success', 'unreadable'])
def test_incomplete_reap_or_changed_admission_never_authorizes_the_ordinary_gate(serving, launch, monkeypatch, fault):
    remote._pid_path().unlink()
    remote._state_path().unlink()
    launch.reply = b'U'
    monkeypatch.setattr(remote, '_initial_connector_protocol', lambda cfg: 'auto')
    path = paths.get_state_dir() / 'connector-macos-26.6.2.json'
    if fault == 'unreaped':
        # Close the test descriptors, but do not let the owner observe exit.
        monkeypatch.setattr(runtime, 'discard_spawned_child', lambda p: p.kill())
    elif fault == 'request_changed':
        request = remote._connector_requested_path()
        def replace(pid):
            request.rename(request.with_suffix('.retired'))
            request.touch()
        launch.before_exec = replace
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


@pytest.mark.parametrize('fault', ['timeout', 'eof', 'malformed'])
def test_a_reaped_launcher_failure_can_start_immediately_without_the_script(serving, launch, monkeypatch, fault):
    remote._pid_path().unlink()
    remote._state_path().unlink()
    launch.reply = b'?' if fault == 'malformed' else b''
    launch.defect = fault
    monkeypatch.setattr(connector_policy, '_HANDOVER_SECONDS', .08)
    monkeypatch.setattr(remote, '_initial_connector_protocol', lambda cfg: 'auto')
    result = remote.start(serving.config)
    assert result['ok'] and launch.reaped == [42] and launch.admitted == [42]
    assert result['network_policy'] == {'schema_version': 1, 'state': 'unprotected', 'reason': 'launcher'}
    assert remote._state_connector('active')['network_policy']['start'] == 'birth-42'


def test_offline_login_preserves_the_comparison_until_network_return(serving, launch, monkeypatch):
    remote._pid_path().unlink()
    remote._state_path().unlink()
    launch.reply = b'U'
    schedule = remote._ConnectorRestartSchedule()
    with monkeypatch.context() as offline:
        offline.setattr(remote.psutil, 'net_if_stats', lambda: {})
        assert not remote.start(serving.config)['ok'] and remote.connector_requested()
        assert not remote._restart_exited_connector(serving.config, schedule, 0)
        assert remote._restart_exited_connector(serving.config, schedule, 121)
        assert not launch.admitted and not launch.comparisons and len(launch.reaped) == 2
        assert comparison.available(str(serving.binary))
    assert not remote._restart_exited_connector(serving.config, schedule, 122)
    assert schedule.due_at is not None
    assert remote._restart_exited_connector(serving.config, schedule, schedule.due_at)
    assert len(launch.comparisons) == 1 and launch.admitted == [42]
    assert not comparison.available(str(serving.binary))


@pytest.mark.parametrize('after_permit', [False, True])
def test_failed_ordinary_handover_spends_the_claim_only_after_permission(serving, launch, monkeypatch, after_permit):
    remote._pid_path().unlink()
    remote._state_path().unlink()
    launch.reply = b'U'
    monkeypatch.setattr(connector_policy, '_HANDOVER_SECONDS', .2)

    def change(pid):
        if len(launch.attempts) == 2:
            serving.live[pid].token = 'other' if after_permit else None

    if after_permit:
        launch.during_exec = change
    else:
        launch.before_exec = change
    assert not remote.start(serving.config)['ok'] and len(launch.reaped) == 2
    assert launch.admitted == ([42] if after_permit else [])
    assert comparison.available(str(serving.binary)) is not after_permit


@pytest.mark.parametrize('bad', [b'', b'{', b'[]', b'{"boot":""}'])
def test_bad_claim_needs_a_verified_replacement_before_permission(serving, launch, bad, monkeypatch):
    remote._pid_path().unlink()
    remote._state_path().unlink()
    launch.reply = b'U'
    claim = paths.get_state_dir() / 'connector-comparison.json'
    claim.write_bytes(bad)
    assert comparison.available(str(serving.binary)) and claim.read_bytes() == bad
    with monkeypatch.context() as failed:
        write = runtime.write_json

        def cannot_write(path, data):
            if path == claim:
                raise OSError
            write(path, data)
        failed.setattr(runtime, 'write_json', cannot_write)
        assert not remote.start(serving.config)['ok'] and not launch.admitted
    assert remote.start(serving.config)['ok'] and launch.admitted == [42]
    assert runtime.read_json(claim)['boot'] == 'boot-a' and not comparison.available(str(serving.binary))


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
@pytest.mark.parametrize('current', ['unprotected', 'legacy', 'applied', 'damaged', 'reused', 'rescued'])
def test_candidate_never_inherits_an_exception_from_the_active_launch(serving, launch, current, renewal):
    launch.reply = b'U'
    active = serving.state['active']
    if current == 'legacy':
        active.pop('network_policy')
    elif current == 'damaged':
        active['network_policy'] = None
    elif current in ('unprotected', 'reused', 'rescued'):
        active['network_policy']['state'] = 'unprotected'
        if current == 'rescued':
            active['network_policy'].update(reason='local_reconnect', recovery='a' * 64)
        if current == 'reused':
            serving.live[41].token = 'newer'
    runtime.write_json(remote._state_path(), serving.state)

    with pytest.raises(connector_policy.HandoverFailed) as refused:
        remote._start_candidate_connector(serving.config, str(serving.binary), 'quic', renewal=renewal)
    assert refused.value.unavailable and not launch.admitted and launch.reaped == [42]
    assert not remote._candidate_pid_path().exists() and not remote._state_connector('candidate')
    assert remote._state_connector('active') == active and remote._read_pid() == 41 and 41 in serving.live


@pytest.mark.parametrize('when', ['live', 'expired', 'in_flight', 'removed'])
def test_spare_needs_a_current_preference_through_permission(ordinary, serving, launch, when):
    ordinary.begin()
    comparison._run(*ordinary.args)
    active = remote._state_connector('active')
    assert active['network_policy']['reason'] == 'tried_unreachable'
    launch.pid, launch.reply = 44, b'U'
    launch.admitted.clear()
    if when == 'expired':
        ordinary.clock.sleep(30 * 86400)
    elif when == 'in_flight':
        # Only advance the wall clock; the handover deadline must stay live.
        wall = ordinary.clock.time()
        launch.before_exec = lambda pid: setattr(ordinary.clock, 'time', lambda: wall + 30 * 86400)
    elif when == 'removed':
        comparison._claim_path().unlink()

    def attempt():
        return remote._start_candidate_connector(serving.config, str(serving.binary), 'quic', renewal=True)

    if when == 'live':
        assert attempt()[0] == 44 and launch.admitted == [44]
        assert remote._state_connector('candidate')['network_policy']['reason'] == 'tried_unreachable'
    else:
        with pytest.raises(connector_policy.HandoverFailed):
            attempt()
        assert not launch.admitted and launch.reaped[-1] == 44 and not remote._candidate_pid_path().exists()
    assert remote._state_connector('active') == active and remote._read_pid() == 43 and 43 in serving.live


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
        process.net_connections = lambda kind: [
            SimpleNamespace(status='ESTABLISHED', laddr=client, raddr=server),
            SimpleNamespace(status='LISTEN', laddr=('127.0.0.1', 5152), raddr=()),
        ]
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


@pytest.mark.parametrize('older', ['applied', 'unprotected', 'legacy', 'reused', 'unmanaged', 'both_legacy',
                                   'after_reconnect', 'expired'])
def test_rollback_cannot_trade_an_applied_launch_for_a_weaker_drain(serving, monkeypatch, older):
    pending = {'active_pid': 41, 'previous_protocol': 'quic'}
    state = serving.state
    ordinary = older in ('unprotected', 'after_reconnect', 'expired')
    drain = serving.slot(42, 5152, 'unprotected' if ordinary else 'applied')
    drain['requested_protocol'] = 'quic'
    if older in ('legacy', 'unmanaged', 'both_legacy'):
        drain.pop('network_policy')
    if older in ('unmanaged', 'both_legacy'):
        state['active'].pop('network_policy')
    if older == 'unmanaged':
        state['binary_path'] = '/fixture/other'
        monkeypatch.setattr(remote, '_resolve_binary', lambda config: '/fixture/other')
    if older in ('after_reconnect', 'expired'):
        receipt = state['active']['network_policy']
        receipt.update(state='unprotected', reason='tried_unreachable')
        if older == 'after_reconnect':
            receipt.update(reason='local_reconnect', recovery='a' * 64)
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
