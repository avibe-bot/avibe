"""Behavior of the scheduled device credential check, isolated from real issuers and connectors."""
from concurrent.futures import ThreadPoolExecutor
import http.client
import io
import json
from types import SimpleNamespace

import pytest

from config.v2_config import V2Config
from vibe import binding_cut, binding_health as health, remote_access as remote


@pytest.fixture
def config(tmp_path, monkeypatch):
    monkeypatch.setattr(binding_cut, 'latest', None)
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
    (401, b'{"error":"invalid_device_secret"}', 'application/json', '0', 'withdrawn'),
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
        with pytest.raises(remote._DeviceWithdrawn if expected == 'withdrawn' else ValueError):
            health.read_revision(config)
    assert calls == ['connect', ('GET', '/api/v1/instances/instance/authorization-revision'), 'close']


@pytest.mark.parametrize('duplicate, short', [(False, False), (True, False), (False, True)])
def test_only_one_withdrawal_header_and_a_complete_http_body_count(config, monkeypatch, duplicate, short):
    body = b'{"error":"invalid_device_secret"}'
    wire = (b'HTTP/1.1 401 Unauthorized\r\nContent-Type: application/json\r\n'
            + b'X-Avibe-Device: withdrawn\r\n' * (2 if duplicate else 1)
            + f'Content-Length: {len(body) + int(short)}\r\n\r\n'.encode() + body)
    response = http.client.HTTPResponse(SimpleNamespace(makefile=lambda mode: io.BytesIO(wire)))
    response.begin()
    conn = SimpleNamespace(connect=lambda: None, request=lambda *a, **kw: None,
                           getresponse=lambda: response, close=response.close)
    target = SimpleNamespace(base_url='https://issuer.test', requires_proxy=False, host_header='issuer.test')
    monkeypatch.setattr(remote, '_normalize_pairing_backend_url', lambda url: (target, None))
    monkeypatch.setattr(remote, '_validated_backend_proxy_url', lambda url: None)
    monkeypatch.setattr(remote, '_validated_backend_connections', lambda *_: [conn])
    with pytest.raises(remote.BackendRequestError) as caught:
        health.read_revision(config)
    assert type(caught.value) is (remote.BackendRequestError if duplicate or short else remote._DeviceWithdrawn)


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
        peer.now += peer.rtt
        if peer.status == 'timeout':
            raise TimeoutError()
        headers = {'Content-Type': 'application/json', 'X-Avibe-Device': peer.word}
        return SimpleNamespace(status=peer.status, getheader=headers.get, read=lambda n: peer.body[:n])

    connection = SimpleNamespace(connect=lambda: None, request=lambda *a, **kw: None, getresponse=reply, close=lambda: None)
    monkeypatch.setattr(remote, '_validated_backend_connections', lambda *_: [connection])

    def poll(second, word='withdrawn', *, status=401, body=b'{"error":"invalid_device_secret"}', rtt=0):
        peer.now, peer.word, peer.status, peer.body, peer.rtt = second, word, status, body, rtt
        return remote.sync_authorization_revision_once(monitor=peer.monitor)

    def spawn(*_, publish, **kwargs):
        peer.pids.add(72)
        remote._pid_path().write_text('72')
        publish(72, None)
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


@pytest.mark.parametrize('fallback', [True, False])
def test_only_scheduled_validated_reads_can_report_withdrawal(config, issuer, monkeypatch, fallback):
    calls = []

    def unvalidated(*args):
        calls.append(issuer.now)
        raise remote._DeviceWithdrawn(401, {'error': 'invalid_device_secret'})

    monkeypatch.setattr(remote, '_device_json_request', unvalidated)
    if not fallback:
        issuer.monitor = None
    for second in range(0, 121, 15):
        assert issuer.poll(second, status='timeout')['error'] == 'invalid_device_secret'
    assert calls == list(range(0, 121, 15))
    assert issuer.reads == (calls if fallback else [])
    assert health.rejected_at(config) is None and issuer.pids == {71}


ENDING = b'{"authorization_revision":3,"hostname_generation":0,"binding_ending":true}'
PLAIN = b'{"authorization_revision":3}'


@pytest.mark.parametrize('word', ['ending', 'withdrawn'])
def test_one_word_cuts_outside_but_not_the_connector(config, issuer, word):
    earlier = health.before_question()
    issuer.poll(0, status=200, body=ENDING) if word == 'ending' else issuer.poll(0)
    assert binding_cut.held() and health.member_push_held(config)
    assert issuer.pids == {71} and not issuer.events
    health.observe_answer(config, earlier, ending=False)
    assert binding_cut.held() and health.member_push_held(config)
    issuer.poll(15, status=200, body=PLAIN)
    assert not binding_cut.held() and not health.member_push_held(config)
    assert issuer.pids == {71} and not issuer.events and health.rejected_at(config) is None


@pytest.mark.parametrize('status,word,body', [
    ('timeout', None, b''), (502, None, ENDING), (503, None, ENDING),
    (401, None, b'{"error":"invalid_device_secret"}'), (401, 'withdrawn', b'{"error":"invalid_device_secret"} '),
    (200, None, b'{"binding_ending":true}'), (200, None, b'{"authorization_revision":3,"binding_ending":true}'),
    (200, None, ENDING[:-1]), (200, None, ENDING + b' ' * 4096),
    (200, None, ENDING.replace(b':0', b':false')), (200, None, ENDING.replace(b'true', b'true,"binding_ending":true')),
    *((200, None, ENDING.replace(b'true', value)) for value in (b'false', b'1', b'null', b'"true"')),
])
def test_unclear_and_fallback_answers_neither_close_nor_reopen(config, issuer, monkeypatch, status, word, body):
    monkeypatch.setattr(remote, '_device_json_request', lambda *_: json.loads(ENDING))
    issuer.poll(0, word, status=status, body=body)
    assert not binding_cut.held() and not health.member_push_held(config)
    issuer.poll(15, status=200, body=ENDING)
    monkeypatch.setattr(remote, '_device_json_request', lambda *_: json.loads(PLAIN))
    issuer.poll(30, word, status=status, body=body)
    assert binding_cut.held() and health.member_push_held(config) and issuer.pids == {71}


@pytest.mark.parametrize('change', ['migration', 'reset', 'pending', 'unreadable', 'rebind'])
def test_recheck_at_answer_even_if_the_question_was_admitted(config, issuer, monkeypatch, change):
    def answer(_):
        if change == 'migration':
            monkeypatch.setattr(remote.runtime, 'database_migration_in_progress', lambda: True)
        elif change == 'reset':
            monkeypatch.setattr('vibe.binding_admission.reset_in_progress', lambda: True)
        elif change == 'rebind':
            config.remote_access.vibe_cloud.instance_secret = 'another'
            config.save()
        else:
            record = (None, 'error') if change == 'unreadable' else ({'phase': 'prepared'}, None)
            monkeypatch.setattr(remote, '_read_pending_pairing_record', lambda: record)
        raise remote._DeviceWithdrawn(401, {'error': 'invalid_device_secret'})

    monkeypatch.setattr(health, 'read_revision', answer)
    issuer.poll(0)
    assert binding_cut.latest is None and not health.member_push_held(config) and issuer.pids == {71}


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


def test_six_slow_answers_with_a_31_second_gap_still_stop(issuer):
    # 15 seconds between requests plus 16 seconds in the reader.
    for second in range(0, 155, 31):
        issuer.poll(second, rtt=16)
        assert issuer.pids == {71}
    issuer.poll(155, rtt=16)
    assert len(issuer.reads) == 6 and not issuer.pids


def test_sleep_credits_only_one_capped_gap_even_after_six_answers(issuer):
    for second in (0, 3600, 3616, 3632, 3648, 3664, 3680):
        issuer.poll(second, rtt=1)
        assert issuer.pids == {71}
    # 37.5 + 5 * 16 = 117.5 seconds. The next interval crosses 120.
    issuer.poll(3696, rtt=1)
    assert len(issuer.reads) == 8 and not issuer.pids


def test_unknown_replies_add_no_withdrawal_time(issuer):
    for second in range(0, 65, 16):
        issuer.poll(second, rtt=1)
    issuer.poll(80, status='timeout', rtt=1)
    issuer.poll(96, status=503, rtt=1)
    issuer.poll(112, body=b'{"error":"invalid_device_secret","extra":true}', rtt=1)
    for second in range(128, 192, 16):
        issuer.poll(second, rtt=1)
        assert issuer.pids == {71}
    issuer.poll(192, rtt=1)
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


@pytest.mark.parametrize('extra', [{}, *({'withdrawn_at': v} for v in (None, 'bad', False, float('nan'), float('inf')))])
def test_confirmation_upgrades_an_ordinary_rejection_preserving_since(config, issuer, extra):
    epoch = health.pairing_epoch(config)
    health._path().write_text(json.dumps({'epoch': epoch, 'since': 9100, **extra}))
    assert health.rejected_at(config) == 9100 and health.withdrawn_at_epoch(epoch) is None
    for second in range(0, 120, 15):
        issuer.poll(second)
        assert issuer.pids == {71}
    issuer.poll(120)
    assert not issuer.pids
    assert json.loads(health._path().read_text()) == {'epoch': epoch, 'since': 9100, 'withdrawn_at': 10120}


def test_after_a_failed_stop_and_restart_the_next_word_retries_even_on_slow_cadence(config, issuer, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(remote.runtime, 'stop_pid', lambda pid, timeout: False)
        for second in range(0, 121, 15):
            issuer.poll(second)
    assert issuer.events == ['stop_failed'] and issuer.pids == {71}
    issuer.monitor = health.RevisionMonitor()
    issuer.poll(3720, None)
    assert issuer.poll(3735)['error'] == 'authorization_revision_deferred'
    assert issuer.pids == {71} and health.connector_start_denial(config) == 'binding_rejected'
    issuer.poll(4020)
    assert not issuer.pids and issuer.events == ['stop_failed', 'stop']


def test_busy_lifecycle_defers_until_the_next_word_after_monitor_restart(issuer):
    for second in range(0, 120, 15):
        issuer.poll(second)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with remote._connector_lifecycle():
            assert pool.submit(issuer.poll, 120).result(timeout=5)['error'] == 'invalid_device_secret'
            assert issuer.pids == {71}
    issuer.monitor = health.RevisionMonitor()
    issuer.poll(135)
    assert not issuer.pids


def test_stopped_connector_waits_for_accepted_watermark_to_persist(config, issuer, tmp_path, monkeypatch):
    for second in range(0, 121, 15):
        issuer.poll(second)
    assert not issuer.pids
    schedule = remote._ConnectorRestartSchedule()
    with monkeypatch.context() as patch:
        patch.setattr(remote, '_authorization_revision_state_path', lambda: tmp_path)
        for second in (150, 165):
            assert not issuer.poll(second, status=200, body=b'{"authorization_revision":3}')['ok']
            assert issuer.reads[-1] == second and health.withdrawn_at_epoch(health.pairing_epoch(config)) == 10120
            assert not remote._restart_exited_connector(config, schedule, second)
    assert issuer.poll(180, status=200, body=b'{"authorization_revision":3}')['ok']
    assert health.rejected_at(config) is None
    remote._restart_exited_connector(config, schedule, 180)
    remote._restart_exited_connector(config, schedule, 195)
    assert issuer.pids == {72} and issuer.events == ['stop', 'start']


@pytest.mark.parametrize('slots', ['candidate', 'candidate_file', 'draining', 'all'])
def test_withdrawal_stops_tracked_connectors_with_one_reason(issuer, caplog, slots):
    caplog.set_level('INFO')
    if slots != 'all':
        remote._pid_path().unlink()
        issuer.pids.clear()
    if slots in ('candidate', 'candidate_file', 'all'):
        issuer.pids.add(75)
        remote._candidate_pid_path().write_text('75')
        if slots != 'candidate_file':
            remote._replace_state_connector('candidate', {'pid': 75})
    if slots in ('draining', 'all'):
        issuer.pids.add(76)
        remote._replace_state_connector('draining', {'pid': 76})
    for second in range(0, 136, 15):
        issuer.poll(second)
    assert not issuer.pids and remote.connector_requested() and not remote._candidate_pid_path().exists()
    assert sum('withdrawn' in m.lower() for m in caplog.messages) == 1


@pytest.mark.parametrize('change', ['lock', 'write', 'pairing', 'pending', 'migration', 'reset'])
def test_withdrawal_rechecks_the_current_pairing_and_retries_local_errors(issuer, monkeypatch, tmp_path, change):
    for second in range(0, 120, 15):
        issuer.poll(second)
    with monkeypatch.context() as patch:
        if change == 'lock':
            patch.setattr(remote, '_connector_lifecycle_lock_path', lambda: tmp_path)
        elif change == 'write':
            patch.setattr(health, '_path', lambda: tmp_path)
        elif change == 'migration':
            patch.setattr(remote.runtime, 'database_migration_in_progress', lambda: True)
        elif change == 'reset':
            patch.setattr('vibe.binding_admission.reset_in_progress', lambda: True)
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


@pytest.mark.parametrize(
    ('change', 'said'),
    [
        ({}, True),
        ({'local_reconnect_available': None}, False),
        ({'local_reconnect_available': 'true'}, False),
        ({'enabled': False}, False),
        ({'paired': False}, False),
        ({'running': True}, False),
        ({'binding_state': 'binding_rejected'}, False),
        ({'binding_state': 'needs_reentry'}, False),
        ({'binding_state': 'unbinding'}, False),
        ({'ok': False}, False),
        ({'pid_state': 'unknown'}, False),
        ({'avibe': 'not_running'}, False),
        ({'cloudflared_download': {'downloaded_bytes': 1}}, False),
    ],
)
def test_status_says_when_remote_access_has_to_be_turned_off_and_on(change, said, capsys):
    from vibe import cli

    cli._print_remote_status({
        'ok': True, 'enabled': True, 'paired': True, 'running': False, 'connector_presence': 'stopped',
        'connector_requested': True, 'binary_found': True, 'local_reconnect_available': True, **change,
    })
    lines = capsys.readouterr().out.splitlines()
    assert ("  Remote access isn't connected. On the computer that runs Avibe, turn it off and on again." in lines) is said
    assert not (said and any(line.startswith('  Tunnel:') for line in lines))


@pytest.mark.parametrize(
    ('connected', 'limited', 'line'),
    [
        (True, True, '  Connector: network access limited'),
        (True, False, '  Connector: network access not limited'),
        (True, None, None),
        (False, True, None),
        (None, True, None),
    ],
)
def test_status_says_whether_the_running_connector_is_limited(connected, limited, line, monkeypatch, capsys):
    from vibe import cli, connector_policy

    monkeypatch.setattr(connector_policy, 'limited', lambda result: limited, raising=False)
    cli._print_remote_status({
        'ok': True, 'enabled': True, 'paired': True, 'running': True, 'connector_presence': 'running',
        'tunnel_connected': connected,
    })
    lines = capsys.readouterr().out.splitlines()
    assert [each for each in lines if each.startswith('  Connector:')] == ([line] if line else [])
    if line:
        assert lines[lines.index(line) - 1] == '  Tunnel: connected'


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
