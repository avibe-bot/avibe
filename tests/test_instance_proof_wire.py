"""Exercise the issuer boundaries with a real sealed snapshot and distinct filing and wire values."""
from contextlib import suppress
import json
import time
from types import SimpleNamespace

import pytest

from config.v2_config import V2Config
from core.mobile_health_contract import MobileError
from storage.importer import ensure_sqlite_state
from tests.test_browser_channel_identity import synthetic_custody  # noqa: F401
from tests.test_instance_proof import filing_names
from tests.test_mail_identity import synthetic_slots  # noqa: F401
from tests.test_own_backend_reached import world  # noqa: F401
from tests.test_remote_system_credentials import NAME, PROOF, paired, publish, seal  # noqa: F401
from tests.test_system_secrets import custody  # noqa: F401
from vibe import binding_health, binding_unbind, browser_account_authority, direct_certificates, instance_address
from vibe import permissions, personal_claims, remote_access as remote, tunnel_renewal
from vibe.account_session_revoke import pairing_epoch


@pytest.fixture
def renewed(paired):
    seal(paired)
    return publish()


def check_wire(config, raw, *, field=None):
    if any(not name or name.encode() in raw for name in filing_names(config)):
        pytest.fail('local name on the wire')
    head, _, body = raw.partition(b'\r\n\r\n')
    if raw.count(PROOF.encode()) != 1:
        pytest.fail('expected exactly one proof on the wire')
    if field:
        payload = json.loads(body)
        assert (payload if field == 'status' else payload['predecessor'])['instance_secret'] == PROOF
    else:
        assert b'x-vibe-device-secret: ' + PROOF.encode() in head.lower().split(b'\r\n')


@pytest.mark.parametrize(('path', 'send'), [
    ('/authorization-revision', binding_health.read_revision),
    ('/browser-link/authorization', lambda cfg: browser_account_authority.check_browser_account(
        cfg, subject='owner', account_session_id='account', binding_id='link')),
    ('/paired-instance/unbind', lambda cfg: binding_unbind.send_original(cfg, 'o' * 43, accepted=False)),
    ('/tunnel-token/renew', lambda cfg: tunnel_renewal._exchange(cfg, 'o' * 43, None, time.monotonic() + 30, lambda _: None)),
    ('/claims', lambda cfg: personal_claims._BoundSource.load(True).client().start(
        'installation', 'computer', 'redirect', 'en', origin='http://127.0.0.1', state='fixture-state')),
])
def test_pinned_tls_requests(world, renewed, path, send):
    server = world.serve()
    with suppress(ValueError, RuntimeError, MobileError, personal_claims.ClaimError):  # The TLS peer answers only {}.
        send(renewed)
    assert len(server.heard) == 1 and path.encode() in server.heard[0].splitlines()[0]
    check_wire(renewed, server.heard[0], field='claim' if path == '/claims' else None)


def test_browser_registration(world, renewed, synthetic_custody, monkeypatch):
    from core import device_channel_release
    from vibe import browser_channel_identity

    ensure_sqlite_state()
    server = world.serve()
    monkeypatch.setattr(device_channel_release, 'SHIPS_BROWSER_ACCOUNT_CHANNEL', True)
    with pytest.raises(MobileError):  # Empty receipt.
        browser_channel_identity.register_browser_identity(generation=device_channel_release.browser_account_loaded_generation())
    request, = server.heard
    assert b'/browser-channel-key' in request.splitlines()[0]
    check_wire(renewed, request)


@pytest.mark.parametrize(('path', 'send'), [
    ('/runtime-status', remote.report_runtime_status),
    ('/device-token', remote.mint_device_cloud_token),
    ('/user-token', lambda cfg: remote.mint_cloud_token(cfg, sub='user', email='user@example.invalid')),
    ('/permissions', lambda cfg: permissions._backend_request(cfg, V2Config.load, 'GET', '')),
    ('/certificates/orders', lambda cfg: direct_certificates.DirectCertificateClient().poll(allowed=True)),
    ('/authorization-revision', remote.sync_authorization_revision_once),
    ('/authorization-context', lambda cfg: remote._fetch_authorization_context(
        cfg, {'sub': 'owner'}, {'email': 'owner@example.invalid'}, now=int(time.time()), observed_revision=None)),
    ('/resource-index', lambda cfg: remote.publish_resource_index(cfg, organization_id='org', resources=[])),
    ('/resource-acl-intents', remote.pull_resource_acl_intents),
    ('/resource-acl-acks', lambda cfg: remote.acknowledge_resource_acl_intent(
        cfg, resource_kind='agent', resource_id='agent', revision=1, outcome='applied')),
    ('/hostname-state', lambda cfg: instance_address._read_state_once(instance_address.current_binding(), again=True)),
    ('/hostname-renames', lambda cfg: instance_address._request_change(instance_address.current_binding(), {
        'may_have_landed': True, 'operation_id': 'operation', 'expected_generation': 1,
        'target_hostname': 'next.avibe.bot', 'expected_hostname': 'computer.avibe.bot', 'new_prefix': 'next'})),
])
def test_prepared_requests(renewed, monkeypatch, path, send):
    import requests

    ensure_sqlite_state()
    captured = []

    def collect(self, request, **kwargs):
        captured.append(request)
        raise requests.ConnectionError('offline')

    monkeypatch.setattr(requests.adapters.HTTPAdapter, 'send', collect)
    with suppress(RuntimeError, permissions.PermissionsError):
        send(renewed)
    for probe in captured:
        if probe.path_url == '/health':
            assert PROOF not in repr((probe.headers, probe.body))
    request, = [r for r in captured if r.path_url != '/health']
    assert request.url == f'https://avibe.bot/api/v1/instances/inst_1234{path}'
    head = '\r\n'.join([request.url, *(f'{k}: {v}' for k, v in request.headers.items())])
    check_wire(renewed, head.encode() + b'\r\n\r\n' + (request.body or b''), field='status' if path == '/runtime-status' else None)


def test_a_late_heartbeat_refusal_does_not_withdraw_direct_access(paired, monkeypatch):
    from vibe import direct_lifecycle

    original = seal(paired)
    sent, decisions = [], []

    def reject(url, payload, **kwargs):
        sent.append(payload['instance_secret'])
        if len(sent) == 1:
            publish()
        raise remote.BackendRequestError(401, {'error': 'invalid_device_secret'})

    monkeypatch.setattr(remote, '_json_request', reject)
    monkeypatch.setattr(remote, 'runtime_status_payload', lambda *a, **kw: {'direct_paths_enabled': True})
    monkeypatch.setattr(direct_lifecycle, 'runtime_status_request', lambda config: 'ticket')
    monkeypatch.setattr(direct_lifecycle, 'accept_runtime_status_response', lambda _, result: decisions.append(result))
    assert not remote.report_runtime_status(original)['ok']
    assert sent == [NAME] and not decisions
    assert not remote.report_runtime_status(V2Config.load())['ok']
    assert sent == [NAME, PROOF] and decisions == [{'direct_access_allowed': False}]


def test_hostname_identity_survives_a_new_proof_but_credential_denial_does_not(paired, monkeypatch):
    def refuse(*args, **kwargs):
        raise remote.BackendRequestError(401, {'error': 'invalid_device_secret'})

    seal(paired)
    before = instance_address.current_binding()
    monkeypatch.setattr(remote, '_device_json_request', refuse)
    for key in ('_read_refusal', '_authority', '_endpoint_absent', '_standing_refusal'):
        monkeypatch.setattr(instance_address, key, None)
    monkeypatch.setattr(instance_address, '_read_refused', False)
    monkeypatch.setattr(instance_address, '_authority_epoch', 0)
    assert instance_address._read_state_once(before, again=True) is None
    assert instance_address._read_refusal_for(before) == (409, 'pairing_invalid')
    renewed = publish()
    after = instance_address.current_binding()
    assert instance_address._read_refusal_for(after) is None and before == after
    read = instance_address._StateRead(before, {'generation': 1}, 0, 0, instance_address._authority_epoch)
    assert not instance_address._read_is_stale_locked(read)
    binding_health._set(renewed, rejected=True)
    assert instance_address._read_is_stale_locked(read)


def test_a_permissions_answer_is_still_about_this_pairing(paired, monkeypatch):
    from tests.test_project_access_sync import _Response

    saved = seal(paired)
    sent = []

    def answer(*args, **kwargs):
        sent.append(kwargs['headers']['X-Vibe-Device-Secret'])
        if len(sent) == 1:
            publish()
        return _Response({}, 200)

    monkeypatch.setattr(permissions.requests, 'request', answer)
    permissions._backend_request(saved, V2Config.load, 'GET', '')
    permissions._backend_request(V2Config.load(), V2Config.load, 'GET', '')
    assert sent == [NAME, PROOF]


def test_account_and_notice_requests(world, renewed, monkeypatch):
    from storage.db import get_cached_sqlite_engine
    from storage.device_account_signout import revoke_late
    from tests.test_device_account_signout import A
    from vibe import account_signout_worker, new_device_notices as notices

    ensure_sqlite_state()
    server = world.serve()
    now, epoch = int(time.time()), pairing_epoch(renewed)
    with get_cached_sqlite_engine().begin() as conn:
        revoke_late(conn, epoch=epoch, subject='owner', reference=A, now=now)
    assert account_signout_worker.run_once(V2Config.load)
    row = dict(epoch=epoch, rung=True, kind='signed_in', id='notice', token='notice-token')
    device = dict(first_at=now, display_name='tablet', email='owner@example.invalid', country=None, ip=None, via='tunnel')
    monkeypatch.setattr(notices, '_claim', lambda *_: (row, device))
    monkeypatch.setattr(notices, '_settle', lambda *_: None)
    notices.run_once(V2Config.load)
    assert len(server.heard) == 2
    for raw, route in zip(server.heard, (b'/account-sessions/revoke', b'/new-device')):
        assert route in raw.splitlines()[0]
        check_wire(renewed, raw)


def test_mail_requests(world, paired, monkeypatch, synthetic_slots):
    from core import mail_exchange, mail_fetch, mail_names, mail_relay
    from storage.db import get_cached_sqlite_engine
    from tests.test_mail_identity import _installed
    from vibe import mailboxes, mail_friends
    from vibe.authorization import AuthorizationContext

    ensure_sqlite_state()
    server = world.serve()
    engine = get_cached_sqlite_engine()
    context = AuthorizationContext(instance_role='owner')
    for module in (mailboxes, mail_exchange):
        monkeypatch.setattr(module, 'letters_released', lambda _: True)
    monkeypatch.setattr(mail_names, 'open_generation', lambda _: 'mailbox')
    seal(paired)
    exchange = mail_exchange.MailExchange(engine)
    previous = mail_exchange._Round(exchange)
    renewed = publish()
    assert previous.commit(lambda: 'accepted') == 'accepted'
    with pytest.raises(mail_exchange._Pause) as retry:
        previous.relay.get()
    assert retry.value.state is mail_exchange.State.RETRY and not server.heard
    with pytest.raises(mail_relay.RelayError):
        mail_exchange._Round(exchange).relay.get()
    _installed()
    fetcher = mail_fetch.Beside(SimpleNamespace(engine=engine, service=exchange, beside=[]))
    relay, _ = fetcher._relay()
    with pytest.raises(mail_relay.RelayError):
        relay.get()
    mailboxes._offered(engine, context)
    mail_friends.request_friends(lambda: engine, context, 'find', {'address': 'alice@other'})
    publish(NAME)
    real_report = mail_relay.Relay.report

    def renew_before_dispatch(relay, letter):
        if relay.secret == NAME:
            publish()
        return real_report(relay, letter)

    monkeypatch.setattr(mail_relay.Relay, 'report', renew_before_dispatch)
    monkeypatch.setattr(mail_friends.mail_quiet, 'reported', lambda *_: {'id': 'letter'})
    result, _ = mail_friends.request_friends(lambda: engine, context, 'report', {'id': 'a' * 64})
    assert result.get('error') != 'changed'
    routes = [b'key', b'key', b'key', b'lookup', b'report']
    assert [raw.splitlines()[0].split()[1].split(b'/')[-1] for raw in server.heard] == routes
    for raw in server.heard:
        check_wire(renewed, raw)


@pytest.mark.parametrize('in_flight', [True, False])
def test_a_mail_refusal_cannot_require_pairing_again_after_publication(paired, monkeypatch, in_flight):
    from core import mail_exchange, mail_relay
    from storage.db import get_cached_sqlite_engine

    ensure_sqlite_state()
    seal(paired)
    exchange = mail_exchange.MailExchange(get_cached_sqlite_engine())
    monkeypatch.setattr(mail_exchange, 'letters_released', lambda _: True)
    sent = []

    def ask(turn, submit):
        sent.append(turn.relay.secret)
        if len(sent) == 1:
            if in_flight:
                publish()
            raise mail_relay.RelayError(mail_relay.Failure.UNAUTHORIZED)
        turn.state = mail_exchange.State.READY

    monkeypatch.setattr(mail_exchange._Round, 'run', ask)
    exchange.tick()
    if in_flight:
        assert exchange.state != mail_exchange.State.AUTH
    else:
        assert exchange.state == mail_exchange.State.AUTH
        publish()
    exchange.tick()
    assert sent == [NAME, PROOF]


def test_a_failed_proof_recheck_cannot_lose_a_committed_submission(paired, monkeypatch):
    from config import paths
    from core import mail_exchange, mail_relay
    from storage.db import get_cached_sqlite_engine

    ensure_sqlite_state()
    seal(paired)
    monkeypatch.setattr(mail_exchange, 'letters_released', lambda _: True)
    exchange = mail_exchange.MailExchange(get_cached_sqlite_engine())
    receipt = mail_exchange.Result(mail_exchange.Outcome.ACCEPTED, letter_id='stored')

    def ask(turn, submit):
        turn.submission = receipt
        paths.get_config_path().write_bytes(b'{')
        raise mail_relay.RelayError(mail_relay.Failure.UNAUTHORIZED)

    monkeypatch.setattr(mail_exchange._Round, 'run', ask)
    assert exchange._cycle(mail_exchange._Round(exchange), submit=True) is receipt


@pytest.mark.asyncio
@pytest.mark.parametrize('published', ['first', 'before', 'during', 'collected', 'from_plaintext', 'repaired', 'plain_repaired'])
async def test_audio_requests(paired, tmp_path, published):
    import aiohttp
    from aiohttp import web
    from core.audio_asr import AudioAsrService
    from core.handlers import device_prompt_cache
    from core.handlers.device_session import DeviceSessions
    from core.handlers.device_voice import handle_device_voice, VoiceUpstreamFailure
    from core.handlers.device_realtime import RealtimeSession
    from tests.test_device_voice import audio, site
    from vibe import system_secrets as system

    captured = []

    async def receive(request):
        head = b'\r\n'.join([request.raw_path.encode(), *(k + b': ' + v for k, v in request.raw_headers)])
        captured.append(head + b'\r\n\r\n' + await request.read())
        if request.path == '/v1/audio/speech':
            return web.Response(body=audio(), content_type='audio/wav')
        return web.Response(status=503)

    app = web.Application()
    app.router.add_route('*', '/{path:.*}', receive)
    runner, port = await site(app)
    paired.remote_access.vibe_cloud.backend_url = f'http://127.0.0.1:{port}'
    paired.audio_asr.enabled = True
    if published == 'first':
        config = V2Config.default()
        config.save()
    else:
        paired.save()
        config = paired if published in ('from_plaintext', 'plain_repaired') else seal(paired)
        if published == 'before':
            config = publish()
    controller = SimpleNamespace(config=config)
    controller.device_sessions = DeviceSessions(controller, SimpleNamespace(verify_peer=lambda peer: object()), None)
    asr = AudioAsrService(controller.config)
    realtime = RealtimeSession(controller.config, 'fixture')
    speech = SimpleNamespace(expired=False, caller_env={}, arguments={'action': 'speech', 'text': 'Fixed.'})
    try:
        if published == 'first':
            assert await asr.runtime_config() is None
            # The first binding installs a single credential, not a renewed pair.
            paired.remote_access.vibe_cloud.instance_secret = PROOF
            paired.save()
            seal(paired)
        elif published != 'before':
            assert (await asr.runtime_config()).device_secret == NAME
            if published == 'from_plaintext':
                seal(paired)
            if published in ('repaired', 'plain_repaired'):
                # A new binding to this same instance has a new name and session.
                replacement = V2Config.load() if published == 'plain_repaired' else paired
                replacement.remote_access.vibe_cloud.instance_secret = PROOF
                replacement.remote_access.vibe_cloud.session_secret = 'fixture-new-session'
                if published == 'plain_repaired':
                    replacement.save()
                else:
                    seal(replacement)
            else:
                publish()
            if published in ('collected', 'repaired'):
                removed = system.SystemSecretStore(allow_remote_access_sealing=True).gc_unreferenced_envelopes(grace_seconds=0)
                assert removed >= (2 if published == 'repaired' else 1)
                system.invalidate_remote_access_cache()
        result = await handle_device_voice(controller, speech, peer=object())
        assert result['payload']['ok'] and controller.config is config
        wav = tmp_path / 'fixture.wav'
        wav.write_bytes(audio())
        attachment = SimpleNamespace(local_path=str(wav), name=wav.name, mimetype='audio/wav')
        async with aiohttp.ClientSession() as client:
            with suppress(RuntimeError, ValueError, ConnectionError):
                await asr._transcribe_one(client, await asr.runtime_config(), attachment, time.monotonic() + 5)
        with suppress(RuntimeError, ValueError, ConnectionError):
            await asr.transcribe_voice_segment(None, dictation_id='test', sequence=0, overlap_ms=0,
                final=True, finalize_only=True, receipts=[], before='', after='')
        with pytest.raises(VoiceUpstreamFailure):
            await realtime._connect()
    finally:
        await realtime.close()
        await runner.cleanup()
    assert [raw.splitlines()[0] for raw in captured] == [b'/v1/audio/speech', b'/v1/audio/transcriptions',
                                                       b'/v1/voice/dictations', b'/v1/voice/conversations']
    live = V2Config.load()
    for raw in captured:
        check_wire(live, raw)
    runtime = await asr.runtime_config()
    assert device_prompt_cache.scope(controller.config, runtime)[-1] == pairing_epoch(live)


@pytest.mark.parametrize('change', ['damaged', 'disabled', 'rebound', 'redirected', 'removed'])
def test_voice_never_falls_back_or_changes_the_target(paired, change):
    from config import paths
    from core.audio_asr import AudioAsrService

    original = paired if change == 'removed' else seal(paired)
    service = AudioAsrService(original)
    assert service._runtime_config().device_secret == NAME
    if change == 'removed':
        paths.get_config_path().unlink()
    elif change == 'damaged':
        publish('{')
    else:
        live = publish()
        cloud = live.remote_access.vibe_cloud
        if change == 'disabled':
            cloud.enabled = False
        elif change == 'redirected':
            cloud.backend_url = 'https://other.invalid'
        else:
            cloud.instance_id = 'another-instance'
        live.save()
    assert service._runtime_config() is None
