"""Remote credentials share the system store, not the User Vault.

Older fixtures exercise reference shape but never use a sealed pairing. These
contracts catch storage-dependent identities, IPC in a publication, denial
misclassified as damage, lost startup intent, and shutdown without a proof.
"""
from contextlib import contextmanager
from types import SimpleNamespace
import threading

import httpx
import pytest

from config import paths
from config.v2_config import V2Config, config_file_locked
from storage import web_push_cutover
from tests.test_system_secrets import custody  # noqa: F401
from vibe import api, binding_reset, connection_settings, mail_identity, personal_claims, remote_access as remote
from vibe import restart_supervisor as supervisor, system_secrets as system
from vibe.account_session_revoke import pairing_epoch
from vibe.network_position import binding_state, BindingState
from vibe.personal_claim_client import ClaimError


@pytest.fixture
def paired(custody, monkeypatch):
    config = V2Config.load()
    cloud = config.remote_access.vibe_cloud
    cloud.enabled = True
    cloud.backend_url = 'https://avibe.bot'
    cloud.public_url = 'https://computer.avibe.bot'
    cloud.instance_id = 'inst_1234'
    cloud.instance_kind = 'personal'
    for item in system.REMOTE_FIELDS:
        setattr(cloud, item.field, 'fixture-' + item.field)
    config.save()
    original = system._unseal

    def guarded(items, **kwargs):
        assert not config_file_locked()
        return original(items, **kwargs)

    monkeypatch.setattr(system, '_unseal', guarded)
    return config


def seal(config):
    store = system.SystemSecretStore(allow_remote_access_sealing=True)
    store.put_and_commit({item.key: getattr(item.owner(config), item.field) for item in system.REMOTE_FIELDS})
    return V2Config.load()


NAME = 'fixture-instance_secret'
PROOF = 'fixture-renewed-device'
DOCUMENT = system.json.dumps({'v': 1, 'name': NAME, 'proof': PROOF})


def publish(value=DOCUMENT):
    system.SystemSecretStore(allow_remote_access_sealing=True).put_and_commit(
        {'sys.remote.vibe_cloud.default.instance_secret': value})
    return V2Config.load()


def identities(config):
    cloud = config.remote_access.vibe_cloud
    identity = remote._pairing_identity_from_cloud(cloud)
    return (pairing_epoch(config), remote.device_binding(config), web_push_cutover._generation(config),
            connection_settings.relay_pairing(config), binding_reset._stamp(cloud), personal_claims._binding_stamp(identity),
            mail_identity._scope(config), cloud.runtime_credentials(), remote._runtime_signature(config, 'fixture'))


def test_passive_load_and_all_identity_consumers(paired, custody, monkeypatch):
    _, calls = custody
    store = system.SystemSecretStore(allow_remote_access_sealing=False)
    original = identities(paired)
    assert not store.prepare_live({item.key: 'fixture' for item in system.REMOTE_FIELDS})
    sealed = seal(paired)
    calls.clear()  # Sealing verifies each value once.
    snapshot = V2Config.read_network()
    for cfg in (sealed, snapshot):
        cloud = cfg.remote_access.vibe_cloud
        assert cloud.has_sealed_credentials() and cloud.has_any_credential() and cloud.is_runtime_paired()
        assert not cloud.instance_secret and binding_state(cfg) is BindingState.BOUND
    assert not calls
    assert snapshot.remote_access.vibe_cloud.runtime_credentials() == original[-2]
    assert identities(sealed) == original
    assert calls == [[field.key] for field in system.REMOTE_FIELDS]
    runtime, status = system.resolve_remote_access(sealed)
    assert not status.error and not status.since
    with pytest.raises(ValueError):
        runtime.persisted_fields()
    assert not sealed.remote_access.vibe_cloud.session_secret
    system.invalidate_remote_access_cache()
    held = []
    original_unseal = system._unseal

    @contextmanager
    def registration():
        held.append(True)
        try:
            yield
        finally:
            held.pop()

    def unlocked(items):
        assert not held
        return original_unseal(items)

    monkeypatch.setattr(system, '_unseal', unlocked)
    monkeypatch.setattr(mail_identity, '_registration_lock', registration)
    monkeypatch.setattr(mail_identity, '_pairing_retired', lambda **kw: False)
    with mail_identity._locked_state(paired, writing=True) as (scope, _, _):
        assert held and scope == original[-3]
    assert len(calls) == 2 * len(system.REMOTE_FIELDS)


def test_writer_retries_publication_race(paired, monkeypatch):
    seal(paired)
    unseal = system._unseal
    rotated = False

    def race(items):
        nonlocal rotated
        if not rotated:
            rotated = True
            system.SystemSecretStore(allow_remote_access_sealing=True).put_and_commit(
                {'sys.remote.vibe_cloud.default.instance_secret': 'replacement'})
        return unseal(items)

    monkeypatch.setattr(system, '_unseal', race)
    with system.remote_config_lock():
        assert V2Config.load().remote_access.vibe_cloud.runtime_credentials()[-1] == 'replacement'


@pytest.mark.parametrize(('reason', 'state', 'code'), [
    ('keychain_authorization_required', 'needs_mac_approval', 'remote_access_credentials_locked'),
    ('avault_unavailable', 'outside_gui_session', 'remote_access_outside_gui_session'),
    ('outside_gui_session', 'outside_gui_session', 'remote_access_outside_gui_session'),
    ('corrupt_envelope', 'needs_reentry', 'remote_access_credentials_corrupt'),
])
@pytest.mark.asyncio
async def test_incident_pauses_preserves_request_and_denies_remote_http(paired, monkeypatch, reason, state, code):
    from vibe import ui_server
    sealed = seal(paired)
    request = remote._connector_requested_path()
    request.parent.mkdir(parents=True, exist_ok=True)
    request.touch()
    monkeypatch.setattr(remote, 'stop', lambda *a: pytest.fail('lost connector intent'))
    monkeypatch.setattr(system, '_unseal', lambda items: [dict(key=i['key'], ok=False, code=reason) for i in items])
    result = remote._start(sealed, record_request=True)
    assert request.exists() and result['error'] == code and result['status'] == 503
    status = system.resolve_remote_access(sealed)[1]
    assert status.state == state and status.since
    system.invalidate_remote_access_cache()
    health = system.remote_health({'state': 'ok', 'affected_platforms': []})
    assert health['remote_access_since'] == status.since and health['remote_access_storage'] == 'sealed'
    expected_top_state = 'ok' if state == 'outside_gui_session' else state
    assert health['remote_access'] == state and health['state'] == expected_top_state and not health['affected_platforms']
    overview = personal_claims.RebindClaims().overview()
    assert overview['binding_state'] == state
    if state != 'needs_reentry':
        assert overview['next_action'] is None
        with pytest.raises(ClaimError) as exc:
            binding_reset.damaged_snapshot()
        assert exc.value.code == code
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=ui_server.app),
                                 base_url='https://computer.avibe.bot') as client:
        for path in ('/api/session', '/auth/login', '/auth/callback', '/api/config'):
            response = await client.get(path)
            assert response.status_code == 503 and response.json()['error'] == code, (path, response.status_code)
            if state == 'outside_gui_session':
                assert response.json()['runtime_manager'] == 'cli'


def test_missing_envelope_confirmation_rechecks_repaired_generation(paired, custody, monkeypatch, tmp_path):
    from tests.fixtures.device_fresh_paired import started_pair
    with started_pair(monkeypatch, paired, test_root=tmp_path):
        pass
    config = seal(paired)
    cloud = config.remote_access.vibe_cloud
    path = custody[0].path(cloud.session_secret_ref, cloud.session_secret_generation)
    original = path.read_bytes()
    path.unlink()
    assert personal_claims.RebindClaims().overview()['next_action'] == 'confirm_as_new'
    from storage.importer import ensure_sqlite_state
    ensure_sqlite_state()
    from storage.mobile_store import has_synced_health_data
    assert not has_synced_health_data()
    preview = binding_reset.damaged_snapshot()
    assert preview['has_synced_health_data'] is False
    path.write_bytes(original)
    with pytest.raises(ClaimError) as exc:
        binding_reset.reset_damaged(preview)
    assert exc.value.code == 'local_binding_changed'
    assert V2Config.load().remote_access.vibe_cloud == cloud


@pytest.mark.parametrize('enabled', [False, True])
def test_rotation_does_not_leave_stale_sidecars(paired, monkeypatch, enabled):
    config = seal(paired)
    original = config.remote_access.vibe_cloud.session_secret_generation
    monkeypatch.setattr(system, 'REMOTE_ACCESS_SEALING_ENABLED', enabled)
    remote.rotate_session_secret(config)
    cloud = V2Config.load().remote_access.vibe_cloud
    assert cloud == config.remote_access.vibe_cloud
    assert bool(cloud.session_secret) != enabled and bool(cloud.session_secret_ref) == enabled
    assert cloud.session_secret_generation != original
    assert system.require_remote_access(cloud).session_secret != paired.remote_access.vibe_cloud.session_secret


def test_authorization_wakes_both_consumers(paired, monkeypatch):
    from vibe import internal_client
    config = seal(paired)
    request = remote._connector_requested_path()
    request.parent.mkdir(parents=True, exist_ok=True)
    request.touch()
    with monkeypatch.context() as patch:
        patch.setattr(system, '_unseal', lambda items: [dict(key=i['key'], ok=False, code='avault_unavailable') for i in items])
        assert system.resolve_remote_access(config)[1].error
    controller, connector = threading.Event(), threading.Event()

    async def wake():
        controller.set()

    monkeypatch.setattr(internal_client, 'reconcile_platforms', wake)
    monkeypatch.setattr(remote, 'restore_connector', connector.set)
    system.wake_after_authorization()
    assert controller.wait(1) and connector.is_set() and system.resolve_remote_access(config)[1].since is None


@pytest.mark.parametrize('state', ['avault_unavailable', 'credential_changed'])
def test_restart_rechecks_before_stop_even_with_warm_success(paired, monkeypatch, state):
    from vibe import runtime
    config = seal(paired)
    system.require_remote_access(config)
    monkeypatch.setattr(system, '_unseal', lambda items, **kw: [dict(key=i['key'], ok=False, code=state) for i in items])
    monkeypatch.setattr(runtime, 'stop_ui', lambda *a, **kw: pytest.fail('stopped UI'))
    monkeypatch.setattr(runtime, 'stop_service', lambda *a, **kw: pytest.fail('stopped service'))
    monkeypatch.setattr(runtime, 'desktop_provenance_refusal', lambda **kw: None)
    assert supervisor._run_restart_job(job_id='sealed', delay_seconds=0, vibe_path=None, trigger='upgrade') != 0
    assert runtime.read_json(runtime.get_restart_status_path())['reason'] == state


@pytest.mark.parametrize('session', ['healthy', 'outside_gui_session', 'stale_login_session'])
def test_restart_opens_the_key_file_from_any_login_session(paired, custody, monkeypatch, session):
    monkeypatch.setattr(supervisor, 'outside_desktop_session', lambda: session != 'healthy')
    monkeypatch.setattr(api, 'macos_login_session_state', lambda: session)
    assert supervisor.remote_restart_refusal() is None and not custody[1]
    seal(paired)
    custody[1].clear()  # Sealing verifies each value once.
    with system._opening:
        assert supervisor.remote_restart_refusal() is None
    assert custody[1] == [[item.key] for item in system.REMOTE_FIELDS]


@pytest.mark.parametrize('source,enabled,suppressed', [
    ('new', True, False), ('plain', True, False), ('sealed', True, False),
    ('sealed', True, True), ('sealed', False, False), ('renewed', True, False), ('renewed', True, True),
    ('new', True, 'refused'), ('plain', True, 'refused'), ('sealed', True, 'refused'),
])
def test_redeem_publish_and_reconcile_without_locked_ipc(paired, monkeypatch, caplog, source, enabled, suppressed):
    caplog.set_level('INFO', logger='vibe.remote_access')
    if source in ('sealed', 'renewed'):
        seal(paired)
        if source == 'renewed':
            assert system.instance_proof(system.require_remote_access(publish())) == PROOF
    elif source == 'new':
        V2Config.default().save()
    sealing = api.avault_system_seal
    if suppressed == 'refused':  # For example a folder on Windows whose access rights avault may not set.
        def refused(*_, **__):
            raise api.AvaultError('new-instance-secret')
        monkeypatch.setattr(api, 'avault_system_seal', refused)
    elif suppressed:
        monkeypatch.setattr(system.SystemSecretStore, 'prepare_live', lambda *a: {})
    from tests.test_remote_access_vibe_cloud import _pair_redeem_response
    monkeypatch.setattr(system, 'REMOTE_ACCESS_SEALING_ENABLED', enabled)
    import ipaddress
    monkeypatch.setattr(remote, '_resolve_pairing_backend_addresses', lambda *a, **kw: (ipaddress.ip_address('93.184.216.34'),))
    monkeypatch.setattr(remote, '_json_request', lambda *a, **kw: _pair_redeem_response())
    monkeypatch.setattr(remote, '_report_runtime_status_async', lambda *a, **kw: None)
    monkeypatch.setattr(remote, 'start', lambda cfg: {'ok': True, 'running': True})
    monkeypatch.setattr(remote, 'status', lambda *a, **kw: {'ok': True, 'running': True, 'paired': True})
    monkeypatch.setattr(remote, '_stop_direct_lifecycle_before_pairing_discard', lambda *a: None)
    result = remote.pair('vrp_test', 'https://backend.test')
    assert PROOF not in caplog.text and PROOF not in repr(result)
    if suppressed == 'refused' and source not in ('sealed', 'renewed'):
        assert result['ok'] and not remote._pending_pairing_path().exists()
        cloud = V2Config.load().remote_access.vibe_cloud
        assert cloud.instance_secret == 'new-instance-secret' and not cloud.has_sealed_credentials()
        said = [r for r in caplog.records if 'could not be sealed' in r.getMessage()]
        assert [r.levelname for r in said] == ['INFO'] and 'new-instance-secret' not in caplog.text
        # Once sealing works, the service does the rest by itself.
        from vibe import runtime
        monkeypatch.setattr(api, 'avault_system_seal', sealing)
        monkeypatch.setattr(runtime, 'service_credential_migration_ready', lambda: True)
        assert system.maintain_config_credentials()
        assert V2Config.load().remote_access.vibe_cloud.has_sealed_credentials()
        assert system.require_remote_access(V2Config.load()).instance_secret == 'new-instance-secret'
        assert 'new-instance-secret' not in paths.get_config_path().read_text()
        return
    if enabled and suppressed:
        assert not result['ok'] and result['pairing']['recoverable']
        assert PROOF not in remote._pending_pairing_path().read_text()
        current = system.require_remote_access(V2Config.load())
        assert current.instance_secret == NAME
        assert system.instance_proof(current) == (PROOF if source == 'renewed' else NAME)
        return
    assert result['ok'], result.get('error')
    assert not remote._pending_pairing_path().exists()
    config = V2Config.load()
    assert all(bool(getattr(config.remote_access.vibe_cloud, f.field + '_ref')) == enabled for f in system.REMOTE_FIELDS)
    current = system.require_remote_access(config)
    assert current.instance_secret == system.instance_proof(current) == 'new-instance-secret'
    assert ('new-instance-secret' in paths.get_config_path().read_text()) != enabled


@pytest.mark.asyncio
async def test_confirm_damaged_reset_is_loopback_browser_only_and_clears_envelopes(paired, custody, monkeypatch, tmp_path):
    from tests.fixtures.device_fresh_paired import started_pair
    with started_pair(monkeypatch, paired, test_root=tmp_path):
        pass
    from vibe import ui_server, direct_certificates, upgrade
    from storage.importer import ensure_sqlite_state
    ensure_sqlite_state()
    from vibe import tunnel_renewal
    monkeypatch.setattr(tunnel_renewal, 'ENABLED', True)
    cloud = seal(paired).remote_access.vibe_cloud
    # A reset cannot depend on opening this journal with the damaged key.
    journal = system.remote_key_home() / 'renewal.json'
    journal.write_bytes(b'{')
    files = [custody[0].path(f.key, getattr(cloud, f.field + '_generation')) for f in system.REMOTE_FIELDS]
    files[0].unlink()
    monkeypatch.setattr(remote, 'stop', lambda *a: {'ok': True})
    monkeypatch.setattr(remote, '_stop_direct_lifecycle_before_pairing_discard', lambda *a: None)
    monkeypatch.setattr(direct_certificates, 'discard_direct_certificates', lambda: None)
    monkeypatch.setattr(upgrade, 'is_desktop_managed_runtime', lambda: True)
    monkeypatch.setattr(api, 'get_macos_login_session_status', lambda: {'state': 'healthy'})
    origin = 'http://127.0.0.1:5123'
    route = '/api/remote-access/rebind/damaged-reset'
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=ui_server.app), base_url=origin) as client:
        assert (await client.get('/api/macos/login-session')).json()['runtime_manager'] == 'desktop'
        assert (await client.post(route + '/preview', json={})).status_code == 403
        client.cookies.set(ui_server.CSRF_COOKIE_NAME, 'local-fixture')
        client.headers.update({'Origin': origin, ui_server.CSRF_HEADER_NAME: 'local-fixture'})
        response = await client.post(route + '/preview', json={})
        assert response.status_code == 200, response.text
        assert response.json()['has_synced_health_data'] is False
        data = {'confirmation_id': response.json()['confirmation_id']}
        response = await client.post(route, json=data)
        assert response.status_code == 202, response.text
        assert not V2Config.load().remote_access.vibe_cloud.has_any_credential(), response.text
        assert all(not f.exists() for f in files) and not journal.exists()
        assert (await client.post(route, json=data)).status_code != 202


def test_synced_health_requires_history_not_merely_a_store(paired, monkeypatch):
    import sqlite3
    from storage import mobile_store
    from core import device_channel_release
    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', False)
    path = mobile_store.mobile_store_path()
    path.parent.mkdir(exist_ok=True, parents=True)
    with sqlite3.connect(path) as db:
        db.execute('CREATE TABLE health_days(day TEXT)')
        assert not mobile_store.has_synced_health_data()
        db.execute("INSERT INTO health_days VALUES ('2026-01-01')")
        db.commit()
        assert mobile_store.has_synced_health_data()


@pytest.mark.parametrize('reason', ['outside_gui_session', 'stale_login_session', 'avault_unavailable'])
def test_outside_gui_is_never_reentry_and_remote_priority_is_independent(paired, monkeypatch, custody, reason):
    from tests.test_system_secrets import DISCORD
    paired.platforms.enabled = ['discord']
    paired.platforms.primary = 'discord'
    paired.save()
    custody[0].put_and_commit({DISCORD: 'discord-fixture'})
    monkeypatch.setattr(system, '_unseal', lambda items: [dict(key=i['key'], ok=False, code=reason) for i in items])
    summary = system.controller_config(V2Config.load()).system_credentials.summary()
    assert summary['outside_gui_session'] == ['discord']
    assert summary['platform_state'] == 'outside_gui_session' and summary['platform_affected'] == ['discord']
    assert summary['state'] == 'needs_reentry' and summary['affected_platforms'] == ['discord']
    seal(paired)
    monkeypatch.setattr(system, '_unseal', lambda items: [dict(key=i['key'], ok=False, code='keychain_authorization_required')
                                                          for i in items])
    health = system.remote_health(summary)
    assert health['state'] == health['remote_access'] == 'needs_mac_approval'
    assert health['affected_platforms'] == []
    assert health['platform_state'] == 'outside_gui_session' and health['platform_affected'] == ['discord']


def test_health_forgets_the_damage_once_the_binding_was_made_again(paired):
    """The service keeps running while the page's process signs in again and puts new credentials in place."""
    config = seal(paired)
    tunnel = system.SystemSecretStore().path(system.REMOTE_FIELDS[0].key, getattr(
        config.remote_access.vibe_cloud, system.REMOTE_FIELDS[0].field + '_generation'))
    tunnel.unlink()
    system.invalidate_remote_access_cache()
    started = system.controller_config(V2Config.load()).system_credentials
    assert started.remote_access == 'needs_reentry'
    assert system.controller_health(started)['remote_access'] == 'needs_reentry'
    seal(paired)  # The new credentials; this process has not opened them.
    assert system._remote_key(V2Config.load().remote_access.vibe_cloud) not in system._cache
    said = system.controller_health(started)
    assert said.get('remote_access', 'ok') == 'ok' and not said.get('remote_access_since')
    assert system.remote_health(said)['remote_access'] == 'ok'


def test_auto_migration_release_gate_atomic_and_fenced(paired, monkeypatch):
    from vibe import runtime
    monkeypatch.setattr(system, 'REMOTE_ACCESS_SEALING_ENABLED', False)
    monkeypatch.setattr(runtime, 'service_credential_migration_ready', lambda: True)
    monkeypatch.setattr(system, '_automatic_sealing_allowed', lambda: True)
    assert system.maintain_config_credentials()
    assert not V2Config.load().remote_access.vibe_cloud.has_sealed_credentials()
    monkeypatch.setattr(system, 'REMOTE_ACCESS_SEALING_ENABLED', True)
    pending = remote._pending_pairing_path()
    pending.touch()
    assert not system.maintain_config_credentials()
    assert not V2Config.load().remote_access.vibe_cloud.has_sealed_credentials()
    pending.unlink()
    assert system.maintain_config_credentials()
    cloud = V2Config.load().remote_access.vibe_cloud
    assert all(getattr(cloud, item.field + '_ref') == item.key and not getattr(cloud, item.field)
               for item in system.REMOTE_FIELDS)
    assert identities(V2Config.load()) == identities(paired)


def test_remote_ws_denial_reports_runtime_manager(paired, monkeypatch):
    from starlette.testclient import TestClient, WebSocketDenialResponse
    from vibe import ui_server, upgrade
    seal(paired)
    monkeypatch.setattr(upgrade, 'is_desktop_managed_runtime', lambda: True)
    monkeypatch.setattr(system, '_unseal', lambda items: [dict(key=i['key'], ok=False, code='outside_gui_session')
                                                          for i in items])
    client = TestClient(ui_server.app, base_url='https://computer.avibe.bot')
    with pytest.raises(WebSocketDenialResponse) as exc:
        with client.websocket_connect('wss://computer.avibe.bot/api/events/ws'):
            pytest.fail('admitted a locked remote socket')
    assert exc.value.status_code == 503
    assert exc.value.json() == {'error': 'remote_access_outside_gui_session', 'runtime_manager': 'desktop'}


def test_remote_credentials_use_one_key_file_of_their_own(tmp_path, monkeypatch):
    """The one-shot command alone decides where a key lies. Ordinary credentials keep this host's default store."""
    monkeypatch.setenv('AVIBE_HOME', str(tmp_path))
    monkeypatch.setenv('AVAULT_HOME', str(tmp_path / 'ordinary'))
    monkeypatch.setenv('AVAULT_STORE', '')
    monkeypatch.setattr(api, '_prepare_verified_avault_launch', lambda **kw: SimpleNamespace(exec_path='avault', exec_dir=str(tmp_path)))
    monkeypatch.setattr(api, '_avault_store_args', lambda: [])
    monkeypatch.setattr(api, 'avault_supports_system_secrets', lambda: True)
    monkeypatch.setattr(api, '_avault_agent_manager', lambda: pytest.fail('asked the resident agent'))
    launched = []

    def run(command, *, input, env, **kwargs):
        key = command[-1]
        if any(PROOF in str(arg) for arg in (*command, *env, *env.values())):
            pytest.fail('instance proof escaped stdin')
        launched.append((command[1:-1], env['AVAULT_HOME'], 'AVAULT_STORE' in env))
        envelope = {'domain': 'system', 'key': key, 'id': input.decode()}
        stdout = system.json.dumps(envelope).encode() if 'seal' in command else system.json.loads(input)['id'].encode()
        return SimpleNamespace(returncode=0, stdout=stdout, stderr=b'')

    monkeypatch.setattr(api.subprocess, 'run', run)
    remote_key, own = 'sys.remote.vibe_cloud.default.instance_secret', str(tmp_path / 'state' / 'vault' / 'remote-access')
    envelope = system._verify(remote_key, DOCUMENT.encode())
    assert system._unseal([{'key': remote_key, 'envelope': envelope}])[0]['plaintext_bytes'] == DOCUMENT.encode()
    assert launched == [(['--store', 'file', 'system', operation, '--key'], own, False) for operation in ('seal', 'unseal', 'unseal')]
    launched.clear()
    system._verify('sys.im.slack.default.bot_token', b'fixture')
    assert launched == [(['system', operation, '--key'], str(tmp_path / 'ordinary'), True) for operation in ('seal', 'unseal')]


@pytest.mark.parametrize('others_can_read', [True, False])
def test_a_copied_key_file_is_taken_back_and_tried_once_more(tmp_path, monkeypatch, others_can_read):
    """avault refuses a key others could read. Only that is mended, and only for this key file."""
    monkeypatch.setattr(api, '_prepare_verified_avault_launch', lambda **kw: SimpleNamespace(exec_path='avault', exec_dir=str(tmp_path)))
    home = tmp_path / 'remote-access'
    home.mkdir()
    (home / 'machine.key').write_bytes(b'fixture')
    private = not others_can_read
    launched, taken = [], []

    def take_back(path):
        nonlocal private
        taken.append(path)
        changed, private = not private, private or path.name == 'machine.key'
        return changed

    def run(command, **kwargs):
        launched.append(command[-3])
        return SimpleNamespace(returncode=0 if private and others_can_read else 1, stdout=b'opened', stderr=b'avault: master key mode is too open')

    monkeypatch.setattr('core.private_fs.take_back', take_back)
    monkeypatch.setattr(api.subprocess, 'run', run)
    key = system.REMOTE_FIELDS[0].key
    if others_can_read:
        assert api._system_credential_command('unseal', key, b'{}', home) == b'opened'
    else:
        with pytest.raises(api.AvaultError):
            api._system_credential_command('unseal', key, b'{}', home)
    assert taken == [home, home / 'machine.key'] and len(launched) == (2 if others_can_read else 1)
    monkeypatch.setattr(api, '_avault_store_args', lambda: [])
    private = False
    launched.clear(), taken.clear()
    with pytest.raises(api.AvaultError):
        api._system_credential_command('unseal', 'sys.im.slack.default.bot_token', b'{}')
    assert len(launched) == 1 and not taken


SPLIT = {'v': 1, 'signing_key': 'new-signing-key', 'filing_key': 'fixture-session_secret', 'filing_key_verifies_until': 0}


def seal_split(config, **changes):
    seal(config)
    system.SystemSecretStore(allow_remote_access_sealing=True).put_and_commit(
        {system._SESSION_KEY: system.json.dumps({**SPLIT, **changes})})
    return V2Config.load()


def sign_in(config, secret):
    now = int(remote.time.time())
    return remote._encode_session_cookie(secret, {
        'email': 'owner@example.com', 'sub': 'owner', 'instance_id': config.remote_access.vibe_cloud.instance_id,
        'iat': now, 'exp': now + 3600, 'auth_time': now, 'browser_session_id': 'a' * 32, 'authorization_ref': 'b' * 32})


def test_cut_follows_sealed_pairing_through_unrelated_rotation(paired, monkeypatch):
    from vibe import binding_cut, binding_health

    monkeypatch.setattr(binding_cut, 'latest', None)
    config = seal(paired)
    for ending in (True, False):
        before = binding_health.before_question()
        # A different session generation is published while the question is in flight.
        system.SystemSecretStore(allow_remote_access_sealing=True).put_and_commit(
            {system._SESSION_KEY: 'fixture-session-' + str(ending)})
        system.invalidate_remote_access_cache()
        binding_health.observe_answer(config, before, ending=ending)
        config = V2Config.load()
        assert binding_health.member_push_held(config) is ending
        with monkeypatch.context() as guard:
            guard.setattr(system, 'resolve_remote_access', lambda *_: pytest.fail('reopened credentials'))
            assert binding_cut.held() is ending


def test_a_signing_key_of_its_own_renames_nothing(paired, monkeypatch):
    before = identities(paired)
    monkeypatch.setattr(remote, '_browser_session_is_revoked', lambda *a, **kw: False)
    split = seal_split(paired)
    cloud = system.require_remote_access(split)
    assert identities(split) == before and cloud.session_secret == SPLIT['filing_key']
    assert cloud.signing_secret == SPLIT['signing_key']
    assert remote.parse_session_identity(split, sign_in(split, cloud.signing_secret))
    assert not remote.parse_session_identity(split, sign_in(split, cloud.session_secret))
    until = int(remote.time.time()) + 3600
    window = seal_split(paired, filing_key_verifies_until=until)
    assert system.require_remote_access(window).session_verifiers(until) == (SPLIT['signing_key'],)
    for secret, accepted in ((SPLIT['signing_key'], True), (SPLIT['filing_key'], True), ('another', False)):
        assert bool(remote.parse_session_identity(window, sign_in(window, secret))) is accepted
    from vibe import show_identity
    assert show_identity._lease_secret(window) == SPLIT['signing_key']


def test_one_session_secret_signs_and_files_as_before(paired):
    for config in (paired, seal(paired)):
        cloud = system.require_remote_access(config)
        assert cloud.signing_secret == cloud.session_secret == 'fixture-session_secret'
        assert cloud.session_verifiers(0) == ('fixture-session_secret',)
    assert not [key for key in api._vibe_cloud_payload(SimpleNamespace(
        remote_access=SimpleNamespace(vibe_cloud=cloud)), False) if key.startswith('_')]


def test_rotation_replaces_both_session_keys(paired):
    split = seal_split(paired)
    remote.rotate_session_secret(split)
    cloud = system.require_remote_access(V2Config.load())
    assert cloud.signing_secret == cloud.session_secret and cloud.session_secret not in SPLIT.values()


@pytest.mark.parametrize('changes', [{'v': 2}, {'v': True}, {'signing_key': ''}, {'filing_key': None}, {'filing_key_verifies_until': 'soon'}])
def test_an_unreadable_session_document_pauses_and_never_offers_repair(paired, changes):
    split = seal_split(paired, **changes)
    cloud, status = system.resolve_remote_access(split)
    assert status.state == 'outside_gui_session' and not cloud.session_secret and not cloud.signing_secret
    with pytest.raises(ClaimError):
        binding_reset.damaged_snapshot()
