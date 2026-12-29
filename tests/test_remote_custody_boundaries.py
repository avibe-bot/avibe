"""Credential isolation, successor proof and cold-cache writer regressions."""
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from types import SimpleNamespace

import pytest

from config import paths
from config.credential_fields import PlatformCredentialHealth
from config.v2_config import CONFIG_LOCK, V2Config, config_file_lock, config_file_locked
from tests.test_remote_system_credentials import paired, seal  # noqa: F401
from tests.test_system_secrets import SLACK, custody  # noqa: F401
from vibe import api, binding_reset, remote_access as remote, restart_supervisor as supervisor, system_secrets as system


@pytest.mark.asyncio
@pytest.mark.parametrize('consumer', ['attachments', 'dictation', 'realtime', 'device', 'status', 'http'])
async def test_voice_cold_custody_runs_off_loop(paired, monkeypatch, consumer):
    from core.audio_asr import AudioAsrService, AudioAsrUnavailableError
    from core.handlers.device_realtime import RealtimeSession
    from core.handlers.device_voice import cloud_audio, handle_device_voice
    from vibe import ui_asr_routes, ui_server

    config = seal(paired)
    config.audio_asr.enabled = True
    loop_thread = threading.get_ident()
    opened = []

    def unavailable(items):
        opened.append(threading.get_ident())
        return [dict(key=item['key'], ok=False, code='avault_unavailable') for item in items]

    monkeypatch.setattr(system, '_unseal', unavailable)
    system.invalidate_remote_access_cache()
    service = AudioAsrService(config)
    if consumer == 'attachments':
        from modules.im.base import FileAttachment

        voice = FileAttachment(name='voice.ogg', mimetype='audio/ogg', local_path='voice.ogg')
        assert await service.transcribe_attachments([voice]) == []
    elif consumer == 'dictation':
        with pytest.raises(AudioAsrUnavailableError):
            await service.transcribe_voice_segment(None, dictation_id='test', sequence=0, overlap_ms=0,
                                                   final=True, finalize_only=True, receipts=[], before='', after='')
    elif consumer == 'realtime':
        with pytest.raises(ValueError, match='voice_unavailable'):
            await RealtimeSession(config, '')._connect()
    elif consumer == 'device':
        with pytest.raises(ValueError, match='voice_unavailable'):
            await cloud_audio(config, 'transcribe', '')
    elif consumer == 'status':
        from core.handlers.device_session import DeviceSessions

        # This test owns cold credential I/O, not kernel-peer verification.
        # Use the real managed status handler with an explicit identity double.
        peer = object()
        def verified(actual):
            assert actual is peer
            return object()
        controller = SimpleNamespace(config=config)
        controller.device_sessions = DeviceSessions(controller, SimpleNamespace(verify_peer=verified), None)
        request = SimpleNamespace(expired=False, caller_env={}, arguments={'action': 'status'})
        result = await handle_device_voice(controller, request, peer=peer)
        assert result['payload']['ok']
        assert result['payload']['execution_policy'] == 'device_voice_session_v1'
        assert result['payload']['asr_available'] is False
    else:
        with ui_server.app.test_request_context('/api/asr/transcribe', method='POST', json={'finalize_only': True}):
            response, status = await ui_asr_routes.asr_transcribe()
        assert status == 400 and b'asr_unavailable' in response.body
    assert opened and loop_thread not in opened


@pytest.fixture
def browser_owner(monkeypatch):
    from core import device_channel_release
    from storage.importer import ensure_sqlite_state
    from vibe import browser_channel_setting as setting

    ensure_sqlite_state()
    monkeypatch.setattr(device_channel_release, '_browser_account_generation', None)
    monkeypatch.setattr(setting, 'release_ready', lambda: True)
    return SimpleNamespace(can_change_owner_machine_settings=True, is_remote=False)


def test_browser_enable_pins_before_admission(paired, browser_owner, monkeypatch):
    from vibe import binding_admission, browser_channel_setting as setting

    expected = remote.device_binding(paired)
    seal(paired)
    system.invalidate_remote_access_cache()
    events = []
    unseal, admitted = system._unseal, binding_admission.admitted

    def opening(items):
        assert not config_file_locked()
        events.append('open')
        return unseal(items)

    @contextmanager
    def admission(operation):
        events.append(operation)
        with admitted(operation):
            system.invalidate_remote_access_cache()
            yield

    monkeypatch.setattr(system, '_unseal', opening)
    monkeypatch.setattr(binding_admission, 'admitted', admission)
    browser_owner.is_remote = True
    result = setting.save_choice(True, browser_owner, expected_binding=expected)
    assert result.enabled and result.transition.scope[1] == expected
    assert events == ['open', 'publication']


def test_browser_controller_reopens_cold_pairing(paired, browser_owner):
    from core import device_channel_release
    from vibe import browser_channel_setting as setting

    decision = setting.save_choice(True, browser_owner).transition
    device_channel_release.configure_browser_channel_at_startup()
    seal(paired)
    system.invalidate_remote_access_cache()
    assert device_channel_release.start_browser_controller().decision == decision


@pytest.mark.parametrize('reason', ['keychain_authorization_required', 'avault_unavailable', 'corrupt_envelope'])
def test_browser_custody_pauses_instead_of_config_repair(paired, browser_owner, monkeypatch, reason):
    from vibe import browser_channel_setting as setting

    decision = setting.save_choice(True, browser_owner).transition
    sealed = seal(paired)
    system.invalidate_remote_access_cache()
    monkeypatch.setattr(system, '_unseal', lambda items: [dict(key=i['key'], ok=False, code=reason) for i in items])
    with pytest.raises(setting.PairingUnavailable, match='paused'):
        setting._scope(sealed)
    choice = setting.read_settings()
    assert choice.enabled and choice.blocked == 'paused' and choice.transition == decision
    for is_remote in (False, True):
        browser_owner.is_remote = is_remote
        with pytest.raises(setting.PairingUnavailable, match='paused'):
            setting.save_choice(True, browser_owner, expected_binding=decision.scope[1])


def test_remote_damage_preserves_healthy_slack(paired, custody):
    paired.platforms.enabled = ['slack']
    paired.platforms.primary = 'slack'
    paired.save()
    store = custody[0]
    store.put_and_commit({SLACK: 'xoxb-fixture'})
    saved = seal(V2Config.load())
    cloud = saved.remote_access.vibe_cloud
    store.path(cloud.session_secret_ref, cloud.session_secret_generation).unlink()
    runtime = system.controller_config(saved)
    assert runtime.system_credentials.remote_access == 'needs_reentry'
    assert runtime.slack.bot_token == 'xoxb-fixture' and not saved.slack.bot_token
    assert 'slack' in runtime.enabled_platforms()


def test_publication_on_fresh_worker_clears_on_invalidation(paired, monkeypatch):
    config = seal(paired)
    cloud = config.remote_access.vibe_cloud
    prepared = {f.key: SimpleNamespace(generation=getattr(cloud, f.field + '_generation')) for f in system.REMOTE_FIELDS}
    pairing = {f.field: getattr(paired.remote_access.vibe_cloud, f.field) for f in system.REMOTE_FIELDS}
    monkeypatch.setattr(system, '_unseal', lambda items: [dict(key=i['key'], ok=False, code='avault_unavailable') for i in items])

    def publish():
        system.pin_pairing_publication(config, prepared, pairing)
        assert system.require_remote_access(config).session_secret == pairing['session_secret']
        system.invalidate_remote_access_cache()
        assert system.resolve_remote_access(config)[1].error == 'remote_access_outside_gui_session'

    with ThreadPoolExecutor(max_workers=1) as executor:
        executor.submit(publish).result()


def test_cold_certificate_poll_and_cli_writers(paired, monkeypatch):
    from vibe import authorization, cli, connection_settings, direct_certificates

    seal(paired)
    system.invalidate_remote_access_cache()
    assert direct_certificates.DirectCertificateClient().poll(allowed=False).status == 'disabled'
    seen = []

    def supersede(config, fields):
        assert config_file_locked()
        system.invalidate_remote_access_cache()
        assert system.require_remote_access(config).instance_secret == 'fixture-instance_secret'
        seen.extend(fields)

    monkeypatch.setattr(authorization, 'current_invocation_authority', lambda: None)
    monkeypatch.setattr(connection_settings.journal, 'legacy_supersede', supersede)
    monkeypatch.setattr(remote, 'status', lambda *a: {'ok': True})
    monkeypatch.setattr(remote, 'live_direct_status', lambda *a, **kw: {})
    for command in ('relay', 'off'):
        system.invalidate_remote_access_cache()
        assert cli.cmd_remote_direct(SimpleNamespace(direct_command=command, trial_state='off', json=True)) == 0
    assert seen == ['public_relay_trial', 'direct']


def test_schedule_rejects_warm_agent_success_when_direct_access_fails(paired, monkeypatch):
    saved = seal(paired)
    system.require_remote_access(saved)
    monkeypatch.setattr(api, 'macos_login_session_state', lambda: 'healthy')
    monkeypatch.setattr(supervisor, 'outside_desktop_session', lambda: False)

    def deny(key, envelope):
        raise api.AvaultAuthorizationRequiredError('fixture')

    monkeypatch.setattr(api, 'avault_system_unseal', deny)
    monkeypatch.setattr(supervisor.subprocess, 'Popen', lambda *a, **kw: pytest.fail('spawned despite refusal'))
    result = supervisor._schedule_restart_locked(delay_seconds=0, vibe_path=None, trigger='upgrade', scope='all',
                                                prepare_show_runtime=False, python_executable=None)
    assert result['ok'] is False and result['code'] == 'remote_access_credentials_locked'


def test_only_enabled_and_recoverable_session_faults_block_restart(paired, monkeypatch):
    saved = seal(paired)
    monkeypatch.setattr(api, 'macos_login_session_state', lambda: 'healthy')
    monkeypatch.setattr(supervisor, 'outside_desktop_session', lambda: False)
    monkeypatch.setattr(api, 'avault_system_unseal', lambda *a: (_ for _ in ()).throw(api.AvaultError('invalid envelope')))
    assert supervisor.remote_restart_refusal() is None
    saved.remote_access.vibe_cloud.enabled = False
    saved.save()
    monkeypatch.setattr(supervisor, 'outside_desktop_session', lambda: True)
    assert supervisor.remote_restart_refusal() is None


def test_upgrade_requires_live_service_proof_and_matching_generation(paired, monkeypatch):
    from vibe import internal_client

    seal(paired)
    identity = dict(macos_login_session_state='healthy', remote_restart_proof=True)
    monkeypatch.setattr(supervisor, '_job_generation', lambda *a: 'managed')
    monkeypatch.setattr(supervisor, 'get_running_vibe_path', lambda: 'launcher')
    monkeypatch.setattr(supervisor, 'is_desktop_managed_runtime', lambda: False)
    monkeypatch.setattr(api, 'macos_login_session_state', lambda: 'healthy')
    monkeypatch.setattr(supervisor, 'outside_desktop_session', lambda: True)
    monkeypatch.setattr(internal_client, 'health_identity_sync', lambda: identity)

    def proof(generation):
        with monkeypatch.context() as service:
            service.setattr(supervisor, 'outside_desktop_session', lambda: False)
            assert not supervisor.handover_ready('wrong')
            return supervisor.handover_ready(generation)

    monkeypatch.setattr(internal_client, 'restart_ready_sync', proof)
    assert supervisor.remote_restart_refusal()['ok'] is False
    assert supervisor.remote_upgrade_refusal('launcher') is None
    identity['remote_restart_proof'] = False
    assert supervisor.remote_upgrade_refusal('launcher')['ok'] is False
    identity['remote_restart_proof'] = True
    monkeypatch.setattr(internal_client, 'restart_ready_sync', lambda generation: False)
    assert supervisor.remote_upgrade_refusal('launcher')['ok'] is False


@pytest.mark.parametrize('racing', [False, True])
def test_config_restart_refusal_does_not_mark_restarting(custody, monkeypatch, racing):
    from vibe import runtime, ui_server

    refusal = {'ok': False, 'code': 'remote_access_credentials_locked'}
    states = iter([racing, False])
    monkeypatch.setattr(ui_server, '_restart_in_flight', lambda: next(states))
    monkeypatch.setattr(supervisor, 'mark_pending_restart', lambda **kw: {})
    monkeypatch.setattr(runtime, 'desktop_provenance_refusal', lambda **kw: None)
    monkeypatch.setattr(supervisor, 'schedule_restart', lambda **kw: refusal)
    monkeypatch.setattr(runtime, 'write_status', lambda *a: pytest.fail('false restarting state'))
    assert ui_server._schedule_service_restart_for_config_fallback() == refusal


def test_mixed_health_never_mislabels_slack(custody):
    summary = PlatformCredentialHealth(reentry=('slack',), remote_access='needs_mac_approval').summary()
    for health in (summary, system.remote_health(summary)):
        assert health['state'] == 'needs_mac_approval' and health['affected_platforms'] == []
        assert health['platform_state'] == 'needs_reentry' and health['platform_affected'] == ['slack']


@pytest.mark.parametrize('diagnostic,code', [
    (b'invalid or unauthenticated system credential envelope', 'corrupt_envelope'),
    (b'credential key does not match the envelope', 'key_mismatch'),
    (b'not a system credential envelope', 'invalid_domain'),
    (b'master key not found: The system cannot find the file specified. (os error 2)', 'envelope_missing'),
    (b'failed to stat master key: No such file or directory (os error 2)', 'envelope_missing'),
    (b'master key has invalid length', 'master_key_damaged'),
    (b'master key not found: Permission denied (os error 13)', 'avault_unavailable'),
    (b'unexpected diagnostic', 'avault_unavailable'),
])
def test_cli_unseal_classifies_only_known_damage(custody, monkeypatch, diagnostic, code):
    launch = SimpleNamespace(exec_path='fixture', exec_dir=paths.get_state_dir())
    monkeypatch.setattr(api, '_prepare_verified_avault_launch', lambda **kw: launch)
    monkeypatch.setattr(api, '_avault_args', lambda args: args)
    monkeypatch.setattr(api, '_avault_subprocess_env', lambda *a, **kw: {})
    monkeypatch.setattr(api.subprocess, 'run', lambda *a, **kw: SimpleNamespace(returncode=1, stderr=b'avault: ' + diagnostic + b'\n'))
    with pytest.raises(api.AvaultError) as exc:
        api._system_credential_command('unseal', SLACK, b'fixture')
    assert diagnostic.decode() not in str(exc.value)
    assert system._error_code(exc.value) == code
    assert system._state(code) == ('outside_gui_session' if code == 'avault_unavailable' else 'needs_reentry')


def test_windows_acl_error_alone_is_not_damage(tmp_path, monkeypatch):
    monkeypatch.setattr(api.platform, 'system', lambda: 'Windows')
    env = {'AVAULT_HOME': str(tmp_path)}
    message = b'avault: failed to read master key ACL'
    assert api._system_unseal_failure(message, env) == 'envelope_missing'
    (tmp_path / 'machine.key').touch()
    assert api._system_unseal_failure(message, env) is None


def test_cutover_rotation_never_downgrades(paired, monkeypatch):
    saved = seal(paired)
    before = paths.get_config_path().read_bytes()
    monkeypatch.setattr(system, 'REMOTE_ACCESS_SEALING_ENABLED', True)
    monkeypatch.setattr(system.SystemSecretStore, 'prepare_live', lambda *a: {})
    with pytest.raises(ValueError, match='stored credential'):
        remote.rotate_session_secret(saved)
    assert paths.get_config_path().read_bytes() == before
    assert system.require_remote_access(V2Config.load()).session_secret == 'fixture-session_secret'


@pytest.mark.parametrize('options', [{'fresh': True}, {'before_lock': nullcontext}])
def test_nested_lock_cannot_skip_admission(custody, options):
    with config_file_lock(), pytest.raises(RuntimeError), system.remote_config_lock(**options):
        pytest.fail('entered without requested admission')


@pytest.mark.parametrize('state,expected', [('needs_mac_approval', 'KEYCHAIN'), ('needs_reentry', 'CUSTODY')])
def test_mail_custody_races_are_not_unpairing(paired, monkeypatch, state, expected):
    from core import mail_exchange as mail

    status = system.RemoteAccessCredentialStatus(state)
    exchange = SimpleNamespace(engine=SimpleNamespace(connect=nullcontext), stop=SimpleNamespace(is_set=lambda: False),
                               requires_lease=False)
    monkeypatch.setattr(mail, 'letters_released', lambda conn: True)
    monkeypatch.setattr(mail, 'reset_in_progress', lambda: False)
    monkeypatch.setattr(mail, 'pairing_epoch', lambda cfg: 'epoch')

    def changed(config):
        raise system.RemoteCredentialUnavailable(status.error)

    monkeypatch.setattr(mail, 'device_binding', changed)
    with pytest.raises(mail._Pause) as exc:
        mail._Round(exchange)
    assert exc.value.state is getattr(mail.State, expected)
    check = SimpleNamespace(exchange=exchange, config=paired, engine=exchange.engine, relay=SimpleNamespace(deadline=None),
                            scope=SimpleNamespace(device_binding='binding', pairing_epoch='epoch'))
    monkeypatch.setattr(mail, 'pairing_retired', lambda *a, **kw: False)
    monkeypatch.setattr(mail, 'resolve_remote_access', lambda cfg: (None, status))
    with pytest.raises(mail._Pause) as exc:
        mail._Round.check(check)
    assert exc.value.state is getattr(mail.State, expected)


@pytest.mark.asyncio
async def test_controller_sweeps_only_approval_after_invalidating_cache(custody, monkeypatch):
    from core.controller import Controller
    from vibe import avault_authorization

    events = []

    async def reconcile():
        events.append('recover')

    monkeypatch.setattr(avault_authorization, 'authorization_required', lambda: False)
    monkeypatch.setattr(system, 'invalidate_remote_access_cache', lambda: events.append('invalidate'))
    for state in ('outside_gui_session', 'needs_reentry', 'needs_mac_approval'):
        health = PlatformCredentialHealth(outside_gui_session=('slack',), remote_access=state)
        controller = SimpleNamespace(config=SimpleNamespace(system_credentials=health), reconcile_platforms=reconcile)
        await Controller._recover_platform_credentials(controller)
    assert events == ['invalidate', 'recover']


@pytest.mark.parametrize('error', [ValueError, PermissionError])
def test_health_survives_bad_config(custody, monkeypatch, error):
    def fail(**kw):
        raise error()

    monkeypatch.setattr(V2Config, 'read_network', fail)
    assert system.remote_health({'state': 'needs_reentry', 'affected_platforms': ['slack']})['affected_platforms'] == ['slack']


def test_custody_precedes_outer_locks(paired, monkeypatch):
    from vibe import connection_runtime, personal_claims, ui_server
    from vibe.personal_claim_client import ClaimError

    seal(paired)
    events = []
    original = system._unseal

    def unseal(items):
        assert not CONFIG_LOCK._is_owned()
        events.append('open')
        return original(items)

    @contextmanager
    def admission(*args):
        events.append('lock')
        yield

    monkeypatch.setattr(system, '_unseal', unseal)
    monkeypatch.setattr(binding_reset.gate, 'admitted', admission)
    monkeypatch.setattr(binding_reset, '_damaged_candidate', lambda: (None, 'preview'))
    assert binding_reset.damaged_snapshot() == 'preview'
    assert events == ['open', 'lock']
    events.clear()
    monkeypatch.setattr(personal_claims, 'admitted', admission)
    with pytest.raises(ClaimError):
        personal_claims.RebindClaims().reset_request('missing', 'origin', 'browser', action='unbind')
    assert events == ['open', 'lock']
    events.clear()
    system.invalidate_remote_access_cache()
    with connection_runtime._connection_transaction(admission):
        assert config_file_locked()
    assert events == ['open', 'lock']
    prepare = system.SystemSecretStore.prepare_live

    def unlocked(store, updates):
        assert not CONFIG_LOCK._is_owned()
        if updates:
            events.append('prepare')
        return prepare(store, updates)

    monkeypatch.setattr(system.SystemSecretStore, 'prepare_live', unlocked)
    system.invalidate_remote_access_cache()
    ui_server._save_config_and_runtime_decisions({'remote_access': {'vibe_cloud': {'enabled': False}}})
    assert 'prepare' in events


def test_locked_reset_repair_surfaces_custody(paired, monkeypatch):
    monkeypatch.setattr(binding_reset, '_read', lambda: dict(schema=1, phase='retire', source='source'))
    monkeypatch.setattr(binding_reset, 'resolve_remote_access', lambda cfg: (None, system.RemoteAccessCredentialStatus('needs_mac_approval')))
    assert binding_reset._repair_reason(paired) == 'remote_access_credentials_locked'


@pytest.mark.parametrize('absent', [False, True])
def test_predecessor_health_warns_without_opening_generation(custody, monkeypatch, absent):
    from storage import db, device_legacy_provider as provider, mobile_store

    registry = SimpleNamespace(exec_driver_sql=lambda query: None)
    monkeypatch.setattr(db, 'get_cached_sqlite_engine', lambda: SimpleNamespace(connect=lambda: nullcontext(registry)))
    monkeypatch.setattr(provider, 'serving_resolver', lambda: lambda reg: pytest.fail('not a serving generation'))
    monkeypatch.setattr(provider, 'serving_layout', lambda reg: 'predecessor')
    monkeypatch.setattr(provider, 'predecessor_health_absent', lambda reg: absent)
    assert mobile_store.has_synced_health_data() is not absent


def test_startup_ignores_inconclusive_probe_and_boolean_timestamp(custody, monkeypatch):
    import json
    from vibe import macos_session_diagnostics

    monkeypatch.setattr(system, 'sys', SimpleNamespace(platform='darwin'))
    monkeypatch.setattr(api, 'macos_login_session_state', lambda: 'healthy')
    marker = system._headless_path()
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text('{"gui_since":true}')
    monkeypatch.setattr(macos_session_diagnostics, 'read_console_user', lambda: ('desktop', None))
    system.record_remote_startup(serving=True)
    since = json.loads(marker.read_text())['gui_since']
    assert type(since) in (int, float) and since > 1
    monkeypatch.setattr(macos_session_diagnostics, 'read_console_user', lambda: (None, 'transient'))
    system.record_remote_startup(serving=True)
    assert json.loads(marker.read_text())['gui_since'] == since


def test_custom_config_cache_is_separate(paired, tmp_path, monkeypatch):
    saved = seal(paired)
    system.require_remote_access(saved)
    other = tmp_path / 'other.json'
    other.write_bytes(paths.get_config_path().read_bytes())
    monkeypatch.setattr(system, '_unseal', lambda items: [dict(key=i['key'], ok=False, code='invalid_domain') for i in items])
    with system.remote_config_lock(other):
        assert system.resolve_remote_access(saved)[1].state == 'needs_reentry'
    assert system.require_remote_access(saved).instance_secret == 'fixture-instance_secret'


def test_remote_migration_failure_does_not_stop_slack(paired, monkeypatch):
    from vibe import runtime

    paired.slack.bot_token = 'xoxb-fixture'
    paired.save()
    monkeypatch.setattr(runtime, 'service_credential_migration_ready', lambda: True)
    monkeypatch.setattr(system, '_automatic_sealing_allowed', lambda: True)
    monkeypatch.setattr(system, '_migration_preflight', lambda: True)
    monkeypatch.setattr(system, 'REMOTE_ACCESS_SEALING_ENABLED', True)
    original = system.SystemSecretStore.put_and_commit
    attempts = []

    def commit(store, values, **kw):
        attempts.append(set(values))
        if len(values) == 3:
            raise OSError('transient')
        return original(store, values, **kw)

    monkeypatch.setattr(system.SystemSecretStore, 'put_and_commit', commit)
    assert system.maintain_config_credentials()
    assert attempts[0] == {item.key for item in system.REMOTE_FIELDS}
    assert V2Config.load().slack.bot_token_ref == SLACK


def test_nested_remote_config_lock_rejects_unpinned_expected(paired):
    session_key = next(i.key for i in system.REMOTE_FIELDS if i.field == 'session_secret')
    saved = seal(paired)
    live = V2Config.load()
    with system.remote_config_lock():
        with system.remote_config_lock(expected=live):
            pass
    # Mutate on-disk sealed generation so `saved` is no longer pinned by a plain outer lock.
    system.SystemSecretStore(allow_remote_access_sealing=True).put_and_commit(
        {session_key: 'rotated-session-secret'}
    )
    system.invalidate_remote_access_cache()
    with system.remote_config_lock():
        with pytest.raises(RuntimeError, match='unpinned expected'):
            with system.remote_config_lock(expected=saved):
                pass


@pytest.mark.parametrize('to_plaintext', [False, True])
def test_mail_round_commit_classifies_sealed_session_rotation_as_unpaired(
    paired, tmp_path, monkeypatch, to_plaintext
):
    from core import mail_exchange
    from storage.db import create_sqlite_engine

    saved = seal(paired)
    engine = create_sqlite_engine(tmp_path / 'mail.sqlite')
    exchange = SimpleNamespace(
        engine=engine,
        stop=SimpleNamespace(is_set=lambda: False),
        requires_lease=False,
        limits=SimpleNamespace(),
    )
    monkeypatch.setattr(mail_exchange, 'letters_released', lambda _conn: True)
    monkeypatch.setattr(mail_exchange, 'open_generation', lambda _conn: 'gen-1')
    monkeypatch.setattr(mail_exchange, 'pairing_retired', lambda _conn, **_kw: False)
    monkeypatch.setattr(mail_exchange, 'reset_in_progress', lambda: False)
    monkeypatch.setattr(mail_exchange, 'PeerMailStore',
                        lambda store, binding, label: SimpleNamespace(store=store, binding=binding, local_label=label))
    monkeypatch.setattr(mail_exchange, 'MailStore', lambda *_a, **_kw: SimpleNamespace())
    monkeypatch.setattr(mail_exchange._Marker, 'read', staticmethod(lambda *_a, **_kw: (None, False)))
    monkeypatch.setattr(mail_exchange, 'Relay', lambda *_a, **_kw: SimpleNamespace(deadline=None))

    round_ = mail_exchange._Round(exchange)
    assert round_._session_secret == 'fixture-session_secret'

    # Rotate session_secret either to a new sealed generation or to plaintext (unlinking old envelope).
    session_key = next(i.key for i in system.REMOTE_FIELDS if i.field == 'session_secret')
    if to_plaintext:
        base = V2Config.load()
        updated = V2Config.load()
        updated.remote_access.vibe_cloud.session_secret = 'plain-rotated-secret'
        updated.remote_access.vibe_cloud.session_secret_ref = None
        updated.remote_access.vibe_cloud.session_secret_generation = None
        with system.SystemSecretStore().publishing(base, updated, {session_key: None}):
            updated.save()
    else:
        system.SystemSecretStore(allow_remote_access_sealing=True).put_and_commit(
            {session_key: 'sealed-rotated-secret'}
        )
    system.invalidate_remote_access_cache()

    with pytest.raises(mail_exchange._Pause) as exc_info:
        round_.commit(lambda: pytest.fail('must not commit after rotation'))
    assert exc_info.value.state is mail_exchange.State.UNPAIRED


def test_binding_reset_and_browser_operation_writer_pin_before_outer_locks(paired, monkeypatch):
    from core import device_channel_release
    from storage import device_channel_registry
    from vibe import binding_admission as gate, binding_reset

    seal(paired)
    system.invalidate_remote_access_cache()

    order = []
    real_open = system._open_remote
    real_admitted = gate.admitted

    def spy_open(cloud, key, **kw):
        order.append('open')
        return real_open(cloud, key, **kw)

    @contextmanager
    def spy_admitted(kind):
        order.append(f'admitted:{kind}')
        with real_admitted(kind):
            yield

    monkeypatch.setattr(system, '_open_remote', spy_open)
    monkeypatch.setattr(gate, 'admitted', spy_admitted)
    monkeypatch.setattr(binding_reset, '_unbind_candidate', lambda _cfg: {'ok': True})
    monkeypatch.setattr(gate, 'check_rename_admission', lambda: None)

    assert binding_reset.unbind_snapshot() == {'ok': True}
    assert order.index('open') < order.index('admitted:reset')

    # browser_operation_writer(account=True) must pin cold custody before settings_writer().
    system.invalidate_remote_access_cache()
    writer_order = []

    def spy_open_writer(cloud, key, **kw):
        writer_order.append('open')
        return real_open(cloud, key, **kw)

    @contextmanager
    def spy_settings_writer():
        writer_order.append('settings_writer')
        yield SimpleNamespace()

    monkeypatch.setattr(system, '_open_remote', spy_open_writer)
    monkeypatch.setattr(device_channel_registry, 'settings_writer', spy_settings_writer)
    monkeypatch.setattr(device_channel_release, 'check_browser_writer', lambda _db, _dec, **_kw: writer_order.append('check'))

    with device_channel_release.browser_operation_writer(decision='d', scope='s', account=True):
        pass
    assert writer_order == ['open', 'settings_writer', 'check']


def test_mail_registration_known_stays_passive_on_sealed_config(paired, monkeypatch):
    import json
    from core import mail_exchange_work

    saved = seal(paired)
    system.invalidate_remote_access_cache()
    monkeypatch.setattr(system, '_open_remote', lambda *_a, **_kw: pytest.fail('passive read must not contact custody'))

    cloud = saved.remote_access.vibe_cloud
    tag = mail_exchange_work.binding_tag(cloud.backend_url.rstrip('/'), cloud.instance_id)
    marker = json.dumps({'withdraw': True, 'deleting': False, 'registered_label': 'alice', 'binding': tag})
    conn = SimpleNamespace(scalar=lambda _stmt: marker)
    with config_file_lock():
        assert mail_exchange_work.registration_known(conn, saved, 'alice') is True


def test_health_owner_checks_preserve_queued_cleanup_when_custody_unavailable(paired, monkeypatch):
    import time
    from sqlalchemy import select
    from storage import device_health_owner_checks as checks_mod
    from storage.db import get_cached_sqlite_engine
    from storage.importer import ensure_sqlite_state
    from storage.models import device_health_links as links, device_health_owner_checks as checks
    from vibe.account_session_revoke import pairing_epoch

    saved = seal(paired)
    ensure_sqlite_state()
    now = int(time.time())
    binding = remote.device_binding(saved)
    epoch = pairing_epoch(saved)
    engine = get_cached_sqlite_engine()
    with engine.begin() as conn:
        conn.execute(links.insert().values(
            mobile_id='mob-1', binding=binding, subject='owner', device_id='dev-1',
            linked_at=now - 60, code_hash=None, cleanup_pending=None,
        ))
        checks_mod.queue(conn, binding=binding, epoch=epoch, subject='owner', device='dev-1',
                         email='owner@example.com', now=now - 5)

    # Custody unavailable before lock: must retain queued row for retry.
    system.invalidate_remote_access_cache()
    with monkeypatch.context() as patch:
        patch.setattr(system, '_unseal', lambda items: [
            dict(key=i['key'], ok=False, code='keychain_authorization_required') for i in items
        ])
        assert checks_mod.run_once(V2Config.load) is False
    with engine.connect() as conn:
        row = conn.execute(select(checks).where(checks.c.mobile_id == 'mob-1')).mappings().first()
        assert row is not None and row['next_at'] > now

    # Custody fails mid-flight (after live permissions check, before config lock): must still retain row.
    with engine.begin() as conn:
        conn.execute(checks.update().where(checks.c.mobile_id == 'mob-1').values(next_at=now - 5))
    system.invalidate_remote_access_cache()
    from vibe import permissions

    with monkeypatch.context() as patch:
        def fail_after_live(_cfg):
            system.invalidate_remote_access_cache()
            patch.setattr(system, '_unseal', lambda items: [
                dict(key=i['key'], ok=False, code='outside_gui_session') for i in items
            ])
            return SimpleNamespace(
                source='live',
                projection={'instance': {'id': saved.remote_access.vibe_cloud.instance_id},
                            'access': {'owner': {'user_id': 'owner', 'email': 'owner@example.com'}}},
            )

        patch.setattr(permissions, 'get_current_permissions', fail_after_live)
        assert checks_mod.run_once(V2Config.load) is False
    with engine.connect() as conn:
        assert conn.execute(select(checks).where(checks.c.mobile_id == 'mob-1')).first() is not None


def test_account_signout_worker_preserves_jobs_when_custody_unavailable_and_recovers(paired, monkeypatch):
    import time
    from sqlalchemy import select
    from storage.db import get_cached_sqlite_engine
    from storage.importer import ensure_sqlite_state
    from storage.models import remote_account_refs as refs, remote_account_revocations as jobs
    from vibe import account_signout_worker as worker
    from vibe.account_session_revoke import pairing_epoch

    saved = seal(paired)
    ensure_sqlite_state()
    now = int(time.time())
    binding = remote.device_binding(saved)
    epoch = pairing_epoch(saved)
    engine = get_cached_sqlite_engine()
    with engine.begin() as conn:
        conn.execute(refs.insert().values(
            sid='sid-1', epoch=epoch, cookie_binding=binding,
            digest='dig-1', reference='asr1_' + 'a' * 43,
            status='pending', expires_at=now + 3600,
        ))
        conn.execute(jobs.insert().values(
            digest='dig-1', epoch=epoch, reference='asr1_' + 'a' * 43,
            status='pending', attempts=0, answers=0,
            created_at=now - 10, next_at=now - 5,
        ))

    hint = worker._BindingHint()
    system.invalidate_remote_access_cache()
    with monkeypatch.context() as patch:
        patch.setattr(system, '_unseal', lambda items: [
            dict(key=i['key'], ok=False, code='keychain_authorization_required') for i in items
        ])
        assert hint.current() is None
        assert worker.run_once(V2Config.load, hint=hint) is False
    with engine.connect() as conn:
        job = conn.execute(select(jobs).where(jobs.c.digest == 'dig-1')).mappings().first()
        ref = conn.execute(select(refs).where(refs.c.sid == 'sid-1')).mappings().first()
        assert job is not None and job['status'] == 'pending' and job['reason'] is None
        assert ref is not None and ref['status'] == 'pending'

    # Once custody recovers without config.json bytes changing, hint re-evaluates and drains.
    system.invalidate_remote_access_cache()
    hint.verify_at = 0
    recovered = hint.current()
    assert recovered is not None and recovered[0] == epoch and recovered[1] == binding and recovered[2] is True

    # binding_health._set() must also ignore None == None when custody is unavailable.
    from vibe import binding_health
    import json
    binding_health._path().parent.mkdir(parents=True, exist_ok=True)
    binding_health._path().write_text(json.dumps({'epoch': epoch, 'since': float(now - 5)}), encoding='utf-8')
    system.invalidate_remote_access_cache()
    with monkeypatch.context() as patch:
        patch.setattr(system, '_unseal', lambda items: [
            dict(key=i['key'], ok=False, code='outside_gui_session') for i in items
        ])
        binding_health._set(saved, rejected=False)
    assert binding_health._path().exists()


def test_credential_health_stays_within_three_state_contract_for_shipped_ui(paired, monkeypatch):
    # Shipped vaultApi.ts rejects state values outside ok | needs_mac_approval | needs_reentry.
    valid_legacy = {'ok', 'needs_mac_approval', 'needs_reentry'}
    for health_obj in (
        PlatformCredentialHealth(outside_gui_session=('discord',)),
        PlatformCredentialHealth(outside_gui_session=('discord',), reentry=('slack',)),
        PlatformCredentialHealth(outside_gui_session=('discord',), remote_access='outside_gui_session'),
        PlatformCredentialHealth(reentry=('slack',), remote_access='outside_gui_session'),
        PlatformCredentialHealth(remote_access='outside_gui_session'),
        PlatformCredentialHealth(outside_gui_session=('discord',), remote_access='needs_mac_approval'),
    ):
        summary = health_obj.summary()
        assert summary['state'] in valid_legacy
        combined = system.remote_health(summary)
        assert combined['state'] in valid_legacy

    # IM outside_gui_session stays visible as paused on shipped 3-state UI while exposing structured state.
    im_only = PlatformCredentialHealth(outside_gui_session=('discord',)).summary()
    assert im_only['state'] == 'needs_reentry' and im_only['affected_platforms'] == ['discord']
    assert im_only['outside_gui_session'] == ['discord']
    assert im_only['platform_state'] == 'outside_gui_session' and im_only['platform_affected'] == ['discord']
    merged = system.remote_health(im_only)
    assert merged['state'] == 'needs_reentry' and merged['affected_platforms'] == ['discord']
    assert merged['platform_state'] == 'outside_gui_session' and merged['platform_affected'] == ['discord']

    # Remote-only outside_gui_session with a reentry IM platform preserves Slack's pause notice.
    mixed = PlatformCredentialHealth(reentry=('slack',), remote_access='outside_gui_session').summary()
    assert mixed['state'] == 'needs_reentry' and mixed['affected_platforms'] == ['slack']
    assert mixed['remote_access'] == 'outside_gui_session'
    assert system.remote_health(mixed)['affected_platforms'] == ['slack']

    # Remote-only outside_gui_session without IM issues stays valid 'ok' at top level with remote_access preserved.
    seal(paired)
    monkeypatch.setattr(system, '_unseal', lambda items: [
        dict(key=i['key'], ok=False, code='outside_gui_session') for i in items
    ])
    system.invalidate_remote_access_cache()
    remote_only = system.remote_health({'state': 'ok', 'affected_platforms': []})
    assert remote_only['state'] == 'ok' and remote_only['affected_platforms'] == []
    assert remote_only['remote_access'] == 'outside_gui_session'


def test_device_proofs_resolve_sealed_secret_before_writer_and_fail_closed_when_locked(paired, monkeypatch):
    from storage import device_proofs

    paired.remote_access.vibe_cloud.instance_kind = 'personal'
    paired.save()
    plain_secret = paired.remote_access.vibe_cloud.session_secret
    cookie = 'a' * 43
    expected_target = device_proofs.logout_target(paired, cookie)
    assert expected_target is not None

    seal(paired)
    sealed = V2Config.load(recover=False)
    assert sealed.remote_access.vibe_cloud.session_secret == ''
    assert device_proofs.logout_target(sealed, cookie) == expected_target

    # observe() must resolve sealed session_secret BEFORE acquiring the SQLite writer lock.
    seen_secret = []

    @contextmanager
    def fake_writer():
        yield object()

    def fake_observe(conn, cloud, identity, value, headers, callback, started):
        seen_secret.append(cloud.session_secret)
        return None

    with monkeypatch.context() as patch:
        patch.setattr(device_proofs, 'try_admitted_sqlite_writer', fake_writer)
        patch.setattr(device_proofs, '_observe', fake_observe)
        device_proofs.observe(
            sealed.remote_access.vibe_cloud, {'_device_binding': 'b', 'sub': 'u', 'browser_session_id': 's', 'exp': 9999999999},
            cookie, {}, callback=True, started=1,
        )
    assert seen_secret == [plain_secret]

    # When custody is locked, both logout_target and observe fail closed without touching SQLite.
    system.invalidate_remote_access_cache()
    with monkeypatch.context() as patch:
        patch.setattr(system, '_unseal', lambda items: [
            dict(key=i['key'], ok=False, code='keychain_authorization_required') for i in items
        ])
        patch.setattr(device_proofs, 'try_admitted_sqlite_writer',
                      lambda: (_ for _ in ()).throw(AssertionError('must not acquire SQLite writer when locked')))
        assert device_proofs.logout_target(sealed, cookie) is None
        assert device_proofs.observe(
            sealed.remote_access.vibe_cloud, {'_device_binding': 'b', 'sub': 'u', 'browser_session_id': 's', 'exp': 9999999999},
            cookie, {}, callback=True, started=1,
        ) is None


def test_mailboxes_and_friends_pin_custody_before_locks_and_report_later_when_locked(paired, monkeypatch):
    from core.mail import MailError, MailStore
    from storage.db import get_cached_sqlite_engine
    from vibe import mail_friends, mailboxes
    from vibe.authorization import AuthorizationContext

    owner_ctx = AuthorizationContext(instance_role='owner')

    seal(paired)
    engine = get_cached_sqlite_engine()
    observed_lock_state = []
    real_unseal = system._unseal

    def checked_unseal(items):
        observed_lock_state.append(config_file_locked())
        return real_unseal(items)

    system.invalidate_remote_access_cache()
    with monkeypatch.context() as patch:
        patch.setattr(system, '_unseal', checked_unseal)
        patch.setattr(mailboxes, 'letters_released', lambda conn: True)
        patch.setattr(mail_friends, 'pairing_retired', lambda *a, **kw: False)
        with mailboxes.owner_access(engine, AuthorizationContext(), write=False, history=False) as (conn, cfg):
            book = mail_friends._book(conn, MailStore(engine, cfg), cfg)
            assert book is not None
    assert observed_lock_state and all(locked is False for locked in observed_lock_state)

    # Locked custody must report transient "later" instead of "not_paired".
    system.invalidate_remote_access_cache()
    with monkeypatch.context() as patch:
        patch.setattr(system, '_unseal', lambda items: [
            dict(key=i['key'], ok=False, code='keychain_authorization_required') for i in items
        ])
        patch.setattr(mailboxes, 'letters_released', lambda conn: True)
        with pytest.raises(MailError) as exc:
            with mailboxes.owner_access(engine, AuthorizationContext(), write=False, history=False) as (conn, cfg):
                mail_friends._book(conn, MailStore(engine, cfg), cfg)
        assert exc.value.code == 'later'
        assert mailboxes.request_mailbox(lambda: engine, owner_ctx, 'list', {}) == (
            {'available': False, 'reason': 'later', 'avibe': None, 'bots': []},
            200,
        )


def test_remote_access_logout_reports_503_and_clears_cookies_when_custody_locked(paired, monkeypatch):
    from storage import device_proofs
    from tests.ui_server_test_helpers import csrf_headers
    from vibe import remote_access, ui_server

    paired.remote_access.vibe_cloud.instance_kind = 'personal'
    paired.save()
    base_url = paired.remote_access.vibe_cloud.public_url
    host = base_url.split('://', 1)[1].split('/', 1)[0]
    seal(paired)
    system.invalidate_remote_access_cache()

    client = ui_server.app.test_client()
    headers = csrf_headers(client, base_url)
    client.set_cookie(remote_access.SESSION_COOKIE_NAME, 'opaque-session-token', domain=host)
    client.set_cookie(device_proofs.COOKIE, 'a' * 43, domain=host)
    with monkeypatch.context() as patch:
        patch.setattr(system, '_unseal', lambda items: [
            dict(key=i['key'], ok=False, code='keychain_authorization_required') for i in items
        ])
        response = client.post('/auth/logout', base_url=base_url, json={}, headers=headers)
    assert response.status_code == 503
    assert response.get_json() == {'ok': False, 'error': 'remote_logout_unavailable'}
    set_cookies = '\n'.join(response.headers.getlist('Set-Cookie'))
    assert f'{remote_access.SESSION_COOKIE_NAME}=' in set_cookies
    assert f'{device_proofs.COOKIE}=' in set_cookies

    # With no cookies presented, locked custody still answers 200 (nothing to revoke).
    empty_client = ui_server.app.test_client()
    empty_headers = csrf_headers(empty_client, base_url)
    with monkeypatch.context() as patch:
        patch.setattr(system, '_unseal', lambda items: [
            dict(key=i['key'], ok=False, code='keychain_authorization_required') for i in items
        ])
        empty_resp = empty_client.post('/auth/logout', base_url=base_url, json={}, headers=empty_headers)
    assert empty_resp.status_code == 200
    assert empty_resp.get_json() == {'ok': True}

    # With X-Avibe-Device-Proof: keep (#6412), a presented session cookie still reports 503
    # while preserving the proof cookie; a proof cookie alone has nothing to revoke -> 200.
    keep_headers = {**csrf_headers(client, base_url), 'X-Avibe-Device-Proof': 'keep'}
    client.set_cookie(remote_access.SESSION_COOKIE_NAME, 'opaque-session-token', domain=host)
    client.set_cookie(device_proofs.COOKIE, 'a' * 43, domain=host)
    with monkeypatch.context() as patch:
        patch.setattr(system, '_unseal', lambda items: [
            dict(key=i['key'], ok=False, code='keychain_authorization_required') for i in items
        ])
        keep_resp = client.post('/auth/logout', base_url=base_url, json={}, headers=keep_headers)
    assert keep_resp.status_code == 503
    keep_set_cookies = '\n'.join(keep_resp.headers.getlist('Set-Cookie'))
    assert f'{remote_access.SESSION_COOKIE_NAME}=' in keep_set_cookies
    assert f'{device_proofs.COOKIE}=' not in keep_set_cookies

    proof_only_client = ui_server.app.test_client()
    proof_only_headers = {**csrf_headers(proof_only_client, base_url), 'X-Avibe-Device-Proof': 'keep'}
    proof_only_client.set_cookie(device_proofs.COOKIE, 'a' * 43, domain=host)
    with monkeypatch.context() as patch:
        patch.setattr(system, '_unseal', lambda items: [
            dict(key=i['key'], ok=False, code='keychain_authorization_required') for i in items
        ])
        proof_only_resp = proof_only_client.post('/auth/logout', base_url=base_url, json={}, headers=proof_only_headers)
    assert proof_only_resp.status_code == 200
    assert f'{device_proofs.COOKIE}=' not in '\n'.join(proof_only_resp.headers.getlist('Set-Cookie'))


@pytest.mark.parametrize('broken_text', ['', '[]', '{"mode": "self_host"'])
def test_restart_allows_broken_config_while_sealing_is_default_off(tmp_path, monkeypatch, broken_text):
    from vibe import restart_supervisor as rs

    monkeypatch.setenv('AVIBE_HOME', str(tmp_path / 'home'))
    paths.ensure_data_dirs()
    paths.get_config_path().write_text(broken_text, encoding='utf-8')
    assert system.REMOTE_ACCESS_SEALING_ENABLED is False
    assert rs.remote_restart_refusal() is None
    with monkeypatch.context() as patch:
        patch.setattr(system, 'REMOTE_ACCESS_SEALING_ENABLED', True)
        refusal = rs.remote_restart_refusal()
    assert refusal is not None and refusal['reason'] == 'remote_access_config_unavailable'


@pytest.mark.parametrize('patch_fn', [
    lambda d: d.setdefault('ui', {}).__setitem__('setup_port', 'abc'),
    lambda d: d.setdefault('platforms', {}).__setitem__('enabled', ['slack', 'unknown_platform']),
])
def test_restart_allows_one_bad_section_while_sealing_is_default_off(tmp_path, monkeypatch, patch_fn):
    import json
    from core.services.settings import load_config_or_default
    from vibe import restart_supervisor as rs

    monkeypatch.setenv('AVIBE_HOME', str(tmp_path / 'home'))
    paths.ensure_data_dirs()
    load_config_or_default().save()
    cfg_path = paths.get_config_path()
    payload = json.loads(cfg_path.read_text(encoding='utf-8'))
    patch_fn(payload)
    cfg_path.write_text(json.dumps(payload), encoding='utf-8')
    assert system.REMOTE_ACCESS_SEALING_ENABLED is False
    assert rs.remote_restart_refusal() is None
    with monkeypatch.context() as patch:
        patch.setattr(system, 'REMOTE_ACCESS_SEALING_ENABLED', True)
        refusal = rs.remote_restart_refusal()
    assert refusal is not None and refusal['reason'] == 'remote_access_config_unavailable'
