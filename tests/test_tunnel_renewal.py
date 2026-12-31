"""Renewal joins custody, transport, the actual connector lane and recovery.

Existing route tests fake PIDs; they cannot distinguish a public success from
traffic served by the particular child, or a live process from a live line.
Wire captures: avibe-bot/avibe-backend ca5b842d5a3f5b8a6b177a37bf7e055c5538b061,
tests/fixtures/tunnel-token-renewal (only the captured placeholder is filled).
"""
import asyncio
import base64
import hashlib
import http.client
import http.server
import json
from pathlib import Path
import secrets
import shutil
import sys
import threading
import time
from types import SimpleNamespace

import psutil
import pytest
import requests

from config import paths
from config.v2_config import V2Config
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


def get(slot, path):
    with requests.Session() as client:
        client.trust_env = False
        return client.get(remote._state_connector(slot)['metrics_url'] + path, timeout=3)


def wait_for(check):
    end = time.monotonic() + 5
    while time.monotonic() < end:
        if check():
            return
        time.sleep(.02)
    pytest.fail('child did not reach the expected state')


@pytest.fixture
def home(tmp_path, owner, paired, monkeypatch, caplog, capfd):
    if sys.platform == 'win32':
        pytest.skip('real POSIX connector children')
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
            data = json.loads((FIXTURES / 'tunnel-token-renewal' / (name + '.json')).read_bytes())
            payload = json.dumps(data['body']).replace('<tunnel_token>', new).encode()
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
        remote.stop_connector()
        server.shutdown()
        server.server_close()
        thread.join(2)
        captured = capfd.readouterr()
        artifacts = [p.read_bytes() for p in tmp_path.rglob('*') if p.is_file() and not p.is_symlink()]
        artifacts.extend(s.encode() for s in (caplog.text, captured.out, captured.err, json.dumps(remote.status())))
        for secret in [old, new, *(r['operation_id'] for r in peer.requests)]:
            if any(secret.encode() in content for content in artifacts):
                pytest.fail('credential escaped into a file, output, status or log')


@pytest.fixture
def live(home, monkeypatch):
    monkeypatch.setattr(renew, 'ENABLED', True)
    home.monitor = renew.Monitor()
    return home


def advance(peer, *answers):
    peer.responses.extend(answers)
    config = V2Config.load()
    epoch = pairing_epoch(config)
    return peer.monitor._advance(config, epoch, renew._read(epoch))


def status():
    return renew.status(V2Config.load())['renewal']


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
    assert not renew.ENABLED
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


def test_no_sealing_on_windows_even_with_a_moved_home(paired, monkeypatch):
    from tests.test_remote_system_credentials import seal
    config = seal(paired)
    monkeypatch.setattr(renew, 'ENABLED', True)
    monkeypatch.setattr(system, 'REMOTE_ACCESS_SEALING_ENABLED', system._remote_access_moves_on('win32'))
    monitor = renew.Monitor()
    monitor.tick(config, {}, SimpleNamespace(ready=True, registered_connections=4))
    assert monitor.worker is None and not renew._path().exists()


def test_monitor_owns_attempts_and_a_lost_reply_never_changes_the_id(live, monkeypatch):
    sample = SimpleNamespace(ready=True, registered_connections=4)
    live.responses.extend(['lost', 'token', 'finished'])
    monitor = live.monitor
    try:
        monkeypatch.setenv('AVIBE_REMOTE_RENEWAL', 'off')
        monitor.tick(V2Config.load(), live.active, sample)
        monitor.worker.join(2)
        assert not live.requests and not renew._path().exists()
        monkeypatch.delenv('AVIBE_REMOTE_RENEWAL')
        monitor.tick(V2Config.load(), live.active, sample)
        wait_for(lambda: monitor.attempt == 1)
        assert status() == 'open_before_token' and remote._RECOVERY_THREAD is None
        assert 0 < monitor.due - time.monotonic() <= 5
        monitor.wake.set()
        wait_for(lambda: status() == 'renewed')
        assert len(live.requests) == 3 and len({r['operation_id'] for r in live.requests}) == 1
    finally:
        monitor.close()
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


def test_first_404_is_quiet_but_later_404_keeps_an_uncertain_operation(live):
    assert advance(live, 'not_enabled') == 86400 and status() == 'none'
    assert not renew._path().exists()
    for answer in ('unavailable', 'invalid_request', 'lost'):
        with pytest.raises(renew._Retry):
            advance(live, answer)
        assert status() == 'open_before_token' and remote._RECOVERY_THREAD is None
    assert advance(live, 'not_enabled') == 600 and status() == 'open_before_token'
    assert advance(live, 'invalid_device_secret') == 600 and binding_health.rejected_at(V2Config.load()) is None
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
        live.lines.write_text('0')
        assert remote.start()['started'] and get('active', '/digest').text == digest(live.new)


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
    paths.get_config_path().write_bytes(b'{')
    assert V2Config.load().has_saved_binding
    assert remote.stop_connector()['ok']
    with monkeypatch.context() as patch:
        patch.setattr(renew, 'ENABLED', False)  # The previous reader knows nothing of the journal.
        assert remote.restore_connector()['ok']
    assert get('active', '/digest').text == digest(live.new)
    advance(live, 'renewal_closed')
    assert status() == 'renewed' and live.probes == 0


def test_waits_release_the_lane_without_accepting_a_late_token(live, monkeypatch):
    release = threading.Event()
    returned = threading.Event()

    def stall():
        with binding_admission.admitted('reset'), remote._connector_lifecycle(timeout=0):
            assert remote._RECOVERY_THREAD is not None
        release.wait(2)
        returned.set()
    live.callback = stall
    monkeypatch.setattr(renew, '_CALL_SECONDS', .25)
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


def test_offline_cannot_pass_the_sealed_operation(live, monkeypatch):
    def offline(*_):
        raise OSError('offline')
    monkeypatch.setattr(remote, '_validated_backend_connection', offline)
    with pytest.raises(renew._Retry):
        advance(live)
    assert status() == 'open_before_token' and not live.requests and remote._RECOVERY_THREAD is None
    assert system.require_remote_access(V2Config.load()).tunnel_token == live.old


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
    remote._reconcile_connector_lifecycle()
    assert get('active', '/digest').text == digest(live.new)
    assert remote._read_pid() != live.pid and not runtime.pid_alive(live.pid)
    assert not remote._candidate_pid_path().exists()
    advance(live, 'finished')
    assert status() == 'renewed'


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


def test_another_pairing_retires_an_open_operation_and_fences_its_late_reply(live, monkeypatch):
    from tests.test_remote_access_vibe_cloud import _pair_redeem_response
    import ipaddress
    monkeypatch.setattr(remote, '_resolve_pairing_backend_addresses', lambda *a: (ipaddress.ip_address('93.184.216.34'),))
    monkeypatch.setattr(remote, '_json_request', lambda *a, **kw: _pair_redeem_response())
    monkeypatch.setattr(remote, '_stop_direct_lifecycle_before_pairing_discard', lambda *a: None)
    system.note_new_home()
    results = []

    def pair():
        remote.stop()
        results.append(remote.pair('vrp_test', 'https://backend.test')['ok'])
    live.callback = pair
    with pytest.raises(renew._Retry):
        advance(live, 'token')
    assert results == [True] and not renew._path().exists()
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


def test_competing_starts_use_the_stored_generation_after_the_bounded_reservation(live):
    old = V2Config.load()
    binary = remote._resolve_binary(old)
    advance(live, 'token')
    config = V2Config.load()
    with remote._connector_lifecycle():
        with pytest.raises(RuntimeError, match='remote_access_busy'):
            remote._start_candidate_connector(config, binary, 'auto')
        doc = json.loads(renew._path().read_bytes())
        doc['step']['at'] -= 3601
        renew._path().write_text(json.dumps(doc))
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


def test_restore_only_waits_for_the_monitors_replay_then_uses_what_is_stored(live, monkeypatch):
    with pytest.raises(renew._Retry):
        advance(live, 'lost')
    assert remote.stop_connector()['ok']
    monkeypatch.setattr(renew, '_RESTORE_SECONDS', .2)
    start = time.monotonic()
    assert remote.restore_connector()['ok']
    assert time.monotonic() - start >= .2 and len(live.requests) == 1
    assert get('active', '/digest').text == digest(live.old)
    assert remote.stop_connector()['ok']
    monkeypatch.setattr(renew, '_RESTORE_SECONDS', 5)
    live.responses.append('token')
    monitor = renew.Monitor()
    monitor.tick(V2Config.load(), {}, None)
    try:
        assert remote.restore_connector()['ok']
        assert get('active', '/digest').text == digest(live.new)
        assert live.requests[0] == live.requests[1]
    finally:
        monitor.close()
        monitor.worker.join(5)


def test_service_update_wait_is_bounded_and_ends_at_commit(live, monkeypatch):
    with pytest.raises(renew._Retry):
        advance(live, 'lost')
    elapsed = 0

    async def sleep(seconds):
        nonlocal elapsed
        elapsed += seconds
        assert elapsed <= 600
    monkeypatch.setattr(renew, 'time', SimpleNamespace(time=time.time, monotonic=lambda: elapsed))
    monkeypatch.setattr(renew, 'asyncio', SimpleNamespace(to_thread=asyncio.to_thread, sleep=sleep))
    asyncio.run(renew.wait_before_update())
    assert elapsed == 600
    advance(live, 'token')
    asyncio.run(renew.wait_before_update())
    assert elapsed == 600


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
