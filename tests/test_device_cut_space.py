"""Tiny arithmetic, SQL-domain and descriptor-lifetime tests; no disk capacity exercise."""
from contextlib import closing
import errno
import sqlite3

import pytest

from storage import device_cut_space as space, device_cut_space_inputs as sizing
from storage.mobile_store import _SCHEMA, install_mobile_schema
from tests.test_device_evidence_slice import sources  # noqa: F401


def test_preseal_query_budget_and_index_inputs(sources):
    main,_ = sources
    for table in ('system_schedule_operations','system_schedule_attempts'):
        main.execute(f'ALTER TABLE device_sealed_{table} RENAME TO {table}')
    main.execute('CREATE TABLE messages(content)')
    main.execute('BEGIN')
    budgets = dict(max_steps=100000,seconds=5,max_key_bytes=1024)
    def deny_history(action, table, *_):
        return sqlite3.SQLITE_DENY if action==sqlite3.SQLITE_READ and table in ('messages','health_days') else sqlite3.SQLITE_OK
    main.set_authorizer(deny_history)
    with closing(sqlite3.connect(':memory:')) as private:
        private.executescript(_SCHEMA+'PRAGMA user_version=1;')
        private.execute("INSERT INTO pairings VALUES ('hash','request','inst','owner','expires')")
        private.set_authorizer(deny_history)
        old = sizing.observe(main,private,**budgets)
        assert old.index_rows == 3 and old.index_payload>0 and old.evidence_rows>0
        install_mobile_schema(private)
        current = sizing.observe(main,private,**budgets)
        assert current.index_rows==current.index_payload==0 and current.evidence_payload==old.evidence_payload
        main.execute("INSERT INTO system_schedule_operations VALUES ('other',zeroblob(211),'s','alarm')")
        grown = sizing.observe(main,private,**budgets)
        assert grown.evidence_payload >= old.evidence_payload+211 and grown.stage_payload >= old.stage_payload+211
        with pytest.raises((sizing.UnknownPlan,sqlite3.OperationalError)):
            sizing.observe(main,private,**{**budgets,'max_steps':1})
        main.execute("INSERT INTO state_meta VALUES ('device.storage.cut.v1')")
        with pytest.raises(sizing.UnknownPlan,match='already started'):
            sizing.observe(main,private,**budgets)


def test_real_reservation_releases_only_its_role(tmp_path,monkeypatch):
    import os
    from types import SimpleNamespace
    if not hasattr(tmp_path.stat(),'st_blocks'):
        pytest.skip('allocated-block accounting unavailable')
    # Three small real files, not a disk-capacity measurement.
    f = sizing.Footprint(0,0,0,0,0,0,1,0,4096,4096)
    p = space.Profile(1,1,1,1,1,4096,4096)
    loc = space.Location(tmp_path,'fixture',1<<20)
    plan = space.plan(f,p,main=loc,mobile=loc,temp=loc,main_journals=0,private_journals=0)
    files = []
    create = space.tempfile.TemporaryFile
    def tracked(**kwargs):
        files.append(create(**kwargs))
        return files[-1]
    monkeypatch.setattr(space.tempfile,'TemporaryFile',tracked)
    with space.reserve(plan) as release:
        for file,(_,_,size) in zip(files,plan.reservations,strict=True):
            assert os.fstat(file.fileno()).st_blocks*512>=size
        release('mobile')
        assert [file.closed for file in files]==[False,True,False]
    assert all(file.closed for file in files) and not list(tmp_path.iterdir())
    # Simulate a filesystem reporting logical length but no allocated blocks;
    # omitting the physical block check must fail this negative control.
    stat = os.fstat
    monkeypatch.setattr(space.os,'fstat',lambda fd: SimpleNamespace(st_size=stat(fd).st_size,st_blocks=0))
    with pytest.raises(sizing.UnknownPlan,match='backed by blocks'), space.reserve(plan):
        pytest.fail('accepted a sparse reservation')


def test_pool_deficits_and_owned_cleanup(tmp_path,monkeypatch):
    # Dimensionless fixture numbers, never a shipped calibration.
    f = sizing.Footprint(16,0,10,1,5,1,30,1,16,16)
    p = space.Profile(1,2,4,2,3,20,10)
    def make(free):
        same = space.Location(tmp_path,'shared',free)
        other = space.Location(tmp_path,'other',free)
        return space.plan(f,p,main=same,mobile=same,temp=other,main_journals=6,private_journals=7)
    # Even without a private input or eligible rows, the mobile pool must host
    # the fixed main evidence image, its manifest, directory and empty sentinel.
    vacant = sizing.Footprint(16,0,0,0,0,0,0,0,16,0)
    room = space.Location(tmp_path,'main',100000)
    full = space.Location(tmp_path,'mobile',0)
    empty = space.plan(vacant,p,main=room,mobile=full,temp=room,main_journals=0,private_journals=0)
    with pytest.raises(space.ShortSpace) as exc, space.reserve(empty):
        pytest.fail('empty slice still needs a mobile-pool reservation')
    assert [pool.roles for pool in exc.value.pools]==[('mobile',)]
    assert exc.value.pools[0].deficit==p.publication_bytes*p.journal_factor+p.margin_bytes
    low = make(1)
    costs = dict((role,size) for role,_,size in low.reservations)
    assert low.pools[0].required==costs['main']+costs['mobile']+10
    assert low.pools[1].required==3*2*(30+4)+10
    with pytest.raises(space.ShortSpace) as exc, space.reserve(low):
        pytest.fail('pre-seal refusal did not stop allocation')
    assert [p.deficit for p in exc.value.pools]==[p.required-1 for p in low.pools]
    opened=[]
    def fail(file,size):
        opened.append(file)
        if len(opened)==2:
            raise OSError(errno.ENOSPC,'synthetic allocation failure')
    monkeypatch.setattr(space,'_allocate',fail)
    with pytest.raises(OSError), space.reserve(make(100000)):
        pytest.fail('partial reservation yielded')
    assert all(file.closed for file in opened) and not list(tmp_path.iterdir())
