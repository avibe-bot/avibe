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

import pytest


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
        temp = scratch('DEVICE_TEMP_POOL')
        monkeypatch.setenv('SQLITE_TMPDIR',str(temp))
        # The admitted handle also checks the owner's state/mobile directory.
        # Mount topology affects where the measured private and stage files live.
        (main.parent/'mobile').mkdir(exist_ok=True,mode=0o700)
        private = mobile/'mobile.sqlite3'
        monkeypatch.setattr(cut,'_legacy_path',lambda:private)
        with closing(sqlite3.connect(main)) as db, db:
            assert db.execute('PRAGMA journal_mode='+mode).fetchone()[0].upper()==mode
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
                assert db.execute('PRAGMA journal_mode='+mode).fetchone()[0].upper()==mode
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
        start = {r:available(p) for r,p in dirs.items()}
        minimum = start.copy()
        done = threading.Event()
        def sample():
            while not done.is_set():
                for role,path in dirs.items():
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
            device_legacy_notice.stage(source)
            assert cut.verify_sealed_source(guard=guard) == source
        finally:
            done.set()
            worker.join()
        print(json.dumps(dict(shape=shape,journal=mode,rows=rows,unrelated_mib=unrelated,inputs=asdict(facts),
                              st_dev={k:v.stat().st_dev for k,v in dirs.items()},
                              observed_peak_bytes={k:start[k]-min(minimum[k],available(v)) for k,v in dirs.items()},
                              image_bytes={p.name:p.stat().st_size for p in source.baseline.iterdir()}),sort_keys=True))
