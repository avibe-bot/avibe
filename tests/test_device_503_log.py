"""Value-free diagnostics for device channel failures."""

import logging
import re
import secrets
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
import requests

from core.handlers import devices, mobile_health
from storage import device_link_read_proof as links, mobile_read_proof as proof
from tests.test_device_link_read_proof import channel, enroll, flight_registered  # noqa: F401
from tests.test_permissions import _config, _InvalidJsonResponse, _projection, _Response
from vibe import binding_admission, internal_client, permissions
from core.mobile_health_contract import MobileError
from vibe import health_refusal_log, ui_server
from vibe import ui_device_channel_routes as routes
from vibe.ui_compat import CompatApp


@pytest.mark.parametrize('reason', ['unlisted_token', 'private@example.test device=123', ['cloud_unavailable']])
def test_device_503_allows_only_known_values(caplog, reason):
    error = MobileError('unknown_code', 503, details={'reason': reason, 'subject': 'private'}, field='device_id')
    health_refusal_log.log_device_503('/private/phone', error, time.monotonic(), None)
    message, = caplog.messages
    assert re.fullmatch(r'device_503 route=other code=other reason=none site=none elapsed_ms=\d+ retry_after=none',
                        message)


@pytest.mark.parametrize('stage', ['private@example.test device=123', ['precheck_no_witness']])
def test_device_503_rejects_unknown_stage(caplog, stage):
    error = MobileError('instance_eligibility_unavailable', 503, details={'stage': stage})
    health_refusal_log.log_device_503(routes.CLAIM_PATH, error, time.monotonic(), None)
    message, = caplog.messages
    assert re.fullmatch(r'device_503 route=claim code=instance_eligibility_unavailable reason=none stage=none '
                        r'site=none elapsed_ms=\d+ retry_after=none', message)


def test_registry_site_skips_external_frames(caplog, tmp_path):
    with pytest.raises(FileNotFoundError) as caught:
        Path(tmp_path, 'private').read_bytes()
    health_refusal_log.log_device_503(routes.CLAIM_PATH, caught.value, time.monotonic(), '30')
    message, = caplog.messages
    assert re.fullmatch(r'device_503 route=claim code=registry_unavailable reason=none exception=FileNotFoundError '
                        r'site=test_device_503_log\.py:\d+ elapsed_ms=\d+ retry_after=30', message)


def test_manifest_503_diagnostic_preserves_reply(monkeypatch, caplog):
    async def ticket():
        return 'proved'

    def unavailable(*args, **kwargs):
        raise MobileError('instance_eligibility_unavailable', 503, details={'reason': 'cloud_unavailable'})

    monkeypatch.setattr(ui_server, 'device_listener_ticket', ticket)
    monkeypatch.setattr(devices, 'report_manifest', unavailable)
    app = CompatApp()
    routes.register_device_channel_routes(app)
    client = app.test_client()

    def manifest():
        response = client.put(routes.MANIFEST_PATH, headers={'Authorization': 'Bearer ' + secrets.token_urlsafe(32)},
                              json={'private': 'not for logging'})
        assert response.status_code == 503
        assert response.json() == {'ok': False, 'code': 'instance_eligibility_unavailable', 'device_channel': 1}
        assert response.headers['cache-control'] == 'no-store'
        assert 'retry-after' not in response.headers
        return response

    caplog.clear()
    original = manifest()
    assert len(caplog.records) == 1
    record, = caplog.records
    assert (record.name, record.levelname) == ('vibe.health_refusal_log', 'WARNING')
    assert re.fullmatch(r'device_503 route=manifest code=instance_eligibility_unavailable reason=cloud_unavailable stage=none '
                        rf'site=test_device_503_log\.py:{unavailable.__code__.co_firstlineno + 1} elapsed_ms=\d+ retry_after=none', record.getMessage())

    def broken(*args, **kwargs):
        raise RuntimeError('diagnostics failed')

    monkeypatch.setattr(health_refusal_log.logger, 'warning', broken)
    retry = manifest()
    assert retry.content == original.content and dict(retry.headers.items()) == dict(original.headers.items())


_PRIVATE = 'https://example.invalid/?token=private user@example.invalid'


@pytest.fixture(autouse=True)
def isolated_cause_times(monkeypatch):
    monkeypatch.setattr(health_refusal_log, '_cause_times', {})


def _causes(caplog, site, *expected, error=''):
    records = [r for r in caplog.records if r.getMessage().startswith('device_cause ')]
    assert all((r.name, r.levelname) == ('vibe.health_refusal_log', 'WARNING') for r in records)
    assert [r.getMessage() for r in records] == [f'device_cause site={site} cause={key} suppressed=0{error}' for key in expected]


def _refusal(monkeypatch, caplog, operation, details, token=None):
    async def ticket():
        return 'proved'

    def run(*args, **kwargs):
        try:
            operation()
        except MobileError as exc:
            assert (exc.status, exc.code, exc.details) == (503, 'instance_eligibility_unavailable', details)
            raise
        pytest.fail('expected refusal')

    async def claim(*args, **kwargs):
        run()

    monkeypatch.setattr(ui_server, 'device_listener_ticket', ticket)
    monkeypatch.setattr(devices, 'report_manifest', run)
    monkeypatch.setattr(routes, '_attached_claim', claim)
    app = CompatApp()
    routes.register_device_channel_routes(app)
    client = app.test_client()
    caplog.clear()
    request, path = (client.post, routes.CLAIM_PATH) if token else (client.put, routes.MANIFEST_PATH)
    reply = request(path, headers={'Authorization': 'Bearer ' + (token or secrets.token_urlsafe(32))}, json={})
    assert reply.status_code == 503 and 'retry-after' not in reply.headers
    assert reply.content == b'{"ok":false,"code":"instance_eligibility_unavailable","device_channel":1}'
    assert len([msg for msg in caplog.messages if msg.startswith('device_503 ')]) == 1


@pytest.mark.parametrize('cause, failure', [
    ('permissions_get_timeout', requests.Timeout(_PRIVATE)),
    ('permissions_get_proxy', requests.exceptions.ProxyError(_PRIVATE)),
    ('permissions_get_connection', requests.ConnectionError(_PRIVATE)),
    ('permissions_get_request_error', requests.RequestException(_PRIVATE)),
    ('permissions_get_http_408', _Response(408, {})), ('permissions_get_http_425', _Response(425, [])),
    ('permissions_get_http_429', _InvalidJsonResponse(429, None)), ('permissions_get_http_5xx', _Response(503, {})),
    ('permissions_get_http_4xx', _Response(403, {'error': _PRIVATE})),
    ('permissions_redirect', _Response(302, {})), ('permissions_invalid_response', _Response(200, [])),
    ('permissions_instance_mismatch', _Response(200, _projection('other'))),
    ('permissions_not_paired', permissions.PermissionsNotPairedError(_PRIVATE)),
    ('permissions_pairing_changed', permissions.PermissionsPairingChangedError(_PRIVATE)),
    ('permissions_error', permissions.PermissionsError(_PRIVATE)), ('config_missing', FileNotFoundError(_PRIVATE)),
    ('local_io_error', OSError(_PRIVATE)), ('invalid_value', ValueError(_PRIVATE)),
    ('cloud_reset', None), ('credentials_missing', None), ('unexpected_source', None), ('instance_mismatch', None),
])
def test_live_owner_cause(monkeypatch, caplog, cause, failure):
    cfg = _config()
    if cause == 'cloud_reset':
        monkeypatch.setattr(binding_admission, 'reset_in_progress', lambda: True)
    elif cause == 'credentials_missing':
        cfg.remote_access.vibe_cloud.instance_secret = ''
    elif failure is None:
        result = SimpleNamespace(source='live' if cause == 'instance_mismatch' else 'other', projection=_projection('other'))
        monkeypatch.setattr(permissions, 'get_current_permissions', lambda _: result)
    else:
        request = Mock(side_effect=[failure])
        monkeypatch.setattr(permissions.requests, 'request', request)
    _refusal(monkeypatch, caplog, lambda: mobile_health.live_owner(cfg), {'reason': 'cloud_unavailable'})
    _causes(caplog, 'live_owner', cause)


@pytest.mark.parametrize('failure', [requests.Timeout(_PRIVATE), _Response(503, {'error': _PRIVATE})])
def test_live_owner_cache(monkeypatch, caplog, failure):
    cfg = _config()
    monkeypatch.setattr(permissions.requests, 'request', Mock(side_effect=[_Response(200, _projection()), failure]))
    assert permissions.get_current_permissions(cfg).source == 'live'
    get = permissions.get_current_permissions
    results = []

    def fetch(config):
        results.append(get(config))
        return results[-1]
    monkeypatch.setattr(permissions, 'get_current_permissions', fetch)
    _refusal(monkeypatch, caplog, lambda: mobile_health.live_owner(cfg), {'reason': 'cloud_unavailable'})
    assert results[0].source == 'cache'
    expected = 'permissions_get_timeout' if isinstance(failure, requests.Timeout) else 'permissions_get_http_5xx'
    _causes(caplog, 'live_owner', expected, 'permissions_cache')


@pytest.mark.parametrize('cause', '''no_witness refresh_no_witness witness_read_failed service_not_owner
    reservation_not_owner reservation_scope_changed reservation_no_subject reservation_failed
    stage_no_generation stage_no_witness stage_bad_directory stage_failed publish_identity_invalid
    publish_scope_changed publish_rejected publish_subject_changed publish_superseded publish_expired publish_failed
    ipc_timeout ipc_transport_error ipc_os_error ipc_unavailable ipc_http_error ipc_invalid_response'''.split())
def test_schedule_cause(channel, monkeypatch, caplog, cause):  # noqa: F811
    from core.handlers import device_schedule
    from storage import device_channel_registry as registry
    from sqlalchemy.engine import Connection

    cfg, _, _ = channel
    token, _ = enroll(channel)
    prepare = proof.prepare_schedule_proof
    missing = cause == 'no_witness'

    def probe():
        with monkeypatch.context() as patch:
            bad = OSError(_PRIVATE)
            if cause.startswith('ipc_'):
                patch.setattr(proof, 'current_process_owns_service_instance', lambda: False)
                patch.setattr(internal_client, '_resolve_endpoint', Mock(side_effect={
                    'ipc_timeout': httpx.ReadTimeout(_PRIVATE), 'ipc_transport_error': httpx.ConnectError(_PRIVATE),
                    'ipc_os_error': bad, 'ipc_unavailable': internal_client.InternalServerUnavailable(_PRIVATE),
                }.get(cause), return_value=SimpleNamespace(transport='tcp', descriptor=None, headers={}, base_url='http://test')))
                reply = httpx.Response(500 if cause == 'ipc_http_error' else 200, json={'error': _PRIVATE})
                patch.setattr(httpx.Client, 'post', Mock(return_value=reply))
            elif cause in ('service_not_owner', 'reservation_not_owner'):
                patch.setattr(proof, 'current_process_owns_service_instance', Mock(side_effect=[True] * (1 if cause == 'service_not_owner' else 2) + [False]))
            elif cause in ('no_witness', 'refresh_no_witness', 'stage_no_witness', 'witness_read_failed'):
                witness = links._select
                attempts = {'no_witness': 0, 'stage_no_witness': 2}.get(cause, 1)
                choices = iter([True] * attempts + [False])
                def select(*args):
                    if next(choices):
                        return witness(*args)
                    if cause == 'witness_read_failed':
                        raise bad
                    return None
                patch.setattr(links, '_select', select)
            elif cause == 'reservation_no_subject':
                patch.setattr(Connection, 'scalar', Mock(return_value=None))
            elif cause == 'reservation_failed':
                patch.setattr(registry, 'reserve_release', Mock(side_effect=bad))
            elif cause == 'reservation_scope_changed':
                scope = proof._scope(cfg, health=False)
                patch.setattr(proof, '_scope', Mock(side_effect=[scope, scope, None]))
            elif cause == 'stage_no_generation':
                patch.setattr(proof, '_generation', lambda _: None)
            elif cause == 'stage_bad_directory':
                patch.setattr(links, 'stat', SimpleNamespace(S_ISDIR=lambda _: False))
            elif cause == 'stage_failed':
                patch.setattr(proof, 'write_atomic', Mock(side_effect=bad))
            elif cause == 'publish_identity_invalid':
                patch.setattr(mobile_health, 'live_owner', lambda _: {'id': 'other'})
            elif cause == 'publish_scope_changed':
                def owner(_):
                    patch.setattr(proof, '_scope', lambda *a, **kw: None)
                    return {'id': cfg.remote_access.vibe_cloud.instance_id, 'owner_subject': 'subject'}
                patch.setattr(mobile_health, 'live_owner', owner)
            elif cause == 'publish_rejected':
                patch.setattr(registry, 'observe', Mock(return_value=False))
            elif cause == 'publish_subject_changed':
                patch.setattr(mobile_health, 'live_owner', lambda _: {'id': cfg.remote_access.vibe_cloud.instance_id, 'owner_subject': 'other'})
                patch.setattr(registry, 'observe', Mock(return_value=True))
            elif cause == 'publish_superseded':
                patch.setattr(registry, 'observation_current', Mock(return_value=False))
            elif cause == 'publish_expired':
                patch.setattr(proof, '_age', lambda _: None)
            elif cause == 'publish_failed':
                patch.setattr(registry, 'observe', Mock(side_effect=bad))
            result = prepare()
            assert result is (None if missing else False)
            return result

    monkeypatch.setattr(proof, 'prepare_schedule_proof', probe)
    def claim():
        device_schedule.claim_once(token, {'wait_seconds': 0, 'allow_create': True, 'exclude': []})
    _refusal(monkeypatch, caplog, claim, {'stage': 'precheck_no_witness' if missing else 'precheck_refresh_failed'}, token)
    _causes(caplog, 'schedule_proof', cause, error=' error=OSError' if cause.endswith('_failed') else '')


@pytest.mark.parametrize('step', ['witness_read', 'reservation', 'stage', 'publish'])
def test_optional_proof_contention_and_fault(channel, monkeypatch, caplog, step):  # noqa: F811
    from config.v2_config import config_file_lock

    cfg, _, _ = channel
    enroll(channel)
    reservation = links.reserve(cfg)
    assert reservation.slot
    subject = reservation.slot['subject']
    operation = {
        'witness_read': links.has_witness,
        'reservation': lambda: links.reserve(cfg),
        'stage': lambda: links._stage(reservation, subject, None, None, health=False),
        'publish': lambda: links.publish_base(reservation, {'id': reservation.scope[0], 'owner_subject': subject}),
    }[step]
    caplog.set_level(logging.INFO, logger='vibe.health_refusal_log')
    caplog.clear()
    if step == 'witness_read':
        # Config is reentrant on its own thread. SQLite uses a different physical connection.
        with ThreadPoolExecutor(max_workers=1) as pool, config_file_lock():
            assert pool.submit(operation).result(timeout=5) is None
    else:
        with proof._registry(timeout=0):
            assert operation() is None
    target, attr = (proof, '_registry') if step == 'stage' else (links, 'try_config_file_lock')
    monkeypatch.setattr(target, attr, Mock(side_effect=RuntimeError(_PRIVATE)))
    assert operation() is None
    assert [(r.levelname, r.getMessage()) for r in caplog.records if r.name == 'vibe.health_refusal_log'] == [
        ('INFO', f'device_cause site=schedule_proof cause={step}_busy suppressed=0'),
        ('WARNING', f'device_cause site=schedule_proof cause={step}_failed suppressed=0 error=RuntimeError'),
    ]


def test_witness_distinguishes_wrapped_contention_from_storage_fault(monkeypatch, caplog):
    from core.mobile_health_contract import ChannelRegistryUnavailable

    caplog.set_level(logging.INFO, logger='vibe.health_refusal_log')
    errors = iter((sqlite3.OperationalError('database is locked'), sqlite3.OperationalError(_PRIVATE)))

    def unavailable():
        try:
            raise next(errors)
        except sqlite3.Error:
            raise ChannelRegistryUnavailable() from None  # read_links hides the underlying error.

    monkeypatch.setattr(links, 'try_config_file_lock', unavailable)
    assert links.has_witness() is None
    assert links.has_witness() is None
    assert caplog.messages == [
        'device_cause site=schedule_proof cause=witness_read_busy suppressed=0',
        'device_cause site=schedule_proof cause=witness_read_failed suppressed=0 error=ChannelRegistryUnavailable',
    ]


def test_busy_suppression_and_non_lock_timeout(monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger='vibe.health_refusal_log')
    clock = Mock(side_effect=[0, 1, 30, 31])
    monkeypatch.setattr(health_refusal_log, 'time', SimpleNamespace(monotonic=clock))
    locked = sqlite3.OperationalError('database table is locked')
    monkeypatch.setattr(links, 'try_config_file_lock', Mock(side_effect=[locked] * 3 + [TimeoutError(_PRIVATE)]))
    for _ in range(4):
        assert links.has_witness() is None
    assert caplog.messages == [
        'device_cause site=schedule_proof cause=witness_read_busy suppressed=0',
        'device_cause site=schedule_proof cause=witness_read_busy suppressed=1',
        'device_cause site=schedule_proof cause=witness_read_failed suppressed=0 error=TimeoutError',
    ]


def test_claim_joins_repair_without_another_cause(channel, monkeypatch, caplog, flight_registered):  # noqa: F811
    from core.handlers import device_schedule
    from storage import device_health_instance_repair

    token, _ = enroll(channel)

    entered = Event()

    def repaired(_):
        assert flight_registered()  # The leader owns the flight.
        entered.set()
        assert flight_registered()  # The claim has joined this flight.
        return True

    monkeypatch.setattr(device_health_instance_repair, 'reconcile', repaired)
    with ThreadPoolExecutor(max_workers=1) as pool:
        def claim():
            leader = pool.submit(links.coordinated_refresh, None, periodic=True, open_source=Mock())
            assert entered.wait(5)
            try:
                device_schedule.claim_once(token, {'wait_seconds': 0, 'allow_create': True, 'exclude': []})
            finally:
                assert leader.result(timeout=5) is False

        _refusal(monkeypatch, caplog, claim, {'stage': 'precheck_refresh_failed'}, token)
    _causes(caplog, 'schedule_proof', 'health_repaired')


def test_rate_limit_and_closed_keys(monkeypatch, caplog):
    log = health_refusal_log.log_device_cause
    clock = Mock(side_effect=[1, 30.99, 30.99, 31])
    monkeypatch.setattr(health_refusal_log, 'time', SimpleNamespace(monotonic=clock))
    log('live_owner', 'cloud_reset')
    log('live_owner', 'cloud_reset')
    log(_PRIVATE, [_PRIVATE])
    log('live_owner', 'cloud_reset')
    assert caplog.messages == [
        'device_cause site=live_owner cause=cloud_reset suppressed=0',
        'device_cause site=unknown cause=unknown suppressed=0',
        'device_cause site=live_owner cause=cloud_reset suppressed=1',
    ]


def test_bad_diagnostic_input_uses_unknown(monkeypatch, caplog):
    class Unexpected:
        def __eq__(self, other):
            raise RuntimeError(_PRIVATE)

    cfg = _config()
    failure = permissions.PermissionsInvalidResponseError(Unexpected())
    monkeypatch.setattr(permissions, 'get_current_permissions', Mock(side_effect=failure))
    _refusal(monkeypatch, caplog, lambda: mobile_health.live_owner(cfg), {'reason': 'cloud_unavailable'})
    _causes(caplog, 'live_owner', 'unknown')


@pytest.mark.parametrize('ready', [True, False])
def test_normal_ipc_answer_has_no_local_cause(monkeypatch, caplog, ready):
    endpoint = SimpleNamespace(transport='tcp', descriptor=None, headers={}, base_url='http://test')
    monkeypatch.setattr(internal_client, '_resolve_endpoint', lambda _: endpoint)
    monkeypatch.setattr(httpx.Client, 'post', Mock(return_value=httpx.Response(200, json={'ready': ready})))
    assert internal_client.prepare_schedule_proof_sync() is ready
    _causes(caplog, 'schedule_proof')


def test_cause_failure_preserves_503(monkeypatch, caplog):
    cfg = _config()
    monkeypatch.setattr(binding_admission, 'reset_in_progress', lambda: True)
    fail = Mock(side_effect=RuntimeError(_PRIVATE))
    monkeypatch.setattr(health_refusal_log, '_cause_times', SimpleNamespace(setdefault=fail))
    _refusal(monkeypatch, caplog, lambda: mobile_health.live_owner(cfg), {'reason': 'cloud_unavailable'})
    fail.assert_called_once()
    _causes(caplog, 'live_owner')
