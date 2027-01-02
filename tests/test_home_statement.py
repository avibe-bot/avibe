"""Contracts missing from existing three-credential and unsigned-offer tests."""

import base64
import json
import logging
import time
from pathlib import Path

import pytest

from config.credential_fields import HOME_SIGNING_KEY
from config.v2_config import V2Config, config_file_lock
from tests.fixtures.make_home_statement_cases import cases
from tests.test_direct_lifecycle import FakeCertificateClient, FakeSupervisor, _config, _owner, _permission, _ready, _wait, reports  # noqa: F401
from tests.test_system_secrets import custody  # noqa: F401
from vibe import api, direct_lifecycle, direct_rendezvous, home_signing, remote_access, remote_rebind, system_secrets
from vibe.direct_rendezvous import DirectEndpoint, DirectRendezvous
from vibe.home_statement import Statement, verify

TLS = 'A' * 43
PENDING = base64.urlsafe_b64encode(bytes(range(32))).decode().rstrip('=')
KEY = HOME_SIGNING_KEY.key


def test_shared_vectors_distinguish_time_from_invalidity():
    vectors = json.loads((Path(__file__).parent / 'fixtures/home_statement_cases.json').read_text())
    assert vectors == cases()
    for row in vectors:
        result = verify(row['statement'], public_key=row['public_key'], instance_id=row['instance_id'], now=row['now'])
        assert (result.time if result else 'invalid') == row['result'], row['name']
        if result:
            assert result.fields.endpoint_id == 'ab' * 32
            assert result.fields.tls_spki_sha256[0] == PENDING


@pytest.mark.parametrize('now', [None, False, True, '1800000000', 1800000000.5, float('nan'), -1, 2**53])
def test_invalid_clock_is_not_a_time_verdict(now):
    row = cases()[0]
    assert verify(row['statement'], public_key=row['public_key'], instance_id=row['instance_id'], now=now) is None


def _cloud():
    return V2Config.load().remote_access.vibe_cloud


def _statement():
    return Statement('instance-one', 'ef' * 32, (TLS,), 100, 86500)


@pytest.fixture
def home(custody):
    store, calls = custody
    system_secrets._write_move_note(0)
    _config(direct=False).save()
    return store, calls


def test_private_value_never_enters_config_diagnostics_logs_or_ordinary_consumers(home, monkeypatch, caplog, tmp_path, capsys):
    store, calls = home
    sealed = []
    seal = api.avault_system_seal

    def capture(key, data, **kwargs):
        sealed.append(data)
        return seal(key, data, **kwargs)

    monkeypatch.setattr(api, 'avault_system_seal', capture)
    monkeypatch.setattr(remote_access, '_resolve_binary', lambda *_: None)
    caplog.set_level(logging.DEBUG)
    home_signing.refresh(_cloud(), None)
    cloud = _cloud()
    assert cloud.home_signing_key_ref == KEY and len(sealed) == 1
    assert store.gc_unreferenced_envelopes(grace_seconds=0) == 0
    signed = home_signing.refresh(cloud, _statement())
    assert verify(signed, public_key=signed['public_key'], instance_id=cloud.instance_id, now=100).fields == _statement()
    assert home_signing.refresh(_cloud(), _statement()) == signed
    calls.clear()
    config = V2Config.load()
    with pytest.raises(KeyError):
        system_secrets.consumer_value(config, KEY)
    from types import SimpleNamespace
    from vibe import cli

    monkeypatch.setattr(remote_access, 'live_direct_status', lambda _: None)
    monkeypatch.setattr(remote_rebind, 'read_state', lambda: (None, None))
    assert cli.cmd_remote_status(SimpleNamespace(json=True)) == 0
    out = capsys.readouterr().out + json.dumps([api.config_to_payload(config), api.config_to_payload(config, include_secrets=True),
                                               remote_access.status(config), signed])
    assert 'home_signing_key' not in out and [KEY] not in calls
    api.save_config({'remote_access': {'vibe_cloud': {'home_signing_key': 'input', 'home_signing_key_ref': None,
                                                      'home_signing_key_generation': '12' * 16}}})
    assert _cloud().home_signing_key_generation == cloud.home_signing_key_generation
    assert home_signing.refresh(_cloud(), _statement()) == signed
    seed, = sealed
    assert len(seed) == 64
    for path in tmp_path.rglob('*'):
        if path.is_file():
            raw = path.read_bytes()
            assert seed not in raw and bytes.fromhex(seed.decode()) not in raw and b'****' + seed[-4:] not in raw
            assert signed['signature'].encode() not in raw
    assert seed.decode() not in caplog.text + out


@pytest.mark.parametrize('reason', ['off', 'wait', 'missing', 'failure'])
def test_no_plaintext_fallback_or_leaked_provider_detail(home, monkeypatch, caplog, reason):
    store, calls = home
    if reason == 'off':
        monkeypatch.setattr(system_secrets, 'REMOTE_ACCESS_SEALING_ENABLED', False)
    elif reason == 'wait':
        system_secrets._write_move_note(int(time.time()) + 300)
    elif reason == 'missing':
        monkeypatch.setattr(api, 'avault_supports_system_secrets', lambda: False)

    def fail(*a, **kw):
        assert reason == 'failure'
        raise ValueError('provider detail')

    monkeypatch.setattr(api, 'avault_system_seal', fail)
    assert home_signing.refresh(_cloud(), _statement()) is None
    assert not calls and not _cloud().home_signing_key_ref and not store.root.exists()
    assert 'provider detail' not in caplog.text


@pytest.mark.parametrize('damage', ['lost', 'denied', 'corrupt'])
def test_failed_signer_does_not_replace_key_or_pause_pairing(home, monkeypatch, caplog, damage):
    store, _ = home
    store.put_and_commit({item.key: 'test-' + item.field for item in system_secrets.REMOTE_FIELDS})
    home_signing.refresh(_cloud(), None)
    cloud = _cloud()
    path = store.path(KEY, cloud.home_signing_key_generation)
    stray = store.path(KEY, 'ab' * 16)
    stray.write_text('sibling')
    if damage == 'lost':
        path.unlink()
    elif damage == 'corrupt':
        path.write_text('broken')
    else:
        unseal = api.avault_system_unseal

        def deny(key, *args, **kwargs):
            if key == KEY:
                raise api.AvaultError('private error')
            return unseal(key, *args, **kwargs)

        monkeypatch.setattr(api, 'avault_system_unseal', deny)
    settings = store.config_path.read_bytes()
    record = store.signer_record.read_bytes()
    envelopes = {p: p.read_bytes() for p in store.signer_envelopes()}
    monkeypatch.setattr(api, 'avault_system_seal', lambda *a, **kw: pytest.fail('unexpected replacement'))
    assert home_signing.refresh(cloud, _statement()) is None
    assert store.config_path.read_bytes() == settings
    assert store.signer_record.read_bytes() == record
    assert {p: p.read_bytes() for p in store.signer_envelopes()} == envelopes
    assert cloud.runtime_credentials()[-1] == 'test-instance_secret'
    assert 'private error' not in caplog.text


def _older_save(store, **changes):
    # The last schema's save drops fields it doesn't declare, including both signing fields.
    data = json.loads(store.config_path.read_bytes())
    cloud = data['remote_access']['vibe_cloud']
    del cloud['home_signing_key_ref'], cloud['home_signing_key_generation']
    cloud.update(changes)
    store.config_path.write_text(json.dumps(data))


@pytest.mark.parametrize('change', [{}, {'instance_id': 'different-instance'}, {'instance_secret': 'new-owner'}])
def test_an_older_save_and_collection_keep_only_the_same_bindings_key(home, change):
    from dataclasses import replace

    store, _ = home
    home_signing.refresh(_cloud(), None)
    old = _cloud()
    pin = home_signing.refresh(old, _statement())['public_key']
    _older_save(store, **change)
    assert store.gc_unreferenced_envelopes(grace_seconds=0) == 0
    assert _cloud().home_signing_key_ref is None
    home_signing.refresh(_cloud(), None)
    cloud = _cloud()
    signed = home_signing.refresh(cloud, replace(_statement(), instance_id=cloud.instance_id))
    assert (signed['public_key'] == pin) is (not change)
    assert (old.home_signing_key_generation == cloud.home_signing_key_generation) is (not change)
    assert list(store.signer_envelopes()) == [store.path(KEY, cloud.home_signing_key_generation)]


def test_interrupted_retirement_removes_the_record_last(home, monkeypatch):
    store, _ = home
    home_signing.refresh(_cloud(), None)
    envelope, = store.signer_envelopes()
    unlink = Path.unlink

    def stop_after_first(path, **kwargs):
        unlink(path, **kwargs)
        if path in (envelope, store.signer_record):
            raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(Path, 'unlink', stop_after_first)
        with pytest.raises(KeyboardInterrupt):
            api.save_config({'remote_access': {'vibe_cloud': {'instance_secret': 'other-owner'}}})
    assert not envelope.exists() and store.signer_record.exists()


def _publish_sibling(store):
    # Reproduce a second generation at the storage boundary without a replacement command.
    prepared = store.prepare({KEY: bytes(32).hex()})
    with config_file_lock(store.config_path):
        config = V2Config.load()
        marker = json.loads(store.signer_record.read_bytes())
        with store.publishing(config, config, prepared):
            marker['generation'] = config.remote_access.vibe_cloud.home_signing_key_generation
            store.signer_record.write_text(json.dumps(marker))
            config.save(store.config_path)


def test_config_wins_after_interruption_between_record_and_save(home, monkeypatch):
    store, _ = home
    home_signing.refresh(_cloud(), None)
    old = _cloud()
    signed = home_signing.refresh(old, _statement())
    snapshot = {}

    def stop_before_save(*args, **kwargs):
        snapshot.update({path: path.read_bytes() for path in [store.signer_record, *store.signer_envelopes()]})
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(V2Config, 'save', stop_before_save)
        with pytest.raises(KeyboardInterrupt):
            _publish_sibling(store)
    # A process exit would have skipped both exception handlers. Replay that disk image.
    for path, data in snapshot.items():
        path.write_bytes(data)
    assert len(list(store.signer_envelopes())) == 2 and _cloud() == old
    assert json.loads(store.signer_record.read_bytes())['generation'] != old.home_signing_key_generation
    home_signing.refresh(_cloud(), None)
    assert json.loads(store.signer_record.read_bytes())['generation'] == old.home_signing_key_generation
    assert list(store.signer_envelopes()) == [store.path(KEY, old.home_signing_key_generation)]
    _older_save(store)
    home_signing.refresh(_cloud(), None)
    assert home_signing.refresh(_cloud(), _statement()) == signed


@pytest.mark.asyncio
async def test_lifecycle_repairs_missing_backup_while_direct_is_off(home, reports, monkeypatch):
    store, _ = home
    home_signing.refresh(_cloud(), None)
    original = store.signer_record.read_bytes()
    store.signer_record.unlink()
    monkeypatch.setattr(direct_lifecycle, 'CONFIG_POLL_INTERVAL_SECONDS', 0.02)
    async with _owner(V2Config.load(), reports, rendezvous=DirectRendezvous(), config_loader=V2Config.load):
        await _wait(store.signer_record.exists)
        assert store.signer_record.read_bytes() == original


def test_restore_after_older_save_removes_stray_sibling(home):
    store, _ = home
    home_signing.refresh(_cloud(), None)
    old = _cloud()
    _older_save(store)
    store.path(KEY, 'ab' * 16).write_text('sibling')
    home_signing.refresh(_cloud(), None)
    assert _cloud() == old
    assert list(store.signer_envelopes()) == [store.path(KEY, old.home_signing_key_generation)]


@pytest.mark.parametrize('fault', ['unseal', 'read', 'unknown_code', 'no_verdict'])
def test_backup_survives_inconclusive_store_result(home, monkeypatch, fault):
    store, _ = home
    home_signing.refresh(_cloud(), None)
    old = _cloud()
    signed = home_signing.refresh(old, _statement())
    envelope = store.path(KEY, old.home_signing_key_generation)
    _older_save(store)
    store.path(KEY, 'ab' * 16).write_text('sibling')
    settings = store.config_path.read_bytes()
    record = store.signer_record.read_bytes()
    envelopes = {p: p.read_bytes() for p in store.signer_envelopes()}
    monkeypatch.setattr(api, 'avault_system_seal', lambda *a, **kw: pytest.fail('unexpected replacement'))
    unseal, read = api.avault_system_unseal, system_secrets.read_snapshot
    attempts = []

    def fail_unseal(key, *args, **kwargs):
        if key == KEY:
            attempts.append(key)
            if fault == 'unknown_code':
                raise api.AvaultSystemEnvelopeError('unknown_code')
            raise api.AvaultError('unavailable')
        return unseal(key, *args, **kwargs)

    def fail_read(path, **kwargs):
        if path == envelope:
            attempts.append(KEY)
            raise OSError('unavailable')
        return read(path, **kwargs)

    def no_verdict(items):
        attempts.extend(item['key'] for item in items)
        return []

    with monkeypatch.context() as patch:
        if fault == 'read':
            patch.setattr(system_secrets, 'read_snapshot', fail_read)
        elif fault == 'no_verdict':
            patch.setattr(system_secrets, '_unseal', no_verdict)
        else:
            patch.setattr(api, 'avault_system_unseal', fail_unseal)
        assert home_signing.refresh(_cloud(), _statement()) is None
    assert attempts == [KEY]
    assert store.config_path.read_bytes() == settings
    assert store.signer_record.read_bytes() == record
    assert {p: p.read_bytes() for p in store.signer_envelopes()} == envelopes
    home_signing.refresh(_cloud(), None)
    assert _cloud() == old and home_signing.refresh(_cloud(), _statement()) == signed
    assert list(store.signer_envelopes()) == [envelope]


def test_restore_rechecks_envelope_after_open_before_saving(home, monkeypatch):
    store, _ = home
    home_signing.refresh(_cloud(), None)
    old = _cloud()
    _older_save(store)
    settings = store.config_path.read_bytes()
    record = store.signer_record.read_bytes()
    envelope = store.path(KEY, old.home_signing_key_generation)
    backup = home_signing._backup

    def retire_after_open(*args):
        generation = backup(*args)
        if generation == old.home_signing_key_generation:
            envelope.unlink()
        return generation

    with monkeypatch.context() as patch:
        patch.setattr(home_signing, '_backup', retire_after_open)
        patch.setattr(api, 'avault_system_seal', lambda *a, **kw: pytest.fail('unexpected replacement'))
        home_signing.refresh(_cloud(), None)
    assert not envelope.exists() and not list(store.signer_envelopes())
    assert store.config_path.read_bytes() == settings and store.signer_record.read_bytes() == record
    home_signing.refresh(_cloud(), None)
    assert _cloud().home_signing_key_generation != old.home_signing_key_generation
    assert home_signing.refresh(_cloud(), _statement()) is not None


@pytest.mark.parametrize('damage', ['orphan', 'missing', 'unreadable', 'bad_record'])
def test_no_config_name_or_usable_backup_starts_fresh(home, damage):
    store, _ = home
    home_signing.refresh(_cloud(), None)
    old = _cloud()
    envelope = store.path(KEY, old.home_signing_key_generation)
    _older_save(store)
    if damage == 'missing':
        envelope.unlink()
    elif damage == 'unreadable':
        envelope.write_text('damaged')
    elif damage == 'bad_record':
        store.signer_record.write_text('damaged')
    else:
        store.signer_record.unlink()  # Earlier retirement interrupted before deleting the envelope.
    home_signing.refresh(_cloud(), None)
    current = _cloud().home_signing_key_generation
    assert current and current != old.home_signing_key_generation
    assert list(store.signer_envelopes()) == [store.path(KEY, current)]
    assert json.loads(store.signer_record.read_bytes())['generation'] == current
    assert home_signing.refresh(_cloud(), _statement()) is not None


@pytest.mark.parametrize('generation', [123, 'ab' * 16])
def test_partial_or_wrong_type_name_never_generates_a_key(home, monkeypatch, generation):
    store, _ = home
    home_signing.refresh(_cloud(), None)
    _older_save(store, home_signing_key_generation=generation)
    monkeypatch.setattr(api, 'avault_system_seal', lambda *a, **kw: pytest.fail('unexpected replacement'))
    assert home_signing.refresh(_cloud(), _statement()) is None
    assert _cloud().home_signing_key_ref is None


def test_sealed_handover_retires_every_signer_but_settings_and_routine_rotations_keep_it(home):
    store, _ = home
    values = {item.field: 'test-' + item.field for item in system_secrets.REMOTE_FIELDS}
    store.put_and_commit({item.key: values[item.field] for item in system_secrets.REMOTE_FIELDS})
    home_signing.refresh(_cloud(), None)
    cloud = _cloud()
    assert cloud.instance_secret_ref and cloud.home_signing_key_ref
    api.save_config({'remote_access': {'vibe_cloud': {'direct': True}}})
    assert _cloud().home_signing_key_generation == cloud.home_signing_key_generation
    for name in ('session_secret', 'tunnel_token'):
        store.put_and_commit({getattr(cloud, name + '_ref'): 'next-' + name})
        assert _cloud().home_signing_key_generation == cloud.home_signing_key_generation
    extra = store.path(KEY, 'af' * 16)
    extra.write_text('retired')
    damaged = V2Config.load()
    damaged.remote_access.vibe_cloud.home_signing_key_ref = 'damaged'
    damaged.save()
    values['instance_secret'] = 'successor'
    ready = store.prepare({item.key: values[item.field] for item in system_secrets.REMOTE_FIELDS})
    api.save_config({'remote_access': {'vibe_cloud': values}}, _pairing_handover='new', _pairing_prepared=ready)
    assert _cloud().home_signing_key_generation is None
    assert not store.signer_record.exists() and not list(store.signer_envelopes())


def test_publication_checks_the_signed_bytes_against_the_requested_fields(home, monkeypatch):
    from dataclasses import replace

    home_signing.refresh(_cloud(), None)
    sign = Statement.sign
    # Even a valid signature over a different endpoint must not accompany this offer.
    monkeypatch.setattr(Statement, 'sign', lambda fields, key: sign(replace(fields, endpoint_id='cd' * 32), key))
    assert home_signing.refresh(_cloud(), _statement()) is None


def test_binding_replacement_drops_signer_and_stale_writer_cannot_bring_it_back(home):
    store, _ = home
    home_signing.refresh(_cloud(), None)
    old = _cloud()
    old_wire = home_signing.refresh(old, _statement())
    api.save_config({'remote_access': {'vibe_cloud': {'instance_secret': 'other-owner'}}})
    assert _cloud().home_signing_key_ref is None
    assert not store.path(KEY, old.home_signing_key_generation).exists()
    assert home_signing.refresh(old, _statement()) is None
    assert not store.signer_record.exists() and not list(store.signer_envelopes())
    home_signing.refresh(_cloud(), None)
    assert home_signing.refresh(_cloud(), _statement())['public_key'] != old_wire['public_key']


def test_refresh_retires_old_envelope_after_interruption_after_commit(home, monkeypatch):
    store, _ = home
    home_signing.refresh(_cloud(), None)
    old, = store.signer_envelopes()
    original = V2Config.save

    def interrupt(*args, **kwargs):
        original(*args, **kwargs)
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(V2Config, 'save', interrupt)
        with pytest.raises(KeyboardInterrupt):
            _publish_sibling(store)
    current = _cloud().home_signing_key_generation
    assert old != store.path(KEY, current)
    assert set(store.signer_envelopes()) == {old, store.path(KEY, current)}
    assert home_signing.refresh(_cloud(), _statement()) is not None
    assert json.loads(store.signer_record.read_bytes())['generation'] == current
    assert list(store.signer_envelopes()) == [store.path(KEY, current)]


class _Transport(FakeSupervisor):
    async def start(self):
        self.running = True
        self.publish('e' * 64)

    def publish(self, endpoint):
        self.endpoint_id = endpoint
        self.rendezvous.publish(DirectEndpoint(endpoint, ('192.168.1.1:1234',)))


@pytest.mark.asyncio
async def test_lifecycle_creates_while_off_and_refreshes_in_memory_on_every_input(home, reports, monkeypatch):
    config = V2Config.load()
    rv = DirectRendezvous(lambda: time.time())
    monkeypatch.setattr(direct_rendezvous, 'rendezvous', rv)
    monkeypatch.setattr(direct_lifecycle, 'CONFIG_POLL_INTERVAL_SECONDS', 0.02)
    cert = FakeCertificateClient([_ready(public_key_fingerprint=TLS)])
    async with _owner(config, reports, cert=cert, rendezvous=rv, supervisor_type=_Transport, config_loader=V2Config.load) as (owner, *_):
        await _wait(lambda: _cloud().home_signing_key_ref == KEY)
        assert direct_rendezvous.current_home_statement() is None
        config = V2Config.load()
        config.remote_access.vibe_cloud.direct = True
        config.save()
        await _wait(lambda: owner._config.remote_access.vibe_cloud.direct)
        await _permission(owner, config)
        await _wait(rv.home_statement)
        wire = direct_rendezvous.current_home_statement()
        pin = wire['public_key']

        async def current(endpoint, tls):
            await _wait(rv.home_statement)
            offer = rv.offer(instance_id='instance-one', hostname='alice-app.avibe.bot', subject='s', client_endpoint_id='c' * 64)
            assert offer['home_statement'] == rv.home_statement()
            checked = verify(offer['home_statement'], public_key=pin, instance_id='instance-one', now=int(time.time()))
            assert checked.time == 'in_time' and checked.fields.tls_spki_sha256 == tls
            assert checked.fields.endpoint_id == offer['endpoint']['id'] == endpoint
            assert checked.fields.expires_at - checked.fields.issued_at == 86400
            return checked.fields

        first = await current('e' * 64, (TLS,))
        owner._supervisor.publish('f' * 64)
        assert not rv.home_statement()
        await current('f' * 64, (TLS,))
        await owner._accept_certificate(owner._generation, _ready(public_key_fingerprint=TLS, pending_key_fingerprint=PENDING))
        await current('f' * 64, (TLS, PENDING))
        await owner._accept_certificate(owner._generation, _ready(public_key_fingerprint=PENDING, reload_required=True))
        await current('f' * 64, (PENDING,))
        _publish_sibling(home[0])
        await _wait(lambda: rv.home_statement() and rv.home_statement()['public_key'] != pin)
        pin = rv.home_statement()['public_key']
        await current('f' * 64, (PENDING,))
        future = first.issued_at + 85000
        monkeypatch.setattr(time, 'time', lambda: future)
        owner._home_retry = 0
        await _wait(lambda: rv.home_statement() and verify(rv.home_statement(), public_key=pin, instance_id='instance-one', now=future).fields.issued_at == future)
    assert not rv.home_statement()
