"""Native retirement is decided by ingress, not by device or Session identity."""
import asyncio
from collections import OrderedDict
from urllib.parse import unquote

import pytest
from sqlalchemy import event
from sqlalchemy.engine import Engine

from core import device_channel_release
from storage.mobile_store import MobileStore
from tests import test_instance_address as hosts
from tests.test_instance_address import address  # noqa: F401 (pytest fixture)
from tests.test_mobile_health import pair_device
from vibe import instance_address, instance_address_responses, remote_access, ui_mobile_routes, ui_server
from vibe.direct_ingress import DIRECT_INGRESS_SCOPE_KEY
from vibe.ui_compat import _build_scope

ROOT = '/api/mobile/device/v1/'
MISSING = 'mreq_' + '0' * 32
RETIRED = b'{"ok":false,"code":"contract_unsupported"}'


@pytest.fixture
def roles(address, monkeypatch):
    hosts.rename_to('new')
    hosts.run()
    assert hosts.binding().active_host == hosts.NEW and instance_address.cleanup_ready(hosts.OLD)
    monkeypatch.setattr(ui_server, '_auth_ratelimit', OrderedDict())
    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', True)
    return address


def call(host, method, target, *, credential=None, direct=False, on_send=None, opaque_credentials=False):
    # TestClient buffers bodies and follows redirects. Drive the registered ASGI
    # stack so an accidental receive or a lost cleanup lease is observable.
    headers = {'host': host, 'cookie': f'{remote_access.SESSION_COOKIE_NAME}=fixture'}
    if credential is not None:
        headers['authorization'] = 'Bearer ' + credential
    scope = _build_scope(method, 'https://fixture.invalid' + target, headers)
    if opaque_credentials:
        class Opaque(bytes):
            def decode(self, *args, **kwargs):
                pytest.fail('cleanup decoded a credential header')

        scope['headers'] = [(k, Opaque(v) if k in {b'authorization', b'cookie'} else v) for k, v in scope['headers']]
    scope['path'] = unquote(scope['path'])
    if direct:
        scope[DIRECT_INGRESS_SCOPE_KEY] = {'peer': 'fixture'}
    sent = []

    async def receive():
        pytest.fail('retirement read the request body')

    async def send(message):
        if on_send:
            on_send(message)
        sent.append(message)

    asyncio.run(ui_server.app(scope, receive, send))
    start, *chunks = sent
    assert start['type'] == 'http.response.start' and not chunks[-1].get('more_body')
    return start['status'], dict(start['headers']), b''.join(chunk['body'] for chunk in chunks)


def forbid(*args, **kwargs):
    pytest.fail('retirement consulted credentials, a Session, or device storage')


def guard_device_work(monkeypatch):
    monkeypatch.setattr(MobileStore, '__init__', forbid)
    monkeypatch.setattr(MobileStore, 'transaction', forbid)
    monkeypatch.setattr(ui_mobile_routes, 'current_identity', forbid)
    monkeypatch.setattr(remote_access, 'parse_session_identity', forbid)
    monkeypatch.setattr(instance_address, 'receipt_for_cleanup_request', forbid)


@pytest.fixture
def no_business_sql():
    # Host-role admission may consult its own state. Neither role needs to
    # open a business transaction on the main registry/Session database.
    event.listen(Engine, 'before_cursor_execute', forbid)
    try:
        yield
    finally:
        event.remove(Engine, 'before_cursor_execute', forbid)


def test_all_retired_routes_are_identity_independent(address, monkeypatch, request, tmp_path):
    from config.v2_config import V2Config
    from tests.fixtures.device_fresh_paired import started_pair

    # Produce the credential on the released path before starting the switched home.
    store = MobileStore()
    phone, existing = pair_device(store)
    bearer = phone['credential']
    assert store.lookup_credential(bearer)['id'] == phone['device_id']
    with store.transaction() as db:
        assert [r[0] for r in db.execute('SELECT id FROM requests WHERE id IN (?,?)', (existing['id'], MISSING))] == [existing['id']]
    request.getfixturevalue('roles')
    with started_pair(monkeypatch, V2Config.load(), test_root=tmp_path) as source:
        # The bearer was valid before the move. Do not require the retired authenticator
        # to accept it now; prove the request still exists on the actual paired source.
        with source.mobile_store().transaction(read_only=True) as db:
            assert db.execute('SELECT id FROM requests WHERE id=?', (existing['id'],)).fetchone()[0] == existing['id']
    request.getfixturevalue('no_business_sql')
    guard_device_work(monkeypatch)
    for host in (hosts.NEW, hosts.OLD):
        def lease(_):
            assert bool(instance_address._inflight.get(host)) == (host == hosts.OLD)

        for credential in (None, 'x' * 43, bearer):
            for method, suffix in (
                ('POST', 'pair'), ('POST', 'binding-ticket'), ('PUT', 'manifest'), ('PUT', 'health/days'),
                ('POST', 'requests/claim'), ('DELETE', 'health'), ('DELETE', ''),
                ('POST', f"requests/{existing['id']}/result"), ('POST', f'requests/{MISSING}/result'),
            ):
                status, headers, body = call(host, method, ROOT + suffix, credential=credential, on_send=lease,
                                             opaque_credentials=host == hosts.OLD)
                assert status == 426 and body == RETIRED, (host, method, suffix, status)
                assert headers[b'content-type'] == b'application/json' and headers[b'cache-control'] == b'no-store'
                assert not {b'location', b'www-authenticate', b'set-cookie', b'clear-site-data', b'x-avibe-address'} & headers.keys()
                assert all(hosts.NEW.encode() not in v for v in headers.values())
                assert not instance_address._inflight.get(host)


def test_noncanonical_targets_keep_their_boundaries(roles, monkeypatch):
    monkeypatch.setattr(MobileStore, '__init__', forbid)
    for method, suffix in [('PATCH', 'manifest'), ('PUT', 'manifest/'), ('PUT', 'man%69fest'),
                           ('DELETE', 'health?x=1'), ('POST', f'requests/{MISSING.upper()}/result')]:
        status, headers, body = call(hosts.OLD, method, ROOT + suffix)
        assert (status, body) == (401, instance_address_responses.DEVICE_REFUSAL_BODY)
        assert b'clear-site-data' not in headers
        if '?' in suffix:
            # Unlike released dispatch (covered below), the switched build
            # refuses a query before the store, even for canonical DELETE.
            assert call(hosts.NEW, method, ROOT + suffix)[::2] == (401, b'{"ok":false,"code":"device_unauthorized"}')
        else:
            def outcome():
                status, headers, body = call(hosts.NEW, method, ROOT + suffix)
                return status, headers.get(b'location'), body

            switched = outcome()
            with monkeypatch.context() as off:
                off.setattr(device_channel_release, 'SHIPS_V1', False)
                assert switched == outcome()
    # Ordinary sign-in/cleanup paths are not part of the native exception.
    assert hosts.get(hosts.NEW, '/api/session').status_code == 200
    assert hosts.is_cleaning(hosts.get(hosts.OLD, '/api/session'))


def test_ingress_denials_precede_retirement(roles, monkeypatch):
    guard_device_work(monkeypatch)
    target = ROOT + 'manifest'
    assert call('bad host', 'PUT', target)[0] == 400
    assert call(hosts.THIRD, 'PUT', target)[0] == 503
    assert call(hosts.OLD, 'PUT', target, direct=True)[0] == 421
    monkeypatch.setattr(ui_server, '_AUTH_RATELIMIT_MAX_PER_WINDOW', 1)
    assert call(hosts.NEW, 'PUT', target)[0] == 426
    assert call(hosts.NEW, 'PUT', target)[0] == 429
    plane, clocks = roles
    plane.fail = RuntimeError('state unavailable')
    clocks.advance(61)
    assert call(hosts.OLD, 'PUT', target)[::2] == (503, instance_address_responses.REFUSAL_BODY)


def test_cleanup_permission_lapses_immediately_before_headers(roles, monkeypatch):
    _, clocks = roles
    original = instance_address.begin_cleanup_response
    checked = []

    def lapse(host):
        checked.append(host)
        clocks.advance(61)
        return original(host)

    monkeypatch.setattr(instance_address, 'begin_cleanup_response', lapse)
    guard_device_work(monkeypatch)
    assert call(hosts.OLD, 'PUT', ROOT + 'manifest')[::2] == (503, instance_address_responses.REFUSAL_BODY)
    assert checked == [hosts.OLD] and not instance_address._inflight


def test_off_build_keeps_device_dispatch_even_with_query(roles, monkeypatch):
    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', False)
    monkeypatch.setattr(ui_mobile_routes, 'retired_device_route', forbid)
    monkeypatch.setattr(ui_mobile_routes, 'retired_device_response', forbid)
    seen = []
    original = MobileStore.lookup_credential

    def lookup(store, credential):
        seen.append(credential)
        return original(store, credential)

    monkeypatch.setattr(MobileStore, 'lookup_credential', lookup)
    for query in ('', '?x=1'):
        for host in (hosts.NEW, hosts.OLD):
            assert call(host, 'PUT', ROOT + 'manifest' + query, credential='x' * 43)[0] == 401
    assert seen == ['x' * 43] * 2  # active dispatched, cleanup never did
