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
from vibe import connector_delivery as delivery, connector_policy, local_origin, remote_access as remote, runtime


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
    assert remote.runtime_status_payload(serving.config)['network_policy'] == result['network_policy']
    assert remote.start(serving.config)['started'] is False
    assert launch.attempts == (['quic'] * 3 + ['auto'] if reply == b'U' else ['quic'])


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
        assert not allow_redirects and target == url
        challenge = headers.get(delivery.CHALLENGE)
        if challenge:
            assert challenge not in wire.questions
            wire.questions.append(challenge)
        if wire.fault == 'setup':
            raise remote.requests.Timeout()
        if wire.fault == 'gateway' or type(wire.fault) is int:
            return SimpleNamespace(status_code=502 if wire.fault == 'gateway' else wire.fault, headers={}, close=lambda: None)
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

    probe = delivery.PublicProbe()
    wire.session = SimpleNamespace(get=get, close=lambda: None)
    wire.probe = probe
    wire.arm = lambda: probe.arm(remote._state_connector('active') or {}, url)
    wire.pause = lambda: probe.arm({}, None)
    def ask():
        wire.tick = delivery.time.monotonic()
        return remote.tunnel_quality.probe_request_path(probe.window(wire.session, wire.tick), url, attempts=1)

    def retry(trial):
        now = delivery.time.monotonic()
        local = remote.tunnel_quality.RequestPathSample(now, (5,), (True,), getattr(wire, 'tick', now), now)
        return remote._retry_undelivered_connector(trial, local)

    wire.ask, wire.retry = ask, retry
    wire.arm()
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
    for _ in range(2):
        assert not remote.start(serving.config)['ok']
    result = remote.start(serving.config)
    assert result['ok'] == (event == 'new_os')
    assert launch.admitted == ([43] if event == 'new_os' else [])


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
    trial.since -= 31
    stopped = []
    monkeypatch.setattr(runtime, 'stop_pid', lambda pid, **kw: stopped.append(pid) or False)
    monkeypatch.setattr(remote.tunnel_renewal, '_metrics', lambda *a: b'{"status":200,"readyConnections":1}')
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


@pytest.mark.parametrize('mode', ['unregistered', 'ready', 'recover', 'unknown', 'late_success', 'busy', 'denied',
                                  'cut', 'not_stopped', 'offline', 'unknown_link', 'spare_marker', 'spare_record'])
def test_only_finished_first_launches_without_delivery_pay_for_an_ordinary_start(
    serving, launch, outside, monkeypatch, mode,
):
    monkeypatch.setattr(remote.tunnel_renewal, 'lane_busy', lambda **kw: False)
    monkeypatch.setattr(remote, '_RECOVERY_THREAD', object() if mode == 'busy' else None)

    def metrics(record, path):
        assert path == '/ready'
        if mode == 'unknown':
            raise OSError
        if mode == 'unregistered':
            return b'{"status":503,"readyConnections":0}'
        return b'{"status":200,"readyConnections":1}'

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
    original = outside.arm()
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
    for _ in range(4):
        trial = outside.arm()
        if not trial:
            break
        successful = mode == 'late_success' or (mode == 'recover' and len(stopped) == 1)
        outside.fault = None if successful else 'gateway'
        outside.ask()
        trial.since -= 31
        outside.retry(trial)
    assert not outside.retry(original)
    fallback = mode in ('unregistered', 'ready')
    assert stopped == ([42, 43, 44] if fallback else [42] if mode == 'recover' else [])
    report = remote.status(serving.config)['network_policy']
    if fallback:
        reason = 'registration' if mode == 'unregistered' else 'delivery'
        assert report == {'schema_version': 1, 'state': 'unprotected', 'reason': reason}
        assert launch.admitted == [42, 43, 44, 45]
        assert connector_policy.first_use() and not connector_policy.failures()
        # An ordinary launch isn't a persistent exemption. The next start tries again.
        serving.live.pop(45)
        launch.pid = 46
        assert remote.start(serving.config)['network_policy']['state'] == 'applied'
    elif mode not in ('spare_marker', 'spare_record'):
        assert report['state'] == 'applied'
    if mode in ('recover', 'late_success'):
        assert not connector_policy.first_use()
        assert outside.arm() is None
        assert remote.status(serving.config)['network_policy']['state'] == 'applied'


@pytest.mark.parametrize('outcome', ['outside', 'no_return', 'gateway', 'dns_stalled', 'setup', 'short',
                                     500, 503, 504, 520, 530, 531, 'busy', 'missing', 'mismatch', 'blind'])
def test_monitor_uses_its_existing_public_windows_and_skips_offline_time(outside, serving, launch, monkeypatch, outcome):
    """Run monitor ticks with an always-ready connector; only an outside reply ends first use."""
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

    def stop(pid, *, timeout, process):
        assert process is serving.live.pop(pid)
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
    if outcome != 'outside':
        outside.fault = ('lost' if outcome == 'no_return' else 'gateway'
                         if outcome in ('busy', 'missing', 'mismatch', 'blind') else outcome)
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
    monkeypatch.setattr(remote.tunnel_renewal, '_metrics', lambda *a: b'{"status":200,"readyConnections":1}')
    monkeypatch.setattr(quality, 'scrape_metrics', lambda url: _metrics_sample())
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
    if outcome in ('gateway', 504, 520, 530):
        assert stopped == [(42, 90), (43, 135), (44, 180)]
        assert remote._state_connector('active')['network_policy']['reason'] == 'delivery'
        assert connector_policy.first_use()
        assert len(outside.questions) == 18  # two three-question windows per generation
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


@pytest.mark.parametrize('later', ['proxy', 'tls', 'dns', 'unrelated', 'stale', 'short'])
def test_inconclusive_probe_cannot_spend_an_old_gateway_failure(outside, monkeypatch, later):
    now = [10.0]
    monkeypatch.setattr(delivery, 'time', SimpleNamespace(monotonic=lambda: now[0]))
    trial = outside.arm()
    trial.since = now[0] - 31
    stopped = []
    monkeypatch.setattr(runtime, 'stop_pid', lambda pid, **kw: stopped.append(pid) or False)
    monkeypatch.setattr(remote.tunnel_renewal, '_metrics', lambda *a: b'{"status":200,"readyConnections":1}')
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
    monkeypatch.setattr(remote.tunnel_renewal, '_metrics', lambda *a: b'{"status":200,"readyConnections":1}')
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
    trial.since -= 31
    outside.retry(trial)
    assert stopped == ([] if source == 'active' else [42])
    assert connector_policy.first_use()


@pytest.mark.parametrize('prior', ['absent', 'dead', 'still_running', 'unknown', 'bad_pid', 'mismatch', 'bad_spare'])
def test_ordinary_start_survives_slow_preference_and_only_a_proven_dead_residue(serving, launch, monkeypatch, prior):
    remote._pid_path().unlink()
    state = serving.state
    if prior == 'absent':
        remote._state_path().unlink()
    else:
        if prior != 'still_running':
            serving.live.pop(41)
        if prior == 'unknown':
            inspect = remote._cloudflared_pid_state
            monkeypatch.setattr(remote, '_cloudflared_pid_state', lambda pid: 'unknown' if pid == 41 else inspect(pid))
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
    for _ in range(2):
        assert not remote.start(serving.config)['ok']
    result = remote.start(serving.config)
    if prior in ('absent', 'dead'):
        assert result['ok'] and result['network_policy']['state'] == 'unprotected'
        assert launch.admitted == [42] and not stopped
        assert launch.attempts == ['quic'] * 3 + ['auto']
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
