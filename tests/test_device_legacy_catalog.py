"""Exercise the authorized ASGI Devices handler, not a guessed App/version predicate."""
from contextlib import nullcontext

from core.handlers import devices
from core.mobile_health_contract import MobileError
from storage import device_health_registry, device_legacy_health, device_legacy_provider
from storage.mobile_store import MobileStore
from tests.test_device_health_cleanup import install, phone, pair_health_install  # noqa: F401
from tests.fixtures.device_legacy_upgrade import seal_home  # noqa: F401
from tests.test_instance_device_registry import client, listing


def test_signed_devices_only_marks_the_exact_waiting_source(install, seal_home, monkeypatch):
    from core import device_channel_release
    from core.handlers.mobile_health import current_identity
    pair_health_install(install,monkeypatch)
    store = MobileStore()
    signed, viewer, device = phone(install,'paired-installation')
    identity = dict(id=install.remote_access.vibe_cloud.instance_id, name='Fixture', owner='owner@test.invalid', owner_subject='owner')
    request,_ = store.create_request('health.connect', identity, names=['steps'])
    code = device_health_registry.issue_pairing(store, request['id'], identity, viewer)['pairing_code']
    paired = device_health_registry.pair(store, dict(pairing_code=code, device_name='iPhone',platform='ios',
                                         app_version='1',metrics=['steps'],installation_id='paired-installation'),identity)
    _, _, other = phone(install,'another-installation')
    # This test drives the existing v1 grant writer after the catalog hint:
    # exercise an actual released owner check before the cut, never afterwards.
    current_identity(store)
    src = seal_home()
    monkeypatch.setattr(device_channel_release,'SHIPS_V1',True)
    with devices._live_transaction() as (reg,owner,_,_):
        assert device_legacy_health.index_health(src,reg,owner)
    browser = client(signed)
    def waiting():
        rows = listing(browser)['mine']
        assert {device,other}.issubset({r['id'] for r in rows})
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
    from storage.device_cutover import open_paired_source
    from storage.device_health_consent import _HealthWriter
    import time
    with devices._live_transaction() as (reg,owner,_,_):
        adopted_store = open_paired_source(reg).mobile_store()
        with adopted_store.transaction() as private:
            _HealthWriter(reg,private,adopted_store,owner,time.time()).adopt(code,raw,paired['credential'])
    assert waiting()==[]
    # A lost optional private projection must not remove the independently
    # published grant from the authorized phone's existing functions.
    with monkeypatch.context() as patch:
        patch.setattr(device_legacy_provider,'catalog_store',unreadable)
        row = next(r for r in listing(browser)['mine'] if r['id']==device)
        assert [f['on'] for f in row['functions'] if f['kind']=='health']==[True]
