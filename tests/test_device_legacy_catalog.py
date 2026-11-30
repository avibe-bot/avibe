"""Exercise the authorized ASGI Devices handler, not a guessed App/version predicate."""
from contextlib import contextmanager, nullcontext

from core.handlers import devices
from core.mobile_health_contract import MobileError
from storage import device_health_registry, device_legacy_health, device_legacy_provider
from tests.test_device_health_cleanup import install, phone  # noqa: F401
from tests.test_device_health_consent import phones  # noqa: F401
from tests.test_device_legacy_cut import sealed_fixture
from tests.test_instance_device_registry import client, listing


def test_signed_devices_only_marks_the_exact_waiting_source(phones, install, tmp_path, monkeypatch):
    store, add = phones
    signed, viewer, device = phone(install,'paired-installation')
    identity = dict(id=install.remote_access.vibe_cloud.instance_id, name='Fixture', owner='owner@test.invalid', owner_subject='owner')
    request,_ = store.create_request('health.connect', identity, names=['steps'])
    code = device_health_registry.issue_pairing(store, request['id'], identity, viewer)['pairing_code']
    paired = device_health_registry.pair(store, dict(pairing_code=code, device_name='iPhone',platform='ios',
                                         app_version='1',metrics=['steps'],installation_id='paired-installation'),identity)
    other = add('owner','another-installation')
    src = sealed_fixture(tmp_path)
    with devices._live_transaction() as (reg,owner,_,_):
        assert device_legacy_health.index_health(src,reg,owner)
    @contextmanager
    def provider(reg):
        assert reg.connection.driver_connection.in_transaction
        yield src.existing_store()
    monkeypatch.setattr(device_legacy_provider,'catalog_store',provider)
    browser = client(signed)
    def waiting():
        rows = listing(browser)['mine']
        assert {device,other.device}.issubset({r['id'] for r in rows})
        return [r['id'] for r in rows for f in r.get('functions',[]) if f.get('legacy_health_awaiting_adoption')]
    assert waiting()==[device]
    with monkeypatch.context() as patch:
        def unreadable(*a,**kw):
            raise MobileError('private_storage_unavailable',503)
        patch.setattr(device_legacy_provider,'catalog_store',unreadable)
        assert waiting()==[] and listing(browser)['health_history'] is None
    with monkeypatch.context() as patch:
        patch.setattr(device_legacy_provider,'catalog_store', lambda reg: nullcontext(None))
        assert waiting()==[] and listing(browser)['health_history'] is False
    from tests.test_device_channel_service import candidate
    raw,challenge = candidate()
    code = devices.issue_link(viewer,owner.instance,{'challenge':challenge})['code']
    devices.redeem_link({'code':code,'credential':raw},paired['credential'])
    assert waiting()==[]
