"""Exercise the authorized ASGI Devices handler, not a guessed App/version predicate."""
from contextlib import contextmanager, nullcontext
import json
import sqlite3
from types import SimpleNamespace

import pytest

from core.handlers import devices
from core.mobile_health_contract import MobileError
from config.v2_config import V2Config
from storage import device_legacy_health, device_legacy_provider
from storage.device_cutover import open_paired_source
from tests.fixtures.device_serving_origin import serving_paired_origin
from tests.test_device_health_cleanup import phone
from tests.test_instance_device_registry import client, listing, mock_device_access


def test_signed_devices_only_marks_the_exact_waiting_source(tagged_device_seed, prepare_moved_device, monkeypatch):
    from vibe import permissions
    phase = 'pair-expired-catalog'
    paired = json.loads((tagged_device_seed(phase).parent / 'phone.json').read_text())
    src = prepare_moved_device(phase)
    install = V2Config.load()
    viewer, device, other = tuple(paired['viewer']), paired['installation'], paired['neighbor']
    mock_device_access(monkeypatch, {'owner': ('owner', 'owner')})
    monkeypatch.setattr(permissions, 'get_current_permissions', lambda cfg: SimpleNamespace(source='live', projection={
        'instance': {'id': cfg.remote_access.vibe_cloud.instance_id},
        'access': {'owner': {'user_id': 'owner', 'email': 'owner@test.invalid'}},
    }))
    with serving_paired_origin(monkeypatch, install):
        with device_legacy_health.prepared_health_index(src) as index, devices._live_transaction() as (reg,owner,_,_):
            assert index(reg,owner)
        from tests.test_device_channel_service import candidate
        raw,challenge = candidate()
        with pytest.raises(MobileError) as expired:
            devices.issue_paired_link(viewer,owner.instance,{'challenge':challenge})
        assert (expired.value.status, expired.value.code) == (403, 'instance_not_eligible')
        signed, viewer, returned = phone(install,'test-iphone')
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
                        def open_reader(self, timeout):
                            reads.append(1)
                            if len(reads)==3:
                                raise failure('third private transaction only')
                            return paired_store.open_reader(timeout)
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
        code = devices.issue_paired_link(viewer,owner.instance,{'challenge':challenge})['code']
        adopted = devices.redeem_link({'code': code, 'credential': raw}, paired['credential'], open_source=open_paired_source)
        assert adopted['device_id'] == device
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
