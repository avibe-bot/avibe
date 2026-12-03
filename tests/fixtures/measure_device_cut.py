"""Explicit isolated-runner exercise, not collected by the ordinary pytest suite.

See docs/plans/device-cut-capacity.md. Generates only synthetic inputs in the
runner's test-owned home. This records samples, not conservative upper bounds.
"""
from __future__ import annotations

from contextlib import closing, ExitStack
from dataclasses import asdict
import json
import os
from pathlib import Path
import sqlite3
import threading
import time

import pytest


def _main_input(db,count,private_rows,width):
    stamp = '2030-01-01T00:00:00.000Z'
    for i in range(count):
        key = f'{i:08x}'.ljust(width,'x')
        session, op, alias = 's'+key, 'o'+key, 'p'+key
        rid,run = f'mreq_{i:032x}', f'{i:032x}'
        db.execute('INSERT INTO agent_sessions(id,agent_backend,agent_variant,session_anchor,native_session_id,status,'
                   "created_at,updated_at,metadata_json) VALUES (?,'fixture','fixture',?,?,?,'0','0','{}')",
                   (session,session,session,'archived' if i%4==1 else 'active'))
        db.execute('INSERT INTO remote_device_sessions(session_id,binding,subject,email,login_role,device_id,identity_source,'
                   'kind,schedule_alias,signed_in_at,last_active_at,cookie_exp,expires_at) '
                   "VALUES (?,?, 'owner','fixture@example.invalid','owner',?,'installation','iphone_app',?,0,0,1,1)",
                   ('r'+key,key,key,alias))
        db.execute('INSERT INTO system_schedule_operations(operation_id,schema_version,session_id,instance_id,kind,title,'
                   "fire_at,time_zone,bound_device_id,created_at,updated_at) VALUES (?,1,?,'inst','alarm',?,?,'UTC',?,?,?)",
                   (op,session,key,stamp,alias,stamp,stamp))
        req = f'ssr_{i:032x}'
        settled = i%2==1
        receipt = dict(contract=1,requestId=req,operationId=op,kind='alarm',state='scheduled',systemIdentifier='os'+key,
                       fireAt=stamp,timeZone='UTC',authorization='authorized',error=None)
        db.execute('INSERT INTO system_schedule_attempts(operation_id,action,generation,attempt_key,purpose,request_id,'
                   'instance_id,device_id,lease_token,claim_state,terminal_state,deadline,created_at,updated_at,receipt_json) '
                   "VALUES (?,'create',1,?,'user',?,'inst',?,?,?,?,?,?,?,?)",
                   (op,op,req,alias,'lease'+key if settled else None,'settled' if settled else 'pending',
                    'scheduled' if settled else None,stamp,stamp,stamp,json.dumps(receipt) if settled else None))
        db.execute('INSERT INTO device_schedule_links(operation_id,registry_binding,registry_subject,registry_device,'
                   "registry_activity_id) VALUES (?,?,'owner',?,?)",(op,key,key,i+1))
        if i<private_rows:
            if i%4==2:
                db.execute("INSERT INTO state_meta(key,value_json,updated_at) VALUES (?,'true','0')",('device.health.disconnect.'+str(i),))
            db.execute("INSERT INTO device_health_links(mobile_id,binding,subject,device_id,linked_at) VALUES (?,?,'owner',?,'0')",
                       (str(i),key,key))
            # Two distinct answers to the same request, versus one matching both arms.
            for run_id in ([run,'other'+key] if i%4==0 else [run] if i%4==1 else []):
                db.execute('INSERT INTO agent_runs(id,run_type,status,source_kind,source_actor,session_id,cancel_requested,'
                           "created_at,updated_at,metadata_json) VALUES (?,'agent_run','failed','callback',?,?,0,'0','0','{}')",
                           (run_id,'mobile:'+rid,session))


def test_measure_device_cut(tmp_path, monkeypatch):
    if os.environ.get('DEVICE_CAPACITY_RUNNER') != 'isolated':
        pytest.skip('requires dedicated disposable capacity pools')
    from config import paths
    from storage import device_cut_space_inputs as sizing, device_cutover as cut, device_legacy_attach, device_legacy_notice
    from storage.db import get_cached_sqlite_engine
    from storage.device_cutover_admission import CutoverUILease
    from storage.importer import ensure_sqlite_state
    from storage.mobile_store import MobileStore, _SCHEMA
    from tests.fixtures.cutover_admission import admitted, seal_main
    from vibe import runtime

    mode = os.environ['DEVICE_JOURNAL']
    shape = os.environ['DEVICE_SHAPE']
    rows, unrelated = int(os.environ['DEVICE_ROWS']), int(os.environ['DEVICE_UNRELATED_MIB'])
    main_rows,width,page = (int(os.environ[k]) for k in ('DEVICE_MAIN_ROWS','DEVICE_KEY_WIDTH','DEVICE_PAGE_SIZE'))
    assert main_rows>=0 and 8<=width<=96 and page in (4096,16384)
    assert mode in ('DELETE','WAL') and shape in ('empty','v1','v2','current') and min(rows,unrelated)>=0
    # Do not accept an existing home or database as an input. The runner may
    # place private/temp children on separate dedicated filesystems.
    home = tmp_path/'measure-home'
    home.mkdir(mode=0o700)
    monkeypatch.setenv('AVIBE_HOME',str(home))
    ensure_sqlite_state()
    main = paths.get_sqlite_state_path()
    assert main.is_relative_to(home)
    with ExitStack() as life:
        import tempfile
        def scratch(key):
            return Path(life.enter_context(tempfile.TemporaryDirectory(dir=os.environ[key],prefix='cut-measure-')))
        mobile = scratch('DEVICE_MOBILE_POOL')
        if shape=='empty' and main_rows:
            # The lazy store uses the real sibling of main. Do not put it on an
            # unintended filesystem just to produce a successful split-pool cell.
            assert mobile.stat().st_dev==main.parent.stat().st_dev
            mobile = main.parent/'mobile'
        temp = scratch('DEVICE_TEMP_POOL')
        monkeypatch.setenv('SQLITE_TMPDIR',str(temp))
        # The admitted handle also checks the owner's state/mobile directory.
        # Mount topology affects where the measured private and stage files live.
        (main.parent/'mobile').mkdir(exist_ok=True,mode=0o700)
        private = mobile/'mobile.sqlite3'
        monkeypatch.setattr(cut,'_legacy_path',lambda:private)
        get_cached_sqlite_engine().dispose()
        def configure(db):
            db.execute('PRAGMA journal_mode=DELETE')
            db.execute(f'PRAGMA page_size={page}')
            db.execute('VACUUM')
            assert db.execute('PRAGMA page_size').fetchone()[0]==page
            assert db.execute('PRAGMA journal_mode='+mode).fetchone()[0].upper()==mode
        with closing(sqlite3.connect(main)) as db, db:
            configure(db)
            _main_input(db,main_rows,rows if shape!='empty' else 0,width)
            db.execute('CREATE TABLE capacity_fixture_unrelated(content BLOB)')
            db.executemany('INSERT INTO capacity_fixture_unrelated VALUES(zeroblob(1048576))',(() for _ in range(unrelated)))
        if shape!='empty':
            if shape=='v1':
                private.touch(mode=0o600,exist_ok=False)
                with closing(sqlite3.connect(private)) as db:
                    db.executescript(_SCHEMA+'PRAGMA user_version=1;')
            else:
                MobileStore(private)
            with closing(sqlite3.connect(private)) as db, db:
                configure(db)
                if shape=='v2':
                    # The predecessor's stable pre-history v2 group, including the audit column before grouping.
                    for sql in ['DROP TRIGGER retire_health_history','DROP INDEX devices_health_read',
                                'DROP INDEX requests_pending_legacy_expiry','DROP TABLE health_history',
                                'DROP TABLE health_history_gaps','ALTER TABLE accesses DROP COLUMN grouping']:
                        db.execute(sql)
                db.executemany('INSERT INTO devices(id,credential_hash,instance_id,owner,name,app_version,metrics,'
                               "created_at,last_seen) VALUES (?,?,'inst','owner','Fixture','1','[]','0','0')",
                               ((str(i),'digest'+str(i)) for i in range(rows)))
                db.executemany('INSERT INTO health_days VALUES (?,?,?,?,?)',
                               ((str(i),'steps','2000-01-01','{}','0') for i in range(rows)))
                db.executemany('INSERT INTO pairings(code_hash,request_id,instance_id,owner,expires_at) VALUES (?,?,?,?,?)',
                               ((str(i),'r'+str(i),'inst','owner','0') for i in range(rows)))
                db.executemany('INSERT INTO requests(id,operation,instance_id,owner,metrics,state,created_at,expires_at,caller) '
                               "VALUES (?,'health.connect','inst','owner','[]','claimed','0','0','fixture')",
                               ((f'mreq_{i:032x}',) for i in range(rows)))
                db.executemany('UPDATE requests SET callback_session=?,callback_run=? WHERE id=?',
                               (('s'+f'{i:08x}'.ljust(width,'x'),f'{i:032x}',f'mreq_{i:032x}')
                                for i in range(min(main_rows,rows)) if i%4!=3))
        wal_bytes={}
        if mode=='WAL':
            for label,file,sql in [('main',main,"INSERT INTO capacity_fixture_unrelated VALUES(x'00')"),
                                   ('mobile',private,"INSERT INTO push_attempts VALUES ('fixture','0')")]:
                if file.exists():
                    db = life.enter_context(closing(sqlite3.connect(file)))
                    db.execute('PRAGMA wal_autocheckpoint=0')
                    for _ in range(8):
                        db.execute(sql)
                        db.commit()
                    wal_bytes[label]=Path(str(file)+'-wal').stat().st_size
                    assert wal_bytes[label]>=32+8*(24+page)
        with ExitStack() as reads:
            def snapshot(path):
                conn = reads.enter_context(closing(sqlite3.connect(path.as_uri()+'?mode=ro',uri=True)))
                conn.execute('BEGIN')
                return conn
            facts = sizing.observe(snapshot(main),snapshot(private) if private.exists() else None,
                                   max_steps=1000000000,seconds=300,max_key_bytes=1048576)
        dirs = {'main':main.parent,'mobile':mobile,'temp':temp}
        def available(p):
            stat = os.statvfs(p)
            return stat.f_bavail*stat.f_frsize
        # On an isolated Linux loop filesystem only, constrain free blocks at
        # the actual start of the cut, not before populating the source fixture.
        budget=os.environ.get('DEVICE_MOBILE_FREE_BYTES')
        if budget is not None:
            file=life.enter_context(tempfile.TemporaryFile(dir=mobile))
            block=os.statvfs(mobile).f_frsize
            target=int(budget)
            assert 0<target<available(mobile)
            os.posix_fallocate(file.fileno(),0,(available(mobile)-target)//block*block)
            os.fsync(file.fileno())
            actual=available(mobile)
            print(f'BRACKET requested={target} actual={actual}',flush=True)
            assert abs(actual-target)<=8*block
        groups={}
        for role,path in dirs.items():
            groups.setdefault(path.stat().st_dev,[]).append(role)
        samples={'+'.join(group):dirs[group[0]] for group in groups.values()}
        before={k:available(p) for k,p in samples.items()}
        idle_min=before.copy()
        until=time.monotonic()+1
        while time.monotonic()<until:
            for k,p in samples.items():
                idle_min[k]=min(idle_min[k],available(p))
            time.sleep(.002)
        start = {r:available(p) for r,p in samples.items()}
        minimum = start.copy()
        done = threading.Event()
        def sample():
            while not done.is_set():
                for role,path in samples.items():
                    minimum[role] = min(minimum[role],available(path))
                done.wait(.002)
        worker = threading.Thread(target=sample)
        worker.start()
        try:
            gate = life.enter_context(CutoverUILease())
            life.callback(runtime.release_service_instance_lock)
            guard = life.enter_context(admitted(gate))
            seal_main(guard)
            source = cut.verify_sealed_source(guard=guard)
            engine = get_cached_sqlite_engine()
            device_legacy_attach.prepare(source,engine,1)
            debt=device_legacy_notice.stage(source)
            if main_rows:
                assert debt and facts.stage_rows==2*main_rows and facts.stage_payload>0
            if debt:
                device_legacy_notice.reconcile(source,engine)
            assert cut.verify_sealed_source(guard=guard) == source
        finally:
            done.set()
            worker.join()
        print(json.dumps(dict(shape=shape,journal=mode,rows=rows,unrelated_mib=unrelated,inputs=asdict(facts),
                              st_dev={k:v.stat().st_dev for k,v in dirs.items()},
                              main_rows=main_rows,key_width=width,page_size=page,prewritten_wal_bytes=wal_bytes,
                              idle_peak_bytes={k:before[k]-idle_min[k] for k in samples},
                              observed_peak_bytes={k:start[k]-min(minimum[k],available(v)) for k,v in samples.items()},
                              pre_cut_available=start,
                              image_sha256={p.name:cut._digest(p) for p in source.baseline.glob('*.sqlite3')},
                              image_bytes={p.name:p.stat().st_size for p in source.baseline.iterdir()}),sort_keys=True))
