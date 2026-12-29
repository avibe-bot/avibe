"""Behavior of the scheduled device credential check, isolated from real issuers and connectors."""
from types import SimpleNamespace

import pytest

from config.v2_config import V2Config
from vibe import binding_health as health, remote_access as remote


@pytest.fixture
def config(tmp_path, monkeypatch):
    monkeypatch.setenv('AVIBE_HOME', str(tmp_path))
    cfg = V2Config.default()
    cloud = cfg.remote_access.vibe_cloud
    cloud.enabled = True
    cloud.backend_url = 'https://issuer.test'
    cloud.instance_id = 'instance'
    cloud.instance_secret = 'synthetic-device-key'
    cloud.tunnel_token = 'synthetic-token'
    cfg.save()
    return cfg


def test_scheduled_rejection_is_consecutive_persistent_and_reversible(config, monkeypatch):
    now = [1000]
    monitor = health.RevisionMonitor()
    reads = []
    replies = iter(('reject', 'unknown', 'reject', 'reject', 'reject', 'accept'))

    def read(_config):
        reads.append(now[0])
        answer = next(replies)
        if answer == 'reject':
            raise remote.BackendRequestError(401, {'error': 'invalid_device_secret'})
        if answer == 'unknown':
            raise TimeoutError()
        return {'authorization_revision': 3}

    monkeypatch.setattr(health, 'time', SimpleNamespace(time=lambda: now[0]))
    monkeypatch.setattr(remote, 'time', SimpleNamespace(monotonic=lambda: now[0], time=lambda: now[0]))
    monkeypatch.setattr(remote, '_device_json_request', lambda *_: {'authorization_revision': 3})
    monkeypatch.setattr(health, 'read_revision', read)
    monkeypatch.setattr(remote.instance_address, 'note_generation_hint', lambda _: None)
    from storage import remote_access_authorization_service
    monkeypatch.setattr(remote_access_authorization_service, 'mark_matching_revision_checked', lambda **kw: None)
    for second in (1000, 1001, 1015, 1030):
        now[0] = second
        remote.sync_authorization_revision_once(monitor=monitor)
        assert health.rejected_at(config) is None
    now[0] = 1045
    remote.sync_authorization_revision_once(monitor=monitor)
    assert health.rejected_at(V2Config.load()) == 1045
    assert 'synthetic' not in health._path().read_text()
    for name in ('_stop_connector', 'stop', '_resolve_binary'):
        monkeypatch.setattr(remote, name, lambda *_: pytest.fail('must not disturb the running connector'))
    assert remote._start(config, record_request=False)['error'] == 'binding_rejected'
    with pytest.raises(RuntimeError, match='binding_rejected'):
        remote._start_candidate_connector(config, 'not-spawned', 'auto')
    monitor = health.RevisionMonitor()  # Only the verdict survives a restart.
    now[0] = 1165
    remote.sync_authorization_revision_once(monitor=monitor)
    now[0] = 1180
    assert remote.sync_authorization_revision_once(monitor=monitor)['error'] == 'authorization_revision_deferred'
    now[0] = 1465
    assert remote.sync_authorization_revision_once(monitor=monitor) == {'ok': True, 'authorization_revision': 3}
    assert reads == [1000, 1015, 1030, 1045, 1165, 1465]
    assert health.rejected_at(config) is None


@pytest.mark.parametrize('answer', ['accepted', 'rejected'])
def test_split_dns_can_refresh_watermark_but_never_changes_verdict(config, monkeypatch, answer):
    import ipaddress
    monkeypatch.setattr(remote, '_resolve_pairing_backend_addresses', lambda *_: (ipaddress.ip_address('10.2.3.4'),))
    monkeypatch.setattr(remote, '_validated_backend_connections', lambda *_: pytest.fail('private address not pinned'))
    calls = []
    def established(cfg, method, suffix):
        calls.append((method, suffix))
        if answer == 'rejected':
            raise remote.BackendRequestError(401, {'error': 'invalid_device_secret'})
        return {'authorization_revision': 4}
    monkeypatch.setattr(remote, '_device_json_request', established)
    monitor = health.RevisionMonitor()
    for _ in range(2):
        monitor.next_probe = 0
        result = remote.sync_authorization_revision_once(monitor=monitor)
        assert result['ok'] == (answer == 'accepted')
        assert monitor.first is None and health.rejected_at(config) is None
    if answer == 'accepted':
        assert remote._load_authorization_revision_snapshot(config)[0] == 4
    assert calls == [('GET', 'authorization-revision')] * 2


def test_delayed_rejection_cannot_affect_another_pairing_or_recovery(config, monkeypatch):
    monitor = health.RevisionMonitor()
    monitor.due(config, 0)
    monitor.observe(config, 'rejected', 0)
    current = V2Config.load()
    current.remote_access.vibe_cloud.instance_secret = 'replacement'
    current.save()
    monitor.observe(config, 'rejected', 15)
    assert not health._path().exists()
    assert monitor.due(current, 16)
    monitor.observe(current, 'rejected', 16)
    assert health.rejected_at(current) is None
    monkeypatch.setattr(remote, '_read_pending_pairing_record', lambda: ({'phase': 'prepared'}, None))
    monitor.observe(current, 'rejected', 31)
    assert not health._path().exists()


@pytest.mark.parametrize(('status', 'body', 'mime', 'age', 'expected'), [
    (401, b'{"error":"invalid_device_secret"}', 'application/json', '0', 'reject'),
    (401, b'{"error":"invalid_device_secret"}', 'text/html', '0', 'unknown'),
    (401, b'{"error":"invalid_device_secret"}', 'application/json', '60', 'unknown'),
    (429, b'{"error":"invalid_device_secret"}', 'application/json', '0', 'unknown'),
    (302, b'{"error":"invalid_device_secret"}', 'application/json', '0', 'unknown'),
    (200, b'{"authorization_revision":false}', 'application/json', '0', 'unknown'),
    (200, b'{"authorization_revision":4}', 'application/json', '0', 'accept'),
])
def test_reader_uses_validated_proxy_and_classifies_only_issuer_reply(config, monkeypatch, status, body, mime, age, expected):
    calls = []
    target = SimpleNamespace(base_url='https://issuer.test', requires_proxy=True, host_header='issuer.test')
    monkeypatch.setattr(remote, '_normalize_pairing_backend_url', lambda url: (target, None))
    monkeypatch.setattr(remote, '_validated_backend_proxy_url', lambda url: 'http://proxy.test')
    response = SimpleNamespace(status=status, read=lambda limit: body[:limit],
                               getheader={'Content-Type': mime, 'Age': age, 'X-Avibe-Device': 'withdrawn'}.get)
    conn = SimpleNamespace(connect=lambda: calls.append('connect'), request=lambda *a, **kw: calls.append(a),
                           getresponse=lambda: response, close=lambda: calls.append('close'))

    def connections(actual, timeout, proxy):
        assert actual is target and proxy == 'http://proxy.test'
        yield conn

    monkeypatch.setattr(remote, '_validated_backend_connections', connections)
    if expected == 'accept':
        assert health.read_revision(config) == {'authorization_revision': 4}
    else:
        with pytest.raises(remote.BackendRequestError if expected == 'reject' else ValueError):
            health.read_revision(config)
    assert calls == ['connect', ('GET', '/api/v1/instances/instance/authorization-revision'), 'close']


@pytest.fixture
def issuer(config, monkeypatch):
    """Run the scheduled reader and connector lifecycle against a clock, HTTP peer and process table."""
    from storage import remote_access_authorization_service

    peer = SimpleNamespace(now=0, monitor=health.RevisionMonitor(), reads=[], events=[], pids={71})
    remote._pid_path().parent.mkdir(parents=True, exist_ok=True)
    remote._pid_path().write_text('71')
    remote._connector_requested_path().touch()
    clock = SimpleNamespace(monotonic=lambda: peer.now, time=lambda: 10000 + peer.now, sleep=lambda _: None)
    monkeypatch.setattr(health, 'time', clock)
    monkeypatch.setattr(remote, 'time', clock)
    target = SimpleNamespace(base_url='https://issuer.test', requires_proxy=False, host_header='issuer.test')
    monkeypatch.setattr(remote, '_normalize_pairing_backend_url', lambda url: (target, None))
    monkeypatch.setattr(remote, '_validated_backend_proxy_url', lambda url: None)
    monkeypatch.setattr(remote, '_device_json_request', lambda *_: {'authorization_revision': 3})
    monkeypatch.setattr(remote.instance_address, 'note_generation_hint', lambda _: None)
    monkeypatch.setattr(remote_access_authorization_service, 'mark_matching_revision_checked', lambda **kw: None)

    def reply():
        peer.reads.append(peer.now)
        if peer.status == 'timeout':
            raise TimeoutError()
        headers = {'Content-Type': 'application/json', 'X-Avibe-Device': peer.word}
        return SimpleNamespace(status=peer.status, getheader=headers.get, read=lambda n: peer.body[:n])

    connection = SimpleNamespace(connect=lambda: None, request=lambda *a, **kw: None, getresponse=reply, close=lambda: None)
    monkeypatch.setattr(remote, '_validated_backend_connections', lambda *_: [connection])

    def poll(second, word='withdrawn', *, status=401, body=b'{"error":"invalid_device_secret"}'):
        peer.now, peer.word, peer.status, peer.body = second, word, status, body
        return remote.sync_authorization_revision_once(monitor=peer.monitor)

    def spawn(*_):
        peer.pids.add(72)
        remote._pid_path().write_text('72')
        return 72

    peer.poll = poll
    monkeypatch.setattr(remote, '_cloudflared_pid_state', lambda pid: 'cloudflared' if pid in peer.pids else 'dead')
    monkeypatch.setattr(remote.runtime, 'stop_pid', lambda pid, timeout: peer.pids.remove(pid) is None)
    monkeypatch.setattr(remote, '_spawn_connector', spawn)
    monkeypatch.setattr(remote, '_resolve_binary', lambda _: 'cloudflared')
    monkeypatch.setattr(remote, '_version', lambda _: 'fixture')
    monkeypatch.setattr(remote, '_allocate_metrics_url', lambda: 'http://127.0.0.1:4321/metrics')
    monkeypatch.setattr(remote, '_ensure_cloudflared_pin', lambda _: None)
    monkeypatch.setattr(remote, '_retire_legacy_cloudflared', lambda *_: None)
    monkeypatch.setattr(remote, '_report_runtime_status_async', lambda *a, event, **kw: peer.events.append(event))
    return peer


def test_withdrawal_stops_only_the_connector_and_acceptance_restores_it(config, issuer, caplog):
    """RA-TQ-034: a requested connector recovers only after the issuer accepts the pairing."""
    caplog.set_level('INFO')
    for second in range(0, 120, 15):
        issuer.poll(second)
        assert issuer.pids == {71}
    issuer.poll(120)
    assert not issuer.pids and remote.connector_requested()
    assert health.pairing_epoch(V2Config.load()) == health.pairing_epoch(config)
    assert V2Config.load().remote_access.vibe_cloud.enabled
    assert remote.restore_connector()['error'] == 'binding_rejected'
    issuer.monitor = health.RevisionMonitor()
    schedule = remote._ConnectorRestartSchedule()
    for second in (135, 150, 3690, 3705):
        issuer.poll(second)
        assert issuer.reads[-1] == second
        assert not remote._restart_exited_connector(config, schedule, second)
    assert issuer.events == ['stop']
    assert sum('withdrawn' in m.lower() for m in caplog.messages) == 1
    assert issuer.poll(3720, status=200, body=b'{"authorization_revision":3}')['ok']
    assert health.rejected_at(config) is None
    remote._restart_exited_connector(config, schedule, 3720)
    remote._restart_exited_connector(config, schedule, 3735)
    assert issuer.pids == {72} and issuer.events == ['stop', 'start']


@pytest.mark.parametrize('word', [None, 'Withdrawn', 'withdrawn, withdrawn', 'withdrawn; moved'])
def test_unmarked_refusal_for_an_hour_blocks_only_new_starts(config, issuer, word):
    for second in range(0, 3616, 15):
        issuer.poll(second, word)
    assert issuer.pids == {71} and not issuer.events
    assert health.connector_start_denial(config) == 'binding_rejected'
    assert issuer.reads == [*range(0, 136, 15), *range(435, 3616, 300)]


def test_withdrawal_refuses_a_nonexact_body_and_resumes_ordinary_backoff(issuer):
    for second in range(0, 151, 15):
        issuer.poll(second, body=b'{"error":"other","error":"invalid_device_secret"}')
    assert issuer.pids == {71} and not issuer.events
    assert issuer.reads[-1] == 135


def test_first_stopped_hour_ends_without_extending_the_verdict_on_every_read(issuer):
    for second in range(0, 121, 15):
        issuer.poll(second)
    assert not issuer.pids
    for second in (3705, 3720, 3735, 4020):
        issuer.poll(second)
    assert issuer.reads[-3:] == [3705, 3720, 4020]


def test_five_real_reads_spanning_two_minutes_are_not_six(issuer):
    for second in (0, 30, 60, 90, 120):
        issuer.poll(second)
    assert issuer.pids == {71}
    issuer.poll(135)
    assert not issuer.pids


def test_sleep_and_unknown_replies_add_no_withdrawal_time(issuer):
    issuer.poll(0)
    issuer.poll(3600)
    assert issuer.pids == {71} and issuer.reads == [0, 3600]
    for second in range(3615, 3661, 15):
        issuer.poll(second)
    issuer.poll(3675, status='timeout')
    issuer.poll(3690, status=503)
    issuer.poll(3705, body=b'{"error":"invalid_device_secret","extra":true}')
    for second in range(3720, 3780, 15):
        issuer.poll(second)
        assert issuer.pids == {71}
    issuer.poll(3780)
    assert not issuer.pids


@pytest.mark.parametrize('interruption', ['restart', 'accepted', 'accepted_write_failed', 'unmarked'])
def test_partial_withdrawal_does_not_cross_a_break(config, issuer, interruption, monkeypatch, tmp_path):
    for second in range(0, 105, 15):
        issuer.poll(second)
    if interruption == 'restart':
        issuer.monitor = health.RevisionMonitor()
    elif interruption == 'accepted_write_failed':
        with monkeypatch.context() as patch:
            patch.setattr(remote, '_authorization_revision_state_path', lambda: tmp_path)
            assert not issuer.poll(105, status=200, body=b'{"authorization_revision":3}')['ok']
            assert health.connector_start_denial(config) == 'binding_rejected'
    elif interruption == 'accepted':
        assert issuer.poll(105, status=200, body=b'{"authorization_revision":3}')['ok']
    else:
        issuer.poll(105, None)
    for second in range(120, 240, 15):
        issuer.poll(second)
        assert issuer.pids == {71}
    issuer.poll(240)
    assert not issuer.pids


def test_withdrawal_respects_a_later_user_stop(config, issuer, monkeypatch):
    for second in range(0, 121, 15):
        issuer.poll(second)
    assert not issuer.pids and remote.connector_requested()
    monkeypatch.setattr(remote, '_record_device_access_switch', lambda *_: None)
    assert remote.stop()['ok']
    assert issuer.poll(135, status=200, body=b'{"authorization_revision":3}')['ok']
    schedule = remote._ConnectorRestartSchedule()
    for second in (135, 165):
        assert not remote._restart_exited_connector(config, schedule, second)
    assert not issuer.pids and not remote.connector_requested()


@pytest.mark.parametrize('change', ['lock', 'write', 'pairing', 'pending'])
def test_withdrawal_rechecks_the_current_pairing_and_retries_local_errors(issuer, monkeypatch, tmp_path, change):
    for second in range(0, 120, 15):
        issuer.poll(second)
    with monkeypatch.context() as patch:
        if change == 'lock':
            patch.setattr(remote, '_connector_lifecycle_lock_path', lambda: tmp_path)
        elif change == 'write':
            patch.setattr(health, '_path', lambda: tmp_path)
        else:
            lifecycle = remote._connector_lifecycle

            def racing_lock(**kw):
                if change == 'pairing':
                    replacement = V2Config.load()
                    replacement.remote_access.vibe_cloud.instance_secret = 'replacement'
                    replacement.save()
                else:
                    patch.setattr(remote, '_read_pending_pairing_record', lambda: ({'phase': 'prepared'}, None))
                return lifecycle(**kw)

            patch.setattr(remote, '_connector_lifecycle', racing_lock)
        assert issuer.poll(120)['error'] == 'invalid_device_secret'
        assert issuer.pids == {71}
    issuer.poll(135)
    assert issuer.pids == ({71} if change == 'pairing' else set())


def test_stopped_withdrawal_has_the_existing_rejected_restart_status(config, issuer, capsys):
    from vibe import cli, desktop_local_instance, remote_rebind

    def snapshot():
        assert not issuer.pids and remote.connector_requested()
        status = remote.status(config)
        state = remote_rebind.read_state()
        assert state == ('binding_rejected', False, None)
        cli._print_remote_status({**status, 'connector_requested': remote.connector_requested(), 'binding_state': state[0]})
        return status, desktop_local_instance.describe(), state, capsys.readouterr().out

    issuer.poll(0, None)
    issuer.poll(15, None)
    assert remote.stop_connector()['stopped']
    assert remote.restore_connector()['error'] == 'binding_rejected'
    baseline = snapshot()
    assert issuer.poll(30, status=200, body=b'{"authorization_revision":3}')['ok']
    assert remote.restore_connector()['started']
    for second in range(45, 166, 15):
        issuer.poll(second)
    assert snapshot() == baseline
