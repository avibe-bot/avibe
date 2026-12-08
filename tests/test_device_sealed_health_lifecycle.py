"""Cutover lifecycle controls run on disposable roots, behind both real seals."""
from contextlib import closing
import json
import os
import shutil
import sqlite3
import time
from datetime import datetime, timezone

import pytest

from config import paths
from config.v2_config import V2Config, config_file_lock
from tests.fixtures.device_fresh_paired import started_pair
from tests.fixtures.device_serving_origin import serving_paired_origin
from core.handlers import device_schedule_recovery as recovery
from storage import device_cutover as cut, device_health_owner_checks, device_health_registry as registry
from storage.db import get_cached_sqlite_engine
from storage.mobile_store import mobile_store_path
from tests.fixtures.sealed_health_guards import guard_released_calls
from tests.test_binding_reset import pairing_host, released_paired_reset_base  # noqa: F401
from tests.test_device_health_cleanup import pair_health_install
from tests.test_instance_device_registry import ORIGIN, client, install, login, mock_device_access, sign_out  # noqa: F401
from vibe import binding_admission as gate, binding_reset, desktop_local_instance as local, ui_server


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


@pytest.mark.no_sqlite_template
def test_sealed_reset_erases_live_and_ended_only_in_authorized_root(released_paired_reset_base, monkeypatch):
    cfg, workspace, calls = released_paired_reset_base
    path = mobile_store_path()
    with closing(sqlite3.connect(path.as_uri() + '?mode=rw', uri=True)) as db, db:
        add_neighbor(db,'live','inst_A',False)
        add_neighbor(db,'ended','inst_old',True)
    with started_pair(monkeypatch, cfg, test_root=workspace.parent) as source:
        assert source.private == path
        before_devices, before_days = state(source.mobile_store())
        assert before_devices['live'] is None and before_devices['ended'] is not None
        assert set(before_days) == {'live', 'ended'}
    with gate.admitted('reset'), config_file_lock():
        record = binding_reset._seal(cfg)
    guard_released_calls(monkeypatch, root_erase=True)
    assert binding_reset._read()['operation'] == record['operation']
    assert binding_reset.resume(open_source=cut.open_paired_source) == {'state': 'unpaired'}
    assert not os.path.lexists(path) and not os.path.lexists(path.parent)
    assert not list(path.parent.parent.glob('.device-retired-*'))
    with pytest.raises(cut.CutoverNotReady):
        source.mobile_store()
    with get_cached_sqlite_engine().connect() as reg:
        reg.exec_driver_sql('BEGIN')
        with pytest.raises(cut.CutoverNotReady):
            cut.open_paired_source(reg)
    with started_pair(monkeypatch, V2Config.load(), test_root=workspace.parent) as next_source:
        assert next_source.private is None and next_source.existing_store() is None
        assert path.is_dir() and not path.is_file()
        ended, days = state(next_source.mobile_store(create=True))
        assert ended == {} and days == {}
    assert not gate.reset_in_progress()
    assert local._installation_id() is None and not V2Config.load().remote_access.vibe_cloud.instance_id
    assert workspace.read_text() == 'keep' and len(calls) == 1


@pytest.mark.parametrize('action', ['withdraw','signed','deferred'])
def test_signed_catalog_and_exact_cleanup_keep_neighbors(tmp_path, tagged_device_seed, monkeypatch, action):
    released = tagged_device_seed('audited-enrollment')
    home = tmp_path / 'lifecycle-instance'
    shutil.copytree(released, home)
    monkeypatch.setenv('AVIBE_HOME', str(home))
    did = json.loads((released.parent / 'phone.json').read_text())['target']
    install = V2Config.load()
    path = mobile_store_path()
    assert path.is_relative_to(home) and not path.samefile(released / 'state/mobile/mobile.sqlite3')
    with closing(sqlite3.connect(path.as_uri() + '?mode=rw', uri=True)) as db, db:
        (mid, subject), = db.execute('SELECT id,owner_subject FROM devices WHERE revoked_at IS NULL').fetchall()
        assert subject == 'owner'
        assert db.execute("SELECT count(*) FROM accesses WHERE operation='health.read' AND device_id=?", (mid,)).fetchone()[0] == 1
        add_neighbor(db,'other-instance','other',False)
        add_neighbor(db,'ended',install.remote_access.vibe_cloud.instance_id,True)
    with serving_paired_origin(monkeypatch, install):
        pair_health_install(install, monkeypatch)
        with closing(sqlite3.connect(paths.get_sqlite_state_path().as_uri() + '?mode=ro', uri=True)) as reg:
            reg.execute('BEGIN')
            cut.require_completed_main(reg)
            source = cut.open_paired_source(reg)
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
