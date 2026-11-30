"""A signed released pair may commit privately just before the main checkpoint or disconnect."""
import pytest
from sqlalchemy import select

from core.handlers import devices
from storage import device_health_registry, device_health_source, device_legacy_health, mobile_health_history
from storage.db import get_cached_sqlite_engine
from storage.models import device_health_links
from tests.test_device_health_cleanup import code_for, install  # noqa: F401
from tests.test_device_health_consent import phones  # noqa: F401
from tests.test_device_legacy_cut import sealed_fixture
from tests.test_mobile_health import upload_payload


@pytest.mark.parametrize('disposition', ['committed', 'code_only', 'full_disconnect', 'reserved_only'])
def test_index_exact_private_commit_not_a_reservation(phones, tmp_path, disposition):
    store, add = phones
    p = add('owner', 'old-installation')
    identity, payload = code_for(store,p.viewer,legacy_initial=True)
    with get_cached_sqlite_engine().begin() as reg:
        assoc = reg.execute(select(device_health_links)).mappings().one()
        mid = assoc['mobile_id']
        if disposition != 'reserved_only':
            paired = store.pair(payload,identity,reserved_device_id=mid)
            store.upload(store.authenticate(paired['credential'],identity),dict(upload_payload(seq=21,names=['steps']),stream='recent'))
        if disposition in ('code_only', 'full_disconnect'):
            device_health_registry.queue_disconnect(reg, p.viewer[0], p.viewer[1], p.device, sids=[p.viewer[3]],
                                                     remove_pairing=True, codes_only=disposition=='code_only')
    def evidence():
        with store.transaction(read_only=True) as db:
            return ([tuple(r) for r in db.execute('SELECT id,owner_subject,owner,metrics,device_seq FROM devices ORDER BY id')],
                    [tuple(r) for r in db.execute('SELECT id,owner_subject,owner FROM requests ORDER BY id')],
                    [tuple(r) for r in db.execute('SELECT * FROM health_days')], mobile_health_history.progress(db,mid))
    before = evidence()
    sealed = sealed_fixture(tmp_path)
    with devices._live_transaction() as (reg,owner,now,_):
        accepted = device_legacy_health.index_health(sealed,reg,owner)
        assert accepted is (disposition in ('committed','code_only'))
        indexed = device_health_source.current(reg,owner,now).legacy
        if accepted:
            assert indexed['mobile'] == mid and indexed['device'] == p.device
        else:
            assert indexed is None
    assert evidence() == before
