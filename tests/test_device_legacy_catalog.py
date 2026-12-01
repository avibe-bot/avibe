"""Exercise the authorized ASGI Devices handler, not a guessed App/version predicate."""
from contextlib import contextmanager, nullcontext
import sqlite3

import pytest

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
    from tests.test_mobile_health import upload_payload
    store.upload(store.authenticate(paired['credential'],identity), dict(upload_payload(seq=20,names=['steps']),stream='recent'))
    _, _, other = phone(install,'another-installation')
    # This test drives the existing v1 grant writer after the catalog hint:
    # exercise an actual released owner check before the cut, never afterwards.
    current_identity(store)
    from storage.db import get_cached_sqlite_engine
    from storage.models import remote_device_sessions as sessions
    with get_cached_sqlite_engine().begin() as reg:
        reg.execute(sessions.update().where(sessions.c.session_id==viewer[3]).values(expires_at=1,cookie_exp=1))
    src = seal_home()
    monkeypatch.setattr(device_channel_release,'SHIPS_V1',True)
    with device_legacy_health.prepared_health_index(src) as index, devices._live_transaction() as (reg,owner,_,_):
        assert index(reg,owner)
    from tests.test_device_channel_service import candidate
    raw,challenge = candidate()
    with pytest.raises(MobileError):
        devices.issue_link(viewer,owner.instance,{'challenge':challenge})
    signed, viewer, returned = phone(install,'paired-installation')
    assert returned == device
    browser = client(signed)
    def waiting():
        rows = listing(browser)['mine']
        assert {device,other}.issubset({r['id'] for r in rows})
        return [r['id'] for r in rows for f in r.get('functions',[]) if f.get('legacy_health_awaiting_adoption')]
    assert waiting()==[device]
    baseline = listing(browser)
    ordinary = next(r for r in baseline['mine'] if r['id']==device)['functions']
    ordinary = [{k:v for k,v in f.items() if k!='legacy_health_awaiting_adoption'} for f in ordinary]
    assert baseline['health_history'] is True and any(f['kind']=='health' and f['data'] for f in ordinary)
    from storage.device_cutover import CutoverNotReady
    for failure in (sqlite3.OperationalError, OSError, CutoverNotReady):
        reads = []
        real = device_legacy_provider.catalog_store
        @contextmanager
        def fail_final(reg):
            with real(reg) as paired_store:
                class LastReadFails:
                    @contextmanager
                    def transaction(self, **options):
                        reads.append(1)
                        if len(reads)==3:
                            raise failure('third private transaction only')
                        with paired_store.transaction(**options) as private:
                            yield private
                yield LastReadFails()
        with monkeypatch.context() as patch:
            patch.setattr(device_legacy_provider,'catalog_store',fail_final)
            result = listing(browser)
        assert len(reads)==3 and result['health_history'] is True
        assert next(r for r in result['mine'] if r['id']==device)['functions']==ordinary
    with monkeypatch.context() as patch:
        def unreadable(*a,**kw):
            raise MobileError('private_storage_unavailable',503)
        patch.setattr(device_legacy_provider,'catalog_store',unreadable)
        assert waiting()==[] and listing(browser)['health_history'] is None
    with monkeypatch.context() as patch:
        patch.setattr(device_legacy_provider,'catalog_store', lambda reg: nullcontext(None))
        assert waiting()==[] and listing(browser)['health_history'] is False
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
    # An install whose only private store is the channel's own has no released store file. The
    # list read still names the Health link: under the channel that file does not decide it.
    from storage import mobile_store
    with monkeypatch.context() as patch:
        absent = mobile_store.mobile_store_path().with_name('never-created.sqlite3')
        patch.setattr(mobile_store,'mobile_store_path',lambda: absent)
        patch.setattr(device_legacy_provider,'catalog_store',unreadable)
        row = next(r for r in listing(browser)['mine'] if r['id']==device)
        assert [f['on'] for f in row['functions'] if f['kind']=='health']==[True]
