"""Cutover lifecycle controls run on disposable roots, behind both real seals."""
from contextlib import closing
import json
import shutil
import sqlite3
import time
from datetime import datetime, timezone

import pytest

from config.v2_config import V2Config
from tests.fixtures.device_fresh_paired import started_pair
from tests.fixtures.device_moved_home import copy_released_empty_file
from core.handlers import device_schedule_recovery as recovery
from storage import device_cutover as cut, device_health_owner_checks, device_health_registry as registry
from storage.db import get_cached_sqlite_engine
from storage.mobile_store import mobile_store_path
from tests.fixtures.sealed_health_guards import guard_released_calls
from tests.test_binding_reset import pairing_host, reset_host  # noqa: F401
from tests.test_device_health_cleanup import pair_health_install
from tests.test_instance_device_registry import ORIGIN, client, install, login, mock_device_access, sign_out  # noqa: F401
from vibe import binding_reset, ui_server


def add_neighbor(db, mid, instance, ended):
    stamp = datetime.now(timezone.utc).isoformat()
    db.execute('INSERT INTO devices(id,credential_hash,instance_id,owner,name,app_version,metrics,created_at,last_seen,'
               'revoked_at,device_seq) VALUES(?,?,?,?,?,?,?,?,?,?,?)',
               (mid,mid,instance,'irrelevant',mid,'1','["steps"]',stamp,stamp,stamp if ended else None,16))
    db.execute('INSERT INTO health_days VALUES(?,?,?,?,?)',(mid,'steps','2026-11-17','{}',stamp))


def state(store):
    with store.transaction(read_only=True) as db:
        return (dict(db.execute('SELECT id,revoked_at FROM devices')),
                dict(db.execute('SELECT device_id,item FROM health_days')))


def test_sealed_reset_erases_live_and_ended_only_in_authorized_root(reset_host, tagged_device_seed, monkeypatch):
    record, workspace, calls = reset_host
    path = mobile_store_path()
    copy_released_empty_file(tagged_device_seed, path, workspace.parent)
    with closing(sqlite3.connect(path.as_uri() + '?mode=rw', uri=True)) as db, db:
        add_neighbor(db,'live','inst_A',False)
        add_neighbor(db,'ended','inst_old',True)
    with started_pair(monkeypatch, V2Config.load(), test_root=workspace.parent) as source:
        assert source.private == path
        assert set(state(source.mobile_store())[1]) == {'live', 'ended'}
        guard_released_calls(monkeypatch,root_erase=True)
        assert binding_reset._read()['operation'] == record['operation']
        assert binding_reset.resume(open_source=cut.open_paired_source) == {'state':'unpaired'}
        store = source.mobile_store()
        ended, days = state(store)
        assert all(ended.values()) and not days
        with store.transaction(read_only=True) as db:
            assert list(map(tuple,db.execute('SELECT DISTINCT device_seq FROM devices'))) == [(0,)]
            assert db.execute("SELECT count(*) FROM accesses WHERE operation='health.revoke' AND caller='binding-reset'").fetchone()[0] == 1
        assert workspace.read_text() == 'keep' and len(calls) == 1


@pytest.mark.parametrize('action', ['withdraw','signed','deferred'])
def test_signed_catalog_and_exact_cleanup_keep_neighbors(tmp_path, tagged_device_seed, monkeypatch, action):
    released = tagged_device_seed('audited-enrollment')
    home = tmp_path / 'lifecycle-instance'
    shutil.copytree(released, home)
    monkeypatch.setenv('AVIBE_HOME', str(home))
    did = json.loads((released.parent / 'phone.json').read_text())['target']
    install = V2Config.load()
    pair_health_install(install, monkeypatch)
    path = mobile_store_path()
    assert path.is_relative_to(home) and not path.samefile(released / 'state/mobile/mobile.sqlite3')
    with closing(sqlite3.connect(path.as_uri() + '?mode=rw', uri=True)) as db, db:
        (mid, subject), = db.execute('SELECT id,owner_subject FROM devices WHERE revoked_at IS NULL').fetchall()
        assert subject == 'owner'
        assert db.execute("SELECT count(*) FROM accesses WHERE operation='health.read' AND device_id=?", (mid,)).fetchone()[0] == 1
        add_neighbor(db,'other-instance','other',False)
        add_neighbor(db,'ended',install.remote_access.vibe_cloud.instance_id,True)
    with started_pair(monkeypatch, install, test_root=tmp_path) as source:
        assert source.private == path
        store = source.mobile_store()
        admin = client(login(install,'owner','owner'))
        member = client(login(install,'member','member'))
        guard_released_calls(monkeypatch)
        mock_device_access(monkeypatch,{'owner':('owner','owner'),'member':('member','email')})
        path = f'/api/devices/{did}/health'
        before, days = state(store)
        for suffix in ('','/reads'):
            assert member.get(path+suffix,base_url=ORIGIN).status_code == 403
        assert sign_out(member,did+'/health/revoke').status_code == 403
        assert state(store) == (before,days)
        detail = admin.get(path,base_url=ORIGIN)
        assert detail.status_code == 200 and detail.get_json()['function']['data'] == ['steps']
        audit = admin.get(path+'/reads',base_url=ORIGIN)
        assert audit.status_code == 200 and [(r['kind'],r['device_id']) for r in audit.get_json()['items']] == [('healthRead',did)]
        ordinary = member.get('/api/devices/activity',base_url=ORIGIN)
        assert ordinary.status_code == 200 and not any(r['kind']=='healthRead' for r in ordinary.get_json()['items'])
        if action == 'withdraw':
            assert sign_out(admin,did+'/health/revoke').status_code == 200
        elif action == 'signed':
            # The signed SID end commits first; private cleanup can be retried from its exact registry intent.
            original = registry.finish_pending
            with monkeypatch.context() as patch:
                patch.setattr(registry,'finish_pending',lambda *_a,**_kw:True)
                result = sign_out(admin,did+'/sign-out')
            assert result.status_code == 200 and result.get_json()['health_cleanup_pending']
            assert state(store) == (before,days) and registry.finish_pending == original
            registry.maintain(get_cached_sqlite_engine(),time.time(),open_source=cut.open_paired_source)
        else:
            result = sign_out(ui_server.app.test_client(),did+'/sign-out','http://127.0.0.1:5123')
            assert result.status_code == 200 and result.get_json()['health_cleanup_pending']
            assert state(store) == (before,days)
            assert device_health_owner_checks.run_once(V2Config.load,open_source=cut.open_paired_source)
        assert recovery.recover(None,open_source=cut.open_paired_source) == (None,False)
        after, retained = state(store)
        assert after.pop(mid) and before.pop(mid) is None and after == before and retained == days
