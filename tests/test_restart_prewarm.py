"""The restart supervisor owns an unpublished process, not a second launch path."""
from __future__ import annotations

import json
import os
import signal
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from config import paths
from tests.fake_pid_helpers import fake_pid
from vibe import desktop_backends, install_generations, restart_supervisor as supervisor, runtime, service_prewarm


pytestmark = pytest.mark.skipif(os.name != 'posix', reason='service prewarm uses POSIX pipes')


def test_possible_systemd_scope_skips_prewarm_without_running_launch_probes(monkeypatch):
    # The supervisor tests stub scope selection. Exercise the real read-only
    # gate here: running the full probe after SIGTERM could block or enable linger.
    from core import resource_governance

    monkeypatch.setattr(runtime, 'sys', SimpleNamespace(platform='linux'))
    monkeypatch.setattr(runtime.shutil, 'which', lambda name: '/bin/systemd-run' if name == 'systemd-run' else None)
    monkeypatch.setattr(runtime.Path, 'is_socket', lambda path: str(path) == f'/run/user/{os.getuid()}/systemd/private')
    cgroup = Mock(return_value=resource_governance.CGROUP_ROOT)
    monkeypatch.setattr(resource_governance, 'detect_cgroup_root', cgroup)
    forbidden = Mock(side_effect=AssertionError('launch work during stop'))
    monkeypatch.setattr(runtime, 'maybe_systemd_scope_prefix', forbidden)
    monkeypatch.setattr(runtime.V2Config, 'load', forbidden)
    monkeypatch.setattr(runtime.subprocess, 'run', forbidden)
    monkeypatch.setattr(runtime.subprocess, 'Popen', forbidden)
    monkeypatch.setattr(runtime, '_spawn_owned_process', forbidden)

    prewarm = runtime.ServicePrewarm()
    prewarm.start()
    cgroup.assert_called_once_with()
    forbidden.assert_not_called()  # start() deliberately catches ordinary spawn failures.
    assert prewarm.process is prewarm.go is prewarm.ack is None


def test_failed_withdrawal_cannot_replace_the_adoption_error(monkeypatch):
    # A failing reservation and failing rollback can share the same full disk.
    # The supervisor needs the original failure, not the secondary cleanup error.
    prewarm = runtime.ServicePrewarm()
    child = prewarm.process = Mock(pid=fake_pid())
    child.poll.return_value = None
    monkeypatch.setattr(prewarm, '_transfer', lambda env: True)
    original = OSError('reservation failed')
    withdraw = Mock(side_effect=OSError('withdraw failed'))

    with pytest.raises(OSError) as failure:
        prewarm.adopt({}, Mock(side_effect=original), withdraw)
    assert failure.value is original
    child.kill.assert_called_once_with()
    child.wait.assert_called_once_with()
    withdraw.assert_called_once_with(child.pid)
    assert prewarm.process is None


@pytest.mark.parametrize('case', [
    'adopt', 'refusal', 'survivor', 'installer', 'lock', 'claim', 'scope', 'windows', 'spawn_error',
    'dead', 'broken', 'ack_eof', 'timeout', 'publication', 'post_ack_exit',
])
def test_restart_owns_one_service_across_the_stop_and_publication_gates(monkeypatch, tmp_path, case):
    from core.services import settings

    old, parked, cold, ui = (fake_pid(i) for i in range(4))
    events = []
    monkeypatch.setenv('AVIBE_HOME', str(tmp_path))
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('USERPROFILE', str(tmp_path))
    monkeypatch.setenv('PATH', '/initial')
    monkeypatch.setenv('AVIBE_SESSION_ID', 'not-daemon-provenance')
    paths.ensure_data_dirs()
    monkeypatch.setattr(runtime, '_SERVICE_START_PROCESSES', {})
    monkeypatch.setattr(supervisor, 'desktop_caller_provenance', frozenset)
    monkeypatch.setattr(supervisor, 'time', SimpleNamespace(**vars(supervisor.time)))
    monkeypatch.setattr(supervisor.time, 'sleep', lambda delay: events.append('delay'))
    if case == 'windows':
        monkeypatch.setattr(supervisor, 'os', SimpleNamespace(name='nt', getpid=os.getpid, environ=os.environ))
    monkeypatch.setattr(runtime, 'systemd_scope_possible', lambda: case == 'scope')
    monkeypatch.setattr(runtime, 'maybe_systemd_scope_prefix', lambda: ['scope'] if case == 'scope' else [])
    monkeypatch.setattr(runtime, '_start_scoped_service_result', lambda pid, **kw: pid)
    monkeypatch.setattr(runtime, '_service_stop_namespace_agrees', lambda: True)
    monkeypatch.setattr(runtime, 'write_shutdown_intent', lambda *a, **kw: None)
    monkeypatch.setattr(runtime, 'get_process_command', lambda pid: 'old-service')
    monkeypatch.setattr(runtime, 'resolve_service_owner_pid', lambda **kw: old)
    monkeypatch.setattr(runtime, 'service_occupant_pid', lambda: None)
    monkeypatch.setattr(runtime, 'service_instance_lock_available', lambda **kw: (True, None))
    monkeypatch.setattr(runtime, 'pid_alive', lambda pid: pid != old or 'signal' not in events)
    monkeypatch.setattr(runtime, 'service_pid_recorded', lambda pid: True)
    monkeypatch.setattr(runtime, 'stop_ui', lambda *a, **kw: True)
    monkeypatch.setattr(runtime, 'start_ui', lambda *a, **kw: ui)
    monkeypatch.setattr(runtime, 'effective_ui_bind_host', lambda cfg: '127.0.0.1')
    monkeypatch.setattr(settings, 'load_config', lambda **kw: SimpleNamespace(ui=SimpleNamespace(setup_port=1234)))
    monkeypatch.setattr(install_generations, 'collect_install_generations', lambda *a: None)
    refusal = runtime.DesktopRuntimeClaimRefused('service', 'runtime_id_mismatch')

    def provenance(**kw):
        events.append('provenance')
        return refusal if case == 'refusal' else None

    def carry():
        events.append('carry')
        monkeypatch.setenv('AVIBE_DESKTOP_RUNTIME_ID', 'a' * 64)
        monkeypatch.setenv('AVIBE_DESKTOP_SHELL', '1')
        monkeypatch.setenv('PYTHONPATH', '/carried')
        return 'fixture'

    def signal_old(sig):
        assert sig == signal.SIGTERM
        events.append('signal')

    def scan(**kw):
        events.append('scan')
        if 'spawn' not in events or case in ('dead', 'spawn_error'):
            return []
        return [parked, old] if case == 'survivor' else [parked]

    def claim(**kw):
        events.append('claim')
        if case == 'claim':
            raise refusal

    def expected_env():
        return {'HOME': str(tmp_path), 'AVIBE_HOME': str(tmp_path), 'PATH': '/final', 'ADDED': '1',
                'AVIBE_DESKTOP_RUNTIME_ID': 'a' * 64, 'PYTHONPATH': '/carried', 'USERPROFILE': str(tmp_path)}

    def final_environment():
        events.append('environment')
        assert 'join' in events and 'claim' in events
        return expected_env()

    monkeypatch.setattr(runtime, 'desktop_provenance_refusal', provenance)
    monkeypatch.setattr(supervisor, '_carry_desktop_identity', carry)
    monkeypatch.setattr(supervisor, '_start_runtime_environment_prewarm', lambda: SimpleNamespace(join=lambda: events.append('join')))
    monkeypatch.setattr(runtime, 'runtime_environment', final_environment)
    monkeypatch.setattr(runtime, 'extra_service_process_pids', scan)
    monkeypatch.setattr(runtime, '_runtime_stop_target', lambda *a: SimpleNamespace(send_signal=signal_old))
    monkeypatch.setattr(desktop_backends, 'reap_abandoned_desktop_backend_installs',
                        lambda *a: events.append('installer') or case != 'installer')
    monkeypatch.setattr(supervisor, '_wait_for_service_lock_release', lambda: events.append('lock') or case != 'lock')
    monkeypatch.setattr(runtime, 'claim_desktop_runtime_start', claim)
    # Exercise the survivor rescan even when the only remaining process is ours.
    stop = runtime.stop_service
    def stopped(**kw):
        assert stop(**kw)
        return False
    monkeypatch.setattr(runtime, 'stop_service', stopped)
    child = Mock(pid=parked)
    child.poll.side_effect = lambda: 1 if case == 'dead' or (case == 'post_ack_exit' and 'publish' in events) else None
    child.wait.side_effect = lambda: events.append('reaped')
    peer = {}

    def spawn(argv, **kw):
        assert kw['close_fds'] is True
        env = kw['env']
        if 'vibe.log_sink' in argv:
            assert 'pass_fds' not in kw and 'AVIBE_PREWARM_GO_FD' not in env
            return SimpleNamespace(stdin=open(os.devnull, 'wb'))
        if 'pass_fds' not in kw:
            events.append('cold')
            return SimpleNamespace(pid=cold, poll=lambda: None)
        events.append('spawn')
        assert events[:6] == ['delay', 'provenance', 'carry', 'scan', 'signal', 'spawn']
        assert not paths.get_runtime_pid_path().exists() and not paths.get_runtime_status_path().exists()
        assert not runtime._SERVICE_START_PROCESSES
        assert env['AVIBE_DESKTOP_RUNTIME_ID'] == 'a' * 64 and env['PYTHONPATH'] == '/carried'
        assert env['HOME'] == env['AVIBE_HOME'] == env['USERPROFILE'] == str(tmp_path)
        assert 'AVIBE_DESKTOP_SHELL' not in env and 'AVIBE_SESSION_ID' not in env
        assert env['PATH'] == '/initial' and env['VIBE_REQUIRE_SHUTDOWN_INTENT'] == '1'
        reader, writer = kw['pass_fds']
        assert (str(reader), str(writer)) == (env['AVIBE_PREWARM_GO_FD'], env['AVIBE_PREWARM_ACK_FD'])
        if case == 'spawn_error':
            raise OSError('spawn failed')
        if case != 'broken':
            peer['go'] = handles.enter_context(os.fdopen(os.dup(reader), 'rb'))
        if case == 'timeout':
            handles.callback(os.close, os.dup(writer))
        elif case not in ('ack_eof', 'dead', 'broken'):
            os.write(writer, b'1')
        return child

    monkeypatch.setattr(runtime.subprocess, 'Popen', spawn)
    if case == 'timeout':
        monkeypatch.setattr(service_prewarm, '_TRANSFER_SECONDS', 0.05)
    reserve = runtime._record_service_pid_reservation
    def publish(pid):
        events.append('publish')
        assert 'environment' in events
        reserve(pid)
        if case == 'publication':
            raise OSError('reservation failed')
    monkeypatch.setattr(runtime, '_record_service_pid_reservation', publish)
    monkeypatch.setattr(runtime, 'wait_for_service_ready', lambda pid, **kw: pid)
    with ExitStack() as handles:
        rc = supervisor._run_restart_job(job_id='test', delay_seconds=1, vibe_path=None, trigger='cli')
        if 'go' in peer:
            os.set_blocking(peer['go'].fileno(), False)
            payload = peer['go'].read()
            if case in ('survivor', 'installer', 'lock', 'claim', 'dead'):
                assert payload == b''
            else:
                assert json.loads(payload) == {**expected_env(), 'VIBE_DISABLE_STDOUT_LOGGING': '1',
                                               'VIBE_REQUIRE_SHUTDOWN_INTENT': '1'}

    if case in ('refusal', 'windows', 'scope'):
        assert 'spawn' not in events
    else:
        assert 'spawn' in events
    if case not in ('refusal', 'windows', 'scope', 'spawn_error', 'adopt', 'post_ack_exit'):
        assert 'reaped' in events
        if case != 'dead':
            child.kill.assert_called_once()
    if case in ('refusal', 'survivor', 'installer', 'lock', 'claim'):
        assert rc == (3 if case in ('refusal', 'claim') else 2)
        assert 'cold' not in events and 'publish' not in events
        assert not paths.get_runtime_status_path().exists()
        if case == 'survivor':
            assert runtime.read_json(runtime.get_restart_status_path())['remaining_service_pids'] == [old]
    elif case in ('post_ack_exit', 'publication'):
        assert rc == 1 and 'cold' not in events and 'publish' in events
        assert not paths.get_runtime_pid_path().exists() and not runtime._SERVICE_START_PROCESSES
    else:
        assert rc == 0, (events, runtime.read_json(runtime.get_restart_status_path()))
        expected = parked if case == 'adopt' else cold
        assert runtime.read_status()['service_pid'] == expected
        assert paths.get_runtime_pid_path().read_text() == str(expected)
        assert list(runtime._SERVICE_START_PROCESSES) == [expected]
        if case == 'adopt':
            assert 'cold' not in events and 'reaped' not in events
            assert events.index('spawn') < events.index('installer') < events.index('lock') < events.index('join')
        elif case not in ('windows', 'scope', 'spawn_error'):
            assert events.index('reaped') < events.index('cold')
