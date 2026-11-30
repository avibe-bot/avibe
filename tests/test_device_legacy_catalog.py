"""Exercise the authorized ASGI Devices handler, not a guessed App/version predicate."""
from core.handlers import devices
from core.mobile_health_contract import MobileError
from storage import device_legacy_health, device_legacy_provider
from tests.test_device_health_cleanup import install, phone  # noqa: F401
from tests.test_device_health_consent import phones  # noqa: F401
from tests.test_device_health_publication import legacy_phone
from tests.test_device_legacy_cut import sealed_fixture
from tests.test_instance_device_registry import client, listing
from types import SimpleNamespace


def test_signed_devices_only_marks_the_exact_waiting_source(phones, install, tmp_path, monkeypatch):
    store, add = phones
    signed, viewer, device = phone(install,'paired-installation')
    paired,_ = legacy_phone(store,SimpleNamespace(viewer=viewer))
    other = add('owner','another-installation')
    src = sealed_fixture(tmp_path)
    with devices._live_transaction() as (reg,owner,_,_):
        assert device_legacy_health.index_health(src,reg,owner)
    def provider(reg,*,create=False):
        assert not create and reg.connection.driver_connection.in_transaction
        return src.mobile_store()
    monkeypatch.setattr(device_legacy_provider,'serving_store',provider)
    browser = client(signed)
    def waiting():
        rows = listing(browser)['mine']
        assert {device,other.device}.issubset({r['id'] for r in rows})
        return [r['id'] for r in rows for f in r.get('functions',[]) if f.get('legacy_health_awaiting_adoption')]
    assert waiting()==[device]
    with monkeypatch.context() as patch:
        def unreadable(*a,**kw):
            raise MobileError('private_storage_unavailable',503)
        patch.setattr(device_legacy_provider,'serving_store',unreadable)
        assert waiting()==[]
    from tests.test_device_channel_service import candidate
    raw,challenge = candidate()
    code = devices.issue_link(viewer,owner.instance,{'challenge':challenge})['code']
    devices.redeem_link({'code':code,'credential':raw},paired['credential'])
    assert waiting()==[]
