"""A signed released pair may commit privately just before the main checkpoint or disconnect."""
import sqlite3

import pytest
from sqlalchemy import select

from core.handlers import devices
from storage import device_health_registry, device_health_source, device_legacy_health, mobile_health_history
from storage.db import get_cached_sqlite_engine
from storage.models import device_health_links
from storage.mobile_store import MobileStore
from tests.fixtures.device_legacy_upgrade import seal_home  # noqa: F401
from tests.test_device_health_cleanup import code_for, install, phone, pair_health_install  # noqa: F401
from tests.test_mobile_health import upload_payload


@pytest.mark.parametrize('seal_home', ['full','slice'], indirect=True)
@pytest.mark.parametrize('disposition', ['committed', 'code_only', 'full_disconnect', 'reserved_only','ties','bad-ticket','bad-extra','bad-sibling','marker','pairing-veto'])
def test_index_exact_private_commit_not_a_reservation(install, seal_home, disposition, monkeypatch):
    from core import device_channel_release
    pair_health_install(install,monkeypatch)
    store = MobileStore()
    _, viewer, device = phone(install, 'old-installation')
    identity, payload = code_for(store,viewer,legacy_initial=True)
    with get_cached_sqlite_engine().begin() as reg:
        assoc = reg.execute(select(device_health_links)).mappings().one()
        mid = assoc['mobile_id']
        if disposition != 'reserved_only':
            paired = store.pair(payload,identity,reserved_device_id=mid)
            store.upload(store.authenticate(paired['credential'],identity),dict(upload_payload(seq=21,names=['steps']),stream='recent'))
        if disposition == 'ties':
            # Same date and instance, different id/digest; a newer enrollment
            # on a different instance cannot displace the entitled phone.
            with store.transaction() as db:
                cols = [r[1] for r in db.execute('PRAGMA table_info(devices)')]
                old = dict(db.execute('SELECT * FROM devices WHERE id=?',(mid,)).fetchone())
                for copy in [{**old,'id':'zz-tie','credential_hash':'f'*64},
                             {**old,'id':'00-other','credential_hash':'e'*64,'instance_id':'other','created_at':'9999'}]:
                    db.execute(f"INSERT INTO devices({','.join(cols)}) VALUES ({','.join(':'+c for c in cols)})",copy)
        if disposition in ('bad-extra','bad-sibling'):
            reg.exec_driver_sql('ALTER TABLE device_health_links ADD COLUMN "future?field" TEXT')
            reg.exec_driver_sql('INSERT INTO device_health_links(mobile_id) VALUES (?)',('sibling',))
            reg.exec_driver_sql('UPDATE device_health_links SET "future?field"=CAST(x\'ff\' AS TEXT) WHERE mobile_id=?',
                                (mid if disposition=='bad-extra' else 'sibling',))
        if disposition == 'bad-ticket':
            reg.exec_driver_sql("UPDATE device_health_links SET ticket_hash=CAST(x'ff' AS TEXT) WHERE mobile_id=?",(mid,))
        if disposition == 'marker':
            reg.exec_driver_sql("INSERT INTO state_meta VALUES (?, '{}','0')",('device.health.disconnect.'+mid,))
        if disposition == 'pairing-veto':
            with store.transaction() as db:
                db.execute("INSERT INTO pairings(code_hash,request_id,instance_id,owner,expires_at) VALUES (?,'old','i','o','0')",
                           (assoc['code_hash'],))
        if disposition in ('code_only', 'full_disconnect'):
            device_health_registry.queue_disconnect(reg, viewer[0], viewer[1], device, sids=[viewer[3]],
                                                     remove_pairing=True, codes_only=disposition=='code_only')
    def evidence():
        with store.transaction(read_only=True) as db:
            return ([tuple(r) for r in db.execute('SELECT id,owner_subject,owner,metrics,device_seq FROM devices ORDER BY id')],
                    [tuple(r) for r in db.execute('SELECT id,owner_subject,owner FROM requests ORDER BY id')],
                    [tuple(r) for r in db.execute('SELECT * FROM health_days')], mobile_health_history.progress(db,mid))
    before = evidence()
    sealed = seal_home()
    monkeypatch.setattr(device_channel_release,'SHIPS_V1',True)
    store = sealed.mobile_store()
    # Remove the live veto: only complete historical evidence can still veto.
    if disposition == 'marker':
        with get_cached_sqlite_engine().begin() as reg:
            reg.exec_driver_sql('DELETE FROM state_meta WHERE key=?',('device.health.disconnect.'+mid,))
    if disposition == 'pairing-veto':
        with store.transaction() as db:
            db.execute('DELETE FROM pairings WHERE code_hash=?',(assoc['code_hash'],))
    if disposition in ('bad-ticket','bad-extra'):
        with get_cached_sqlite_engine().begin() as reg:
            column = 'ticket_hash' if disposition=='bad-ticket' else '"future?field"'
            reg.exec_driver_sql(f'UPDATE device_health_links SET {column}=NULL WHERE mobile_id=?',(mid,))
        with pytest.raises(sqlite3.OperationalError), device_legacy_health.prepared_health_index(sealed) as index, devices._live_transaction() as (reg,owner,now,_):
            index(reg,owner)
        with devices._live_transaction() as (reg,owner,now,_):
            assert device_health_source.current(reg,owner,now).legacy is None
        assert evidence()==before
        return
    with device_legacy_health.prepared_health_index(sealed) as index, devices._live_transaction() as (reg,owner,now,_):
        accepted = index(reg,owner)
        assert accepted is (disposition in ('committed','code_only','ties','bad-sibling'))
        indexed = device_health_source.current(reg,owner,now).legacy
        if accepted:
            assert indexed['mobile'] == mid and indexed['device'] == device
        else:
            assert indexed is None
    assert evidence() == before
