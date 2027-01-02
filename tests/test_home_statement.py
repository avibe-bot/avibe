"""Contracts missing from existing three-credential and unsigned-offer tests."""

import base64
import json
import logging
import time
from pathlib import Path

import pytest

from config.credential_fields import HOME_SIGNING_KEY
from config.v2_config import V2Config
from tests.fixtures.make_home_statement_cases import cases
from tests.test_direct_lifecycle import FakeCertificateClient, FakeSupervisor, _config, _owner, _permission, _ready, _wait, reports  # noqa: F401
from tests.test_system_secrets import custody  # noqa: F401
from vibe import api, direct_lifecycle, direct_rendezvous, home_signing, local_caller, remote_access, remote_rebind, system_secrets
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


def test_private_value_never_enters_config_diagnostics_logs_or_ordinary_consumers(home, monkeypatch, caplog, tmp_path):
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
    out = json.dumps([api.config_to_payload(config), remote_access.status(config), signed])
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
    assert home_signing.refresh(cloud, _statement()) is None
    assert _cloud().home_signing_key_generation == cloud.home_signing_key_generation
    assert cloud.runtime_credentials()[-1] == 'test-instance_secret'
    assert 'private error' not in caplog.text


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
    assert not home_signing._create(store, old)
    home_signing.refresh(_cloud(), None)
    assert home_signing.refresh(_cloud(), _statement())['public_key'] != old_wire['public_key']


def test_only_the_person_at_the_terminal_can_replace_the_key(home, monkeypatch, capsys):
    home_signing.refresh(_cloud(), None)
    old = _cloud().home_signing_key_generation
    monkeypatch.setattr('builtins.input', lambda _: pytest.fail('unexpected prompt'))
    monkeypatch.setattr(remote_rebind, '_interactive', lambda: False)
    assert home_signing.new_key() == 1
    monkeypatch.setattr(remote_rebind, '_interactive', lambda: True)
    monkeypatch.setattr(local_caller, 'agent_at_terminal', lambda: True)
    assert home_signing.new_key() == 1

    def gone():
        raise local_caller.CallerGone()

    monkeypatch.setattr(local_caller, 'agent_at_terminal', gone)
    assert home_signing.new_key() == 1
    monkeypatch.setattr(local_caller, 'agent_at_terminal', lambda: False)
    monkeypatch.setattr('builtins.input', lambda _: 'new key')
    assert home_signing.new_key() == 1 and _cloud().home_signing_key_generation == old
    monkeypatch.setattr('builtins.input', lambda _: 'NEW KEY')
    assert home_signing.new_key() == 0 and _cloud().home_signing_key_generation != old
    assert 'This computer has a new key.' in capsys.readouterr().out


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
        assert home_signing._create(home[0], _cloud())
        await _wait(lambda: rv.home_statement() and rv.home_statement()['public_key'] != pin)
        pin = rv.home_statement()['public_key']
        await current('f' * 64, (PENDING,))
        future = first.issued_at + 85000
        monkeypatch.setattr(time, 'time', lambda: future)
        owner._home_retry = 0
        await _wait(lambda: rv.home_statement() and verify(rv.home_statement(), public_key=pin, instance_id='instance-one', now=future).fields.issued_at == future)
    assert not rv.home_statement()
