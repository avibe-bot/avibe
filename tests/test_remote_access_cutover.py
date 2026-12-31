"""The cutover switched on, the return to a release where it is off, and what off means."""
from contextlib import ExitStack
import json
import os
import time

import httpx
import pytest

from config import paths
from config.v2_config import V2Config, config_file_locked
from tests.test_remote_system_credentials import identities, paired  # noqa: F401
from tests.test_system_secrets import custody  # noqa: F401
from tests.test_system_secrets_migration import owner  # noqa: F401
from vibe import api, binding_admission, desktop_bound_observation, personal_claims
from vibe import remote_access as remote, restart_supervisor as supervisor, runtime, system_secrets as system


@pytest.fixture(autouse=True)
def switched_on(monkeypatch):
    monkeypatch.setattr(system, 'REMOTE_ACCESS_SEALING_ENABLED', True)


@pytest.fixture
def ready(owner, paired):
    runtime.mark_service_instance_started()
    return paired


def _sealed():
    data = json.loads(paths.get_config_path().read_bytes())['remote_access']['vibe_cloud']
    for name in ('tunnel_token', 'instance_secret', 'session_secret'):
        assert not data[name] and data[name + '_ref'] == 'sys.remote.vibe_cloud.default.' + name
        assert system.SystemSecretStore().path(data[name + '_ref'], data[name + '_generation']).is_file()
    return V2Config.load()


def _evidence(config):
    cloud = config.remote_access.vibe_cloud
    with ExitStack() as pins:
        return (identities(config), remote._pairing_identity_fingerprint(remote._pairing_identity_from_cloud(cloud)),
                desktop_bound_observation._bound_receipt(cloud, pins))


@pytest.fixture(autouse=True)
def registered(monkeypatch):
    """Whether a sign-in is in the register is another test's matter."""
    monkeypatch.setattr(remote, '_browser_session_is_revoked', lambda *a, **kw: False)


def _cookie(cloud, secret):
    now = int(time.time())
    return remote._encode_session_cookie(secret, {
        'sub': 'owner', 'email': 'owner@example.test', 'instance_id': cloud.instance_id, 'iat': now, 'exp': now + 300,
        'browser_session_id': 'a' * 32, 'authorization_ref': 'b' * 32})


def test_the_credentials_move_on_macos_and_linux():
    assert system._remote_access_moves_on('darwin') and system._remote_access_moves_on('linux')


def test_on_windows_nothing_moves_and_nothing_is_written(ready, monkeypatch):
    monkeypatch.setattr(system, 'REMOTE_ACCESS_SEALING_ENABLED', system._remote_access_moves_on('win32'))
    path, before = paths.get_config_path(), identities(ready)
    V2Config.load().save()
    content = path.read_bytes()
    assert system.maintain_config_credentials() and path.read_bytes() == content
    config = V2Config.load()
    assert not config.remote_access.vibe_cloud.has_sealed_credentials() and identities(config) == before
    remote.rotate_session_secret(config)
    assert V2Config.load().remote_access.vibe_cloud.session_secret not in ('', 'fixture-session_secret')
    assert supervisor.remote_restart_refusal() is None
    path.write_bytes(content[:len(content) // 2])
    assert supervisor.remote_restart_refusal() is None and not V2Config.load().has_saved_binding
    assert not paths.get_remote_access_key_dir().exists()


def test_switched_off_it_keeps_what_a_later_release_moved(ready, monkeypatch):
    assert system.maintain_config_credentials()
    before = identities(_sealed())
    monkeypatch.setattr(system, 'REMOTE_ACCESS_SEALING_ENABLED', False)
    config = V2Config.load()
    config.remote_access.vibe_cloud.auto_recovery = False
    config.save()
    assert system.maintain_config_credentials()
    assert identities(_sealed()) == before and supervisor.remote_restart_refusal() is None
    paths.get_config_path().write_bytes(b'')
    config = V2Config.load()
    assert config.has_saved_binding and not config.remote_access.vibe_cloud.auto_recovery
    assert identities(config) == before and supervisor.remote_restart_refusal() is None


def test_the_move_signs_with_a_new_key_and_keeps_every_name(ready, monkeypatch):
    from storage.importer import ensure_sqlite_state

    ensure_sqlite_state()
    old = ready.remote_access.vibe_cloud.session_secret
    personal_claims.record_bound('claim', remote._pairing_identity_from_cloud(ready.remote_access.vibe_cloud))
    before = _evidence(ready)
    assert system.maintain_config_credentials()
    config = _sealed()
    cloud = system.require_remote_access(config)
    assert _evidence(config) == before and cloud.session_secret == old and cloud.signing_secret != old
    written = b''.join(p.read_bytes() for p in paths.get_vibe_remote_dir().rglob('*') if p.is_file() and 'bak' not in p.name)
    assert not [name for name in ('tunnel_token', 'instance_secret', 'session_secret') if b'fixture-' + name.encode() in written]
    # A device keeps its sign-in, and gets one signed with the new key at its next renewal.
    held = remote.parse_session_identity(config, _cookie(cloud, old))
    renewed = remote.renew_session_cookie(config, held)
    assert renewed.rsplit('.', 1)[1] == remote._session_signature(cloud.signing_secret, renewed.rsplit('.', 1)[0])
    later = time.time() + remote.PERSONAL_SESSION_TTL_SECONDS + 1
    assert cloud.session_verifiers(later) == (cloud.signing_secret,)
    # A second pass moves nothing and draws no other key.
    raw = paths.get_config_path().read_bytes()
    assert system.maintain_config_credentials() and paths.get_config_path().read_bytes() == raw


DAMAGE = {
    'cut short': lambda text: text[:len(text) // 2],
    'empty': lambda text: '',
    'not an object': lambda text: '[]',
    'section': lambda text: json.dumps({**json.loads(text), 'remote_access': 'damaged'}),
    'field': lambda text: text.replace('"tunnel_token": ""', '"tunnel_token": 7', 1),
    'another section': lambda text: json.dumps({**json.loads(text), 'ui': {'setup_port': 'abc'}}),
}


@pytest.mark.parametrize('damage', DAMAGE)
@pytest.mark.asyncio
async def test_a_damaged_settings_file_leaves_remote_access_open(ready, monkeypatch, damage):
    """The way to repair the file stays open from another device, over a restart too."""
    from vibe import ui_server

    from storage.importer import ensure_sqlite_state

    ensure_sqlite_state()
    monkeypatch.setattr(remote, '_fetch_authorization_context',
                        lambda *a, **kw: remote.AuthorizationResolution('unavailable', reason='offline'))

    ready.setup_completed = True
    ready.save()
    assert system.maintain_config_credentials()
    config = _sealed()
    binding = config.remote_access.vibe_cloud
    cookie = remote.make_session_cookie(config, 'owner@example.test', 'owner', session_claims={
        'vibe_instance_id': binding.instance_id, 'vibe_instance_role': 'owner', 'vibe_instance_access_source': 'owner',
        'vibe_instance_authorization_revision': 1})
    path = paths.get_config_path()
    path.write_text(DAMAGE[damage](path.read_text(encoding='utf-8')), encoding='utf-8')
    with pytest.raises((OSError, ValueError)):
        V2Config.load(recover=False)
    system.invalidate_remote_access_cache()
    damaged = path.read_bytes()
    assert V2Config.load().remote_access.vibe_cloud == binding
    assert system.remote_health({'state': 'ok'})['remote_access'] == 'ok'
    assert supervisor.remote_restart_refusal() is None
    from vibe.show_live_authority import InstanceStreamFence
    assert InstanceStreamFence.admit(cookie, 'computer.avibe.bot').identity['sub'] == 'owner'
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=ui_server.app), base_url='https://computer.avibe.bot') as client:
        assert (await client.get('/api/config')).status_code == 401
        client.cookies.set(remote.SESSION_COOKIE_NAME, cookie)
        for route in ('/api/session', '/api/config'):
            response = await client.get(route)
            assert response.status_code == 200, response.text
    assert path.read_bytes() == damaged  # What was damaged is never overwritten by defaults.


def test_no_copy_we_make_holds_the_key_or_a_credential(ready):
    """Settings recovery, both state backups. Files of a letter: tests/test_mail_sources.py."""
    from config import v2_config
    from storage import backups, importer

    importer.ensure_sqlite_state()
    assert system.maintain_config_credentials()
    key = system.remote_key_home() / 'machine.key'
    key.write_bytes(b'\x07' * 32)  # The fake custody of this test writes none.
    secret = system.require_remote_access(_sealed()).signing_secret
    copies = [v2_config._backup_config_file(paths.get_config_path(), 'fixture'), importer._backup_json_state(paths.get_state_dir()),
              backups.create_sqlite_migration_backup(paths.get_sqlite_state_path())]
    files = [f for copy in copies for f in ([copy] if copy.is_file() else [p for p in copy.rglob('*') if p.is_file()])]
    assert len(files) >= 3 and not [f for f in files if f.name in ('machine.key', 'binding.json')]
    for value in (key.read_bytes(), secret.encode(), b'fixture-tunnel_token', b'fixture-instance_secret', b'fixture-session_secret'):
        assert not [f for f in files if value in f.read_bytes()]


def test_the_saved_binding_follows_the_settings_file(ready):
    saved = paths.get_remote_binding_path()
    assert not saved.exists()
    assert system.maintain_config_credentials()
    cloud = _sealed().remote_access.vibe_cloud
    assert json.loads(saved.read_text())['remote_access']['vibe_cloud']['instance_id'] == cloud.instance_id
    config = V2Config.load()
    config.remote_access.vibe_cloud.enabled = False
    config.save()
    assert json.loads(saved.read_text())['remote_access']['vibe_cloud']['enabled'] is False
    config = V2Config.load()
    with system.config_file_lock(), system.SystemSecretStore().publishing(config, config, {i.key: None for i in system.REMOTE_FIELDS}):
        config.save()
    assert not saved.exists()


@pytest.mark.parametrize('rotation', [False, True])
def test_a_binding_copy_that_cannot_be_written_takes_nothing_back(ready, monkeypatch, rotation):
    """The settings file is the commit point: the envelopes it names stay, an older copy does not."""
    from config import v2_config

    saved, write = paths.get_remote_binding_path(), v2_config.write_atomic
    if rotation:
        assert system.maintain_config_credentials() and saved.exists()

    def full(path, data, **kwargs):
        if path == saved:
            raise OSError(28, 'No space left on device')
        write(path, data, **kwargs)

    monkeypatch.setattr(v2_config, 'write_atomic', full)
    if rotation:
        remote.rotate_session_secret(_sealed())
    else:
        assert system.maintain_config_credentials()
    config = _sealed()
    system.invalidate_remote_access_cache()
    assert system.require_remote_access(config).tunnel_token == 'fixture-tunnel_token'
    assert not saved.exists()
    monkeypatch.setattr(v2_config, 'write_atomic', write)
    config.save()
    assert saved.exists()


@pytest.mark.parametrize('rotation', [False, True])
def test_an_interruption_after_the_commit_takes_nothing_back(ready, monkeypatch, rotation):
    from config import v2_config

    if rotation:
        assert system.maintain_config_credentials()
    save, config = v2_config._save_binding, V2Config.load()

    def interrupted(path, payload, *, before_commit=False):
        save(path, payload, before_commit=before_commit)
        if not before_commit:
            raise SystemExit('asked to stop')

    monkeypatch.setattr(v2_config, '_save_binding', interrupted)
    with pytest.raises(SystemExit):
        remote.rotate_session_secret(config) if rotation else system.maintain_config_credentials()
    system.invalidate_remote_access_cache()
    assert system.require_remote_access(_sealed()).tunnel_token == 'fixture-tunnel_token'


@pytest.mark.parametrize('kill', ['before', 'after'])
def test_no_crash_leaves_an_older_binding_beside_newer_settings(ready, monkeypatch, kill):
    from config import v2_config

    assert system.maintain_config_credentials()
    config, write = V2Config.load(), v2_config._write_config_payload
    config.remote_access.vibe_cloud.enabled = False

    def killed(path, payload, *archive):
        if kill == 'after':
            write(path, payload, *archive)
        raise SystemExit('killed')

    monkeypatch.setattr(v2_config, '_write_config_payload', killed)
    with pytest.raises(SystemExit):
        config.save()
    assert not paths.get_remote_binding_path().exists()
    assert system.maintain_config_credentials()  # The next pass brings the copy back, from the file as it stands.
    saved = json.loads(paths.get_remote_binding_path().read_text())['remote_access']['vibe_cloud']
    assert saved['enabled'] is (kill == 'before')


def test_an_older_binding_that_cannot_be_removed_refuses_the_save(ready, monkeypatch):
    assert system.maintain_config_credentials()
    saved, before, unlink = paths.get_remote_binding_path(), paths.get_config_path().read_bytes(), type(paths.get_config_path()).unlink

    def kept(path, *args, **kwargs):
        if path == saved:
            raise PermissionError(13, 'Permission denied')
        unlink(path, *args, **kwargs)

    monkeypatch.setattr(type(saved), 'unlink', kept)
    config = V2Config.load()
    config.save()  # Nothing about the binding changes.
    config.remote_access.vibe_cloud.enabled = False
    with pytest.raises(PermissionError):
        config.save()
    with pytest.raises(PermissionError):
        remote.rotate_session_secret(V2Config.load())
    assert paths.get_config_path().read_bytes() == before
    _sealed()


@pytest.mark.skipif(os.name == 'nt', reason='POSIX modes')
@pytest.mark.parametrize('copy', [False, True])
@pytest.mark.parametrize('refuses', ['vault', 'key folder', 'no folder'])
def test_a_folder_that_refuses_does_not_refuse_a_save(ready, monkeypatch, refuses, copy):
    """With the switch off, whatever became of the vault folder, any setting can be saved."""
    monkeypatch.setattr(system, 'REMOTE_ACCESS_SEALING_ENABLED', False)
    key = paths.get_remote_access_key_dir()
    key.mkdir(parents=True)
    if copy and refuses == 'vault':
        paths.get_remote_binding_path().write_text('{}')
    if refuses == 'no folder':
        key.rmdir()
        key.parent.rmdir()
        key.parent.write_text('a file')
    folder = {'vault': key.parent, 'key folder': key}.get(refuses)
    if folder:
        folder.chmod(0 if refuses == 'vault' else 0o500)
    try:
        config = V2Config.load()
        config.show_duration = not config.show_duration
        config.save()
        assert V2Config.load().show_duration is config.show_duration
    finally:
        if folder:
            folder.chmod(0o700)


@pytest.mark.parametrize('forward', [True, False])
@pytest.mark.parametrize('change', ['off', 'reset'])
def test_the_way_back_and_forward_leaves_no_older_binding(ready, monkeypatch, change, forward):
    """The release before this one changes the settings and does not know the copy."""
    from config import v2_config

    assert system.maintain_config_credentials()
    with monkeypatch.context() as before:
        before.setattr(v2_config, '_save_binding', lambda *a, **kw: None)
        config = V2Config.load()
        config.remote_access.vibe_cloud.enabled = False
        cleared = {i.key: None for i in system.REMOTE_FIELDS} if change == 'reset' else {}
        if change == 'reset':
            config.remote_access.vibe_cloud.instance_id = ''  # A reset leaves no name behind either.
        with system.config_file_lock(), system.SystemSecretStore().publishing(config, config, cleared):
            config.save()
    assert json.loads(paths.get_remote_binding_path().read_text())['remote_access']['vibe_cloud']['enabled'] is True
    monkeypatch.setattr(system, 'REMOTE_ACCESS_SEALING_ENABLED', forward)
    assert system.maintain_config_credentials()
    paths.get_config_path().write_text('')
    cloud = V2Config.load().remote_access.vibe_cloud
    assert not cloud.enabled and cloud.has_sealed_credentials() == (change == 'off')


def test_switching_off_while_the_move_runs_still_changes_the_signing_key(ready):
    held = V2Config.load()
    assert system.maintain_config_credentials()
    before = system.require_remote_access(_sealed())
    remote.rotate_session_secret(held)
    after = system.require_remote_access(_sealed())
    assert after.signing_secret not in (before.signing_secret, before.session_secret)
    assert after.session_verifiers(time.time()) == (after.signing_secret,)
    assert held.remote_access.vibe_cloud.session_secret_generation == _sealed().remote_access.vibe_cloud.session_secret_generation


def test_a_session_document_of_a_later_release_does_not_hold_up_the_update(ready):
    assert system.maintain_config_credentials()
    system.SystemSecretStore().put_and_commit({system._SESSION_KEY: json.dumps({'v': 2})})
    assert system.resolve_remote_access(_sealed())[1].reason == 'unsupported_credential'
    assert supervisor.remote_restart_refusal() is None


def test_the_saved_binding_follows_while_another_section_waits_for_repair(ready):
    path = paths.get_config_path()
    assert system.maintain_config_credentials()
    path.write_text(DAMAGE['another section'](path.read_text(encoding='utf-8')), encoding='utf-8')
    remote.rotate_session_secret(V2Config.load())
    cloud = _sealed().remote_access.vibe_cloud
    saved = json.loads(paths.get_remote_binding_path().read_text())['remote_access']['vibe_cloud']
    assert saved['session_secret_generation'] == cloud.session_secret_generation
    assert json.loads(path.read_text())['ui']['setup_port'] == 'abc'


@pytest.mark.parametrize('damage', ['section', 'field'])
def test_a_save_beside_a_damaged_binding_changes_neither_it_nor_its_copy(ready, damage):
    path = paths.get_config_path()
    assert system.maintain_config_credentials()
    copy = paths.get_remote_binding_path().read_bytes()
    path.write_text(DAMAGE[damage](path.read_text(encoding='utf-8')), encoding='utf-8')
    damaged = json.loads(path.read_text())['remote_access']
    config = V2Config.load()
    config.show_duration = not config.show_duration
    config.save()
    assert json.loads(path.read_text())['remote_access'] == damaged
    assert paths.get_remote_binding_path().read_bytes() == copy


def test_the_move_does_not_need_a_login_session(ready, monkeypatch):
    monkeypatch.setattr(system, '_automatic_sealing_allowed', lambda: False)
    assert system.maintain_config_credentials()
    _sealed()


def test_restart_opens_the_credentials_and_not_a_cache(ready, monkeypatch):
    assert system.maintain_config_credentials()
    system.require_remote_access(_sealed())
    monkeypatch.setattr(api, 'avault_system_unseal', lambda *a, **kw: (_ for _ in ()).throw(api.AvaultError('fixture')))
    assert supervisor.remote_restart_refusal()['reason'] == 'avault_unavailable'


def test_default_migration_preserves_identity_receipt_and_rollback_cookie(ready, monkeypatch):
    cloud = ready.remote_access.vibe_cloud
    personal_claims.record_bound('claim', remote._pairing_identity_from_cloud(cloud))
    before = _evidence(ready)
    cookie = _cookie(cloud, cloud.session_secret)
    assert system.maintain_config_credentials()
    assert _evidence(_sealed()) == before
    with monkeypatch.context() as rollback:
        rollback.setattr(system, 'REMOTE_ACCESS_SEALING_ENABLED', False)
        system.invalidate_remote_access_cache()
        config = V2Config.load()
        assert remote.parse_session_identity(config, cookie)['sub'] == 'owner'
        assert _evidence(config) == before
        remote.rotate_session_secret(config)
        rotated = V2Config.load()
        assert remote.parse_session_identity(rotated, cookie) is None
        mixed = rotated.remote_access.vibe_cloud
        assert mixed.session_secret and mixed.session_secret_ref is None
        assert mixed.tunnel_token_ref == 'sys.remote.vibe_cloud.default.tunnel_token'
        assert mixed.instance_secret_ref == 'sys.remote.vibe_cloud.default.instance_secret'
        assert mixed.runtime_credentials() == cloud.runtime_credentials()
        after_rotation = _evidence(rotated)
    assert system.maintain_config_credentials()
    assert _evidence(_sealed()) == after_rotation


def test_remote_only_migration_repairs_missing_helper_before_first_seal(ready, monkeypatch):
    installs = []

    def install(*, force):
        assert not config_file_locked()
        with binding_admission.admitted('pairing'):  # No admission lease during installation.
            installs.append(force)

    monkeypatch.setattr(api, 'avault_supports_system_secrets', lambda: bool(installs))
    monkeypatch.setattr(api, 'ensure_avault_installed', install)
    assert system.maintain_config_credentials()
    assert installs == [True]
    assert identities(_sealed()) == identities(ready)


def test_rotation_preserves_storage_until_group_migration_and_never_downgrades(ready, monkeypatch):
    old = ready.remote_access.vibe_cloud.session_secret
    remote.rotate_session_secret(ready)
    plain = V2Config.load().remote_access.vibe_cloud
    assert plain.session_secret != old and plain.session_secret == ready.remote_access.vibe_cloud.session_secret
    assert plain.tunnel_token and plain.instance_secret and plain.session_secret and not plain.has_sealed_credentials()
    assert system.remote_health({'state': 'ok'})['remote_access_storage'] == 'plain'
    assert system.maintain_config_credentials()
    sealed = _sealed()
    remote.rotate_session_secret(sealed)
    assert system.require_remote_access(_sealed()).session_secret != plain.session_secret
    before = paths.get_config_path().read_bytes()
    monkeypatch.setattr(api, 'avault_supports_system_secrets', lambda: False)
    with pytest.raises(ValueError, match='stored credential'):
        remote.rotate_session_secret(sealed)
    assert paths.get_config_path().read_bytes() == before


@pytest.mark.parametrize('fault', ['missing', 'locked'])
def test_rollback_mixed_binding_needs_direct_proof_before_reseal(ready, owner, monkeypatch, fault):
    assert system.maintain_config_credentials()
    with monkeypatch.context() as rollback:
        rollback.setattr(system, 'REMOTE_ACCESS_SEALING_ENABLED', False)
        remote.rotate_session_secret(_sealed())
    mixed = V2Config.load().remote_access.vibe_cloud
    system.require_remote_access(mixed)  # Warm cache must not conceal the loss of one envelope.
    if fault == 'missing':
        owner.path(mixed.instance_secret_ref, mixed.instance_secret_generation).unlink()
    else:
        unseal = api.avault_system_unseal

        def locked(key, envelope, **store):
            if key == mixed.instance_secret_ref:
                raise api.AvaultError('fixture')
            return unseal(key, envelope, **store)

        monkeypatch.setattr(api, 'avault_system_unseal', locked)
    before = paths.get_config_path().read_bytes()
    envelopes = {p: p.read_bytes() for p in owner.root.rglob('*.envelope.json')}
    assert system.maintain_config_credentials()
    assert paths.get_config_path().read_bytes() == before
    assert {p: p.read_bytes() for p in owner.root.rglob('*.envelope.json')} == envelopes


@pytest.mark.parametrize('kind', ['pairing', 'desktop', 'reset'])
def test_live_admission_then_crash_journal_both_exclude_migration(ready, kind):
    # Rebind uses pairing admission and the same operation journal; unbind uses reset.
    journal = binding_admission.reset_intent_path() if kind == 'reset' else remote._pending_pairing_path()
    before = paths.get_config_path().read_bytes()
    with binding_admission.admitted(kind):
        assert system.maintain_config_credentials()
        assert paths.get_config_path().read_bytes() == before
        journal.touch()
    assert system.maintain_config_credentials()
    assert paths.get_config_path().read_bytes() == before
    journal.unlink()
    assert system.maintain_config_credentials()
    _sealed()


@pytest.mark.parametrize('block', ['ineligible', 'failed_seal', 'restart', 'journal', 'changed_binding', 'failed_write'])
def test_no_partial_publication_if_eligibility_changes_during_sealing(ready, owner, monkeypatch, block):
    before = paths.get_config_path().read_bytes()
    seal = api.avault_system_seal
    reached = []

    def interrupt(key, value, **store):
        nonlocal before
        if key == system.REMOTE_FIELDS[-1].key:
            reached.append(key)
            if block == 'failed_seal':
                raise api.AvaultError('fixture')
            if block == 'restart':
                supervisor._write_status({'job_id': 'fixture', 'trigger': 'upgrade', 'state': 'running', 'ok': None})
            if block == 'journal':
                remote._pending_pairing_path().touch()
            if block == 'changed_binding':
                current = V2Config.load()
                current.remote_access.vibe_cloud.instance_id = 'inst_changed'
                current.save()
                before = paths.get_config_path().read_bytes()
        return seal(key, value, **store)

    published = []
    write = system.write_atomic

    def fail_second(path, data):
        if published:
            raise OSError('fixture')
        write(path, data)
        published.append(path)

    if block == 'failed_write':
        monkeypatch.setattr(system, 'write_atomic', fail_second)
    monkeypatch.setattr(api, 'avault_system_seal', interrupt)
    monkeypatch.setattr(system, '_custody_installed', lambda: block != 'ineligible')
    system.maintain_config_credentials()
    assert bool(reached) == (block != 'ineligible')
    assert bool(published) == (block == 'failed_write')
    assert paths.get_config_path().read_bytes() == before
    assert not list(owner.root.rglob('*.envelope.json'))


