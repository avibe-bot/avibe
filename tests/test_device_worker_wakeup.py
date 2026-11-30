"""Wake hints never replace the persisted sign-out/check queues or authorize a claim."""

import asyncio
from contextlib import asynccontextmanager, suppress
import subprocess
import sys
from unittest.mock import Mock

import pytest
from sqlalchemy import event, select
from sqlalchemy.engine import Engine

from config import paths, v2_config
from storage.db import get_cached_sqlite_engine
from storage.models import (device_health_owner_checks as checks, remote_account_pairings as pairings,
                            remote_account_refs as refs, remote_account_revocations as jobs)
from tests.test_device_account_signout import A, B, paired  # noqa: F401 (fixture)
from vibe import account_session_revoke, account_signout_worker as worker


@asynccontextmanager
async def serving():
    """Synchronize with database reads, not a sleep or the creation of the task."""
    loop = asyncio.get_running_loop()
    account, health = asyncio.Queue(), asyncio.Queue()

    def identify(conn, _cursor, sql, *_):
        if 'remote_account_refs.expires_at' in sql:
            conn.info['worker_sweep'] = account
        elif 'device_health_owner_checks.next_at' in sql:
            conn.info['worker_sweep'] = health

    def finished(_dbapi, record):
        queue = record.info.pop('worker_sweep', None)
        if queue is not None:
            loop.call_soon_threadsafe(queue.put_nowait, None)

    async def swept():
        await asyncio.wait_for(asyncio.gather(account.get(), health.get()), 5)

    event.listen(Engine, 'before_cursor_execute', identify)
    event.listen(Engine, 'checkin', finished)
    task = asyncio.create_task(worker.serve(v2_config.V2Config.load))
    try:
        await swept()
        yield swept
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        event.remove(Engine, 'checkin', finished)
        event.remove(Engine, 'before_cursor_execute', identify)


@pytest.mark.asyncio
@pytest.mark.parametrize('retained', [False, True])
async def test_idle_fallback_neither_writes_nor_loads_config(paired, monkeypatch, retained):
    cfg, _, enroll, _, _ = paired
    cfg.save()
    if retained:
        enroll('keeper', B)  # Not an empty DB: a live, not-yet-expired enrollment.
    monkeypatch.setattr(worker, '_FALLBACK', 0.05, raising=False)
    monkeypatch.setattr(worker, '_roles_checked_to', '')
    writes, reads = [], []
    def trace(_conn, _cursor, sql, params, *_):
        if sql.split()[0].upper() in {'BEGIN', 'INSERT', 'UPDATE', 'DELETE', 'REPLACE'}:
            writes.append(sql)
        elif sql.startswith('SELECT'):
            reads.append((sql, params))
    event.listen(Engine, 'before_cursor_execute', trace)
    try:
        lock = Mock(wraps=v2_config.config_file_lock)
        load = Mock(wraps=v2_config.V2Config.load)
        monkeypatch.setattr(v2_config, 'config_file_lock', lock)
        monkeypatch.setattr(v2_config.V2Config, 'load', load)
        async with serving() as next_sweep:
            if retained:
                load.reset_mock()  # Only the initial identification may read the file.
            await next_sweep()
        assert not writes
        lock.assert_not_called()
        load.assert_not_called()
    finally:
        event.remove(Engine, 'before_cursor_execute', trace)
    with get_cached_sqlite_engine(read_only=True).connect() as conn:
        for sql, params in reads:
            plan = [row[-1] for row in conn.exec_driver_sql('EXPLAIN QUERY PLAN ' + sql, params)]
            assert not any('TEMP B-TREE' in step for step in plan), plan
            # The only unrestricted reads are existence probes that stop after the first key.
            if any(step.startswith('SCAN ') for step in plan):
                assert ' LIMIT ' in sql and params[-2:] == (1, 0), (sql, plan)


@pytest.mark.asyncio
@pytest.mark.parametrize('already_committed', [False, True], ids=['wake-after-commit', 'restart'])
async def test_signout_starts_without_waiting_for_fallback(paired, monkeypatch, already_committed):
    cfg, _, enroll, stop, _ = paired
    cfg.save()
    target = enroll('A', A)
    enroll('B', B)
    loop, sent = asyncio.get_running_loop(), asyncio.Event()
    def dispatch(_credentials, ref):
        assert ref == A
        loop.call_soon_threadsafe(sent.set)
        return 204
    monkeypatch.setattr(worker, 'dispatch', dispatch)
    if already_committed:
        stop(target)  # No live listener: a startup scan must recover the committed job.
    async with serving():
        async def start():
            if not already_committed:
                await asyncio.to_thread(stop, target)
            await sent.wait()
        await asyncio.wait_for(start(), 1)
        # Let the network result settle before the hermetic DB goes away.
        await asyncio.wait_for(_until(lambda: _scalar(select(jobs.c.status)) == 'accepted'), 1)


def _scalar(query):
    with get_cached_sqlite_engine(read_only=True).connect() as conn:
        return conn.scalar(query)


async def _until(predicate):
    while not predicate():
        await asyncio.sleep(0.01)


@pytest.mark.asyncio
@pytest.mark.parametrize('cold', [False, True], ids=['other-process', 'cold-start'])
async def test_pairing_published_outside_ui_retires_old_state(paired, monkeypatch, cold):
    cfg, clock, enroll, stop, read = paired
    cfg.save()
    target = enroll('A', A)
    enroll('B', B)
    stop(target)
    with get_cached_sqlite_engine().begin() as conn:
        conn.execute(pairings.insert().values(epoch=account_session_revoke.pairing_epoch(cfg),
                                              blocked_until=clock[0]+600, refused=0))
    monkeypatch.setattr(worker, '_FALLBACK', 0.1)
    def rebind():
        # The same atomic V2Config publication as a CLI process; no UI event.
        subprocess.run([sys.executable, '-c', 'from config.v2_config import V2Config; c = V2Config.load(); '
                        'c.remote_access.vibe_cloud.instance_secret = "new-test-pairing"; c.save()'], check=True, timeout=15)
    if cold:
        rebind()
    async with serving():
        if not cold:
            await asyncio.to_thread(rebind)
        await asyncio.wait_for(_until(lambda: _scalar(select(jobs.c.digest)) is None), 1)
        assert _scalar(select(refs.c.sid)) is None and _scalar(select(pairings.c.epoch)) is None
        assert read()[0]['account_results'][0]['reason'] == 'binding_changed'


@pytest.mark.asyncio
async def test_maintenance_without_any_local_hint(paired, monkeypatch):
    cfg, clock, enroll, _, _ = paired
    cfg.save()
    enroll('keeper', B)
    monkeypatch.setattr(worker, '_FALLBACK', 0.1)
    async with serving():
        # Another process commits a due (expired) check; no config or live owner proof is needed to discard it.
        clock[0] += 86401  # Also makes the surviving enrollment expire without enqueuing a job.
        await asyncio.to_thread(subprocess.run, [sys.executable, '-c',
            'import sqlite3,sys; c=sqlite3.connect(sys.argv[1]); '
            'c.execute("INSERT INTO device_health_owner_checks(mobile_id,operation,epoch,binding,subject,device_id,'
            'owner_email,linked_at,next_at,expires_at) VALUES (?,?,?,?,?,?,?,?,0,0)", ("test",)*8); c.commit()',
            str(paths.get_sqlite_state_path())], check=True, timeout=10)
        await asyncio.wait_for(_until(lambda: _scalar(select(checks.c.mobile_id)) is None
                                      and _scalar(select(refs.c.sid)) is None), 1)
