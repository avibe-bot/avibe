"""Wake hints never replace the persisted sign-out/check queues or authorize a claim."""

import asyncio
from contextlib import asynccontextmanager, suppress
import json
import subprocess
import time
from pathlib import Path
import sys
from unittest.mock import Mock

import pytest
from sqlalchemy import event, select
from sqlalchemy.engine import Engine

from config import paths, v2_config
from core.services import settings
from storage.db import dispose_cached_sqlite_engines, get_cached_sqlite_engine
from storage.models import (device_health_owner_checks as checks, remote_account_pairings as pairings,
                            remote_account_refs as refs, remote_account_revocations as jobs)
from tests.fixtures.device_test_helpers import ASYNC_WAIT_TIMEOUT_SECONDS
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
        await asyncio.wait_for(asyncio.gather(account.get(), health.get()), ASYNC_WAIT_TIMEOUT_SECONDS)

    event.listen(Engine, 'before_cursor_execute', identify)
    event.listen(Engine, 'checkin', finished)
    task = asyncio.create_task(worker.serve(settings.load_config))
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
    dispose_cached_sqlite_engines()  # Cold pools: no warmed writer connection can mask journal setup.
    writes, reads = [], []
    def trace(conn, _cursor, sql, params, *_):
        if sql.split()[0].upper() in {'BEGIN', 'INSERT', 'UPDATE', 'DELETE', 'REPLACE'}:
            writes.append(sql)
        elif sql.startswith('SELECT'):
            reads.append((sql, params, conn.connection.driver_connection.execute('PRAGMA query_only').fetchone()[0]))
    event.listen(Engine, 'before_cursor_execute', trace)
    try:
        lock = Mock(wraps=v2_config.config_file_lock)
        load = Mock(wraps=v2_config.V2Config.load)
        parse = Mock(wraps=v2_config.V2Config._parse_bytes)
        monkeypatch.setattr(v2_config.V2Config, '_parse_bytes', parse)
        monkeypatch.setattr(v2_config, 'config_file_lock', lock)
        monkeypatch.setattr(v2_config.V2Config, 'load', load)
        async with serving() as next_sweep:
            if retained:
                assert parse.call_count == 1
                parse.reset_mock()  # Only the initial identification may parse the snapshot.
            await next_sweep()
        assert not writes
        parse.assert_not_called()
        lock.assert_not_called()
        load.assert_not_called()
    finally:
        event.remove(Engine, 'before_cursor_execute', trace)
    with get_cached_sqlite_engine(read_only=True).connect() as conn:
        for sql, params, query_only in reads:
            assert query_only == 1, sql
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
        await asyncio.wait_for(start(), ASYNC_WAIT_TIMEOUT_SECONDS)
        # Let the network result settle before the hermetic DB goes away.
        await asyncio.wait_for(_until(lambda: _scalar(select(jobs.c.status)) == 'accepted'), ASYNC_WAIT_TIMEOUT_SECONDS)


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
        await asyncio.wait_for(_until(lambda: _scalar(select(jobs.c.digest)) is None), ASYNC_WAIT_TIMEOUT_SECONDS)
        assert _scalar(select(refs.c.sid)) is None and _scalar(select(pairings.c.epoch)) is None
        assert read()[0]['account_results'][0]['reason'] == 'binding_changed'


def test_equal_stat_in_place_restore_invalidates_a_refused_pairing(paired, monkeypatch):
    cfg, _, enroll, _, _ = paired
    cfg.save()
    enroll('keeper', B)
    with get_cached_sqlite_engine().begin() as conn:
        conn.execute(pairings.insert().values(epoch=account_session_revoke.pairing_epoch(cfg), blocked_until=0, refused=1))
    path = paths.get_config_path()
    frozen, original_stat = path.stat(), Path.stat
    monkeypatch.setattr(Path, 'stat', lambda self, *a, **kw: frozen if self == path else original_stat(self, *a, **kw))
    clock = [1000.0]
    monkeypatch.setattr(worker, 'monotonic', lambda: clock[0])
    hint = worker._BindingHint()
    assert worker._account_delay(hint) == 30
    raw = path.read_bytes()
    replaced = raw.replace(b'test-device-secret', b'next-device-secret')
    assert raw != replaced and len(raw) == len(replaced)
    path.write_bytes(replaced)
    clock[0] += 30
    assert worker._account_delay(hint) == 0
    worker.run_once(v2_config.V2Config.load, hint)
    assert _scalar(select(refs.c.sid)) is None and _scalar(select(pairings.c.epoch)) is None


@pytest.mark.asyncio
@pytest.mark.parametrize('after_claim', [False, True], ids=['claim', 'before-send'])
@pytest.mark.parametrize('restored', ['replacement', 'invalid'])
async def test_signout_authority_reads_current_bytes_despite_warm_revision(paired, monkeypatch, after_claim, restored):
    cfg, clock, enroll, stop, read = paired
    cfg.save()
    target = enroll('A', A)
    enroll('B', B)
    stop(target)
    path = paths.get_config_path()
    raw = path.read_bytes()
    replacement = raw.replace(b'test-device-secret', b'next-device-secret') if restored == 'replacement' else b'?' * len(raw)
    assert raw != replacement and len(raw) == len(replacement)
    stamp, stat = path.stat(), Path.stat
    monkeypatch.setattr(Path, 'stat', lambda p, *a, **kw: stamp if p == path else stat(p, *a, **kw))
    assert account_session_revoke.pairing_epoch(settings.load_config()) == account_session_revoke.pairing_epoch(cfg)
    if after_claim:
        claim = worker._claim
        def replace_after_claim(*args):
            job = claim(*args)
            assert job is not None
            path.write_bytes(replacement)
            return job
        monkeypatch.setattr(worker, '_claim', replace_after_claim)
    else:
        path.write_bytes(replacement)
        # Due TTL guarantees an authoritative operation even for an unknown binding.
        with get_cached_sqlite_engine().begin() as conn:
            conn.execute(refs.update().values(expires_at=clock[0]))
    sent = Mock(return_value=204)
    monkeypatch.setattr(worker, 'dispatch', sent)
    done, loop = asyncio.Event(), asyncio.get_running_loop()
    run = worker.run_once
    def observed(*args):
        result = run(*args)
        loop.call_soon_threadsafe(done.set)
        return result
    monkeypatch.setattr(worker, 'run_once', observed)
    async with serving():
        await asyncio.wait_for(done.wait(), ASYNC_WAIT_TIMEOUT_SECONDS)
        sent.assert_not_called()
        if after_claim:
            assert _scalar(select(jobs.c.attempts)) == 1
        elif restored == 'replacement':
            assert read()[0]['account_results'][0]['reason'] == 'binding_changed'
        else:
            assert _scalar(select(jobs.c.attempts)) == 0


def test_claim_supersedes_a_stale_probe_without_a_drain_loop(paired):
    cfg, _, enroll, _, _ = paired
    enroll('keeper', B)
    original = cfg.remote_access.vibe_cloud.instance_secret
    cfg.remote_access.vibe_cloud.instance_secret = 'different'
    cfg.save()
    hint = worker._BindingHint()
    assert worker._account_delay(hint) == 0
    # The authority sees the original binding again when it takes the publication lock.
    cfg.remote_access.vibe_cloud.instance_secret = original
    worker.run_once(lambda: cfg, hint)
    assert _scalar(select(refs.c.sid)) == 'keeper' and worker._account_delay(hint) > 1


@pytest.mark.parametrize('broken', ['document', 'remote_access'])
def test_recovery_is_not_an_unpair_but_a_valid_clear_retires_state(paired, monkeypatch, broken):
    cfg, _, enroll, stop, read = paired
    cfg.save()
    target = enroll('A', A)
    enroll('B', B)
    stop(target)
    epoch = account_session_revoke.pairing_epoch(cfg)
    with get_cached_sqlite_engine().begin() as conn:
        conn.execute(pairings.insert().values(epoch=epoch, blocked_until=0, refused=0))
    path = paths.get_config_path()
    payload = json.loads(path.read_bytes())
    payload['remote_access']['vibe_cloud']['transport_protocol'] = 'not-a-protocol'
    path.write_text('{' if broken == 'document' else json.dumps(payload))
    if broken == 'remote_access':
        recovered = v2_config.V2Config.load()
        assert not recovered.whole_config_recovery and 'remote_access' in recovered.recovered_sections
    sent = Mock()
    monkeypatch.setattr(worker, 'dispatch', sent)
    hint = worker._BindingHint()
    assert worker._account_delay(hint) > 0
    assert not worker.run_once(v2_config.V2Config.load, hint)
    assert _scalar(select(refs.c.sid)) == 'B' and _scalar(select(pairings.c.epoch)) == epoch
    assert read()[0]['account_results'][0]['status'] == 'pending' and _scalar(select(jobs.c.reference)) == A
    # A valid clear, not another recovery projection. Empty epoch must retire the old ledger.
    payload['remote_access'] = {}
    path.write_text(json.dumps(payload))
    assert worker._account_delay(hint) == 0
    assert not worker.run_once(v2_config.V2Config.load, hint)
    assert all(_scalar(select(key)) is None for key in (refs.c.sid, jobs.c.digest, pairings.c.epoch))
    assert read()[0]['account_results'][0]['reason'] == 'binding_changed'
    sent.assert_not_called()


def test_unrelated_catalog_migration_warning_does_not_block_a_committed_signout(paired, monkeypatch):
    cfg, _, enroll, stop, read = paired
    cfg.save()
    target = enroll('A', A)
    enroll('B', B)
    stop(target)
    path = paths.get_config_path()
    payload = json.loads(path.read_bytes())
    # A legacy checked OpenCode model, without a catalog or unambiguous routing evidence.
    agent = payload['model_hub']['agents']['opencode']
    agent.pop('models', None)
    agent['menu'] = {'view': 'featured', 'checked': ['old-model']}
    path.write_text(json.dumps(payload))
    projected = v2_config.V2Config.load()
    assert any('legacy OpenCode' in warning for warning in projected.load_warnings)
    assert not projected.whole_config_recovery and projected.recovered_sections == ('model_hub',)
    sent = Mock(return_value=204)
    monkeypatch.setattr(worker, 'dispatch', sent)
    hint = worker._BindingHint()
    assert worker._account_delay(hint) == 0
    assert worker.run_once(v2_config.V2Config.load, hint)
    sent.assert_called_once_with(cfg.remote_access.vibe_cloud.runtime_credentials(), A)
    assert read()[0]['account_results'][0]['status'] == 'accepted'


def test_unparseable_number_cannot_block_fence_expiry(paired, monkeypatch):
    if not hasattr(sys, 'set_int_max_str_digits'):
        pytest.skip('interpreter has no int digit limit')
    cfg, clock, enroll, stop, _ = paired
    cfg.save()
    target = enroll('A', A)
    enroll('B', B)
    stop(target)
    monkeypatch.setattr(worker, 'dispatch', lambda *_: 204)
    assert worker.run_once(lambda: cfg)
    with get_cached_sqlite_engine().begin() as conn:
        conn.execute(jobs.update().values(forget_at=clock[0]+1))
    paths.get_config_path().write_text('{"number":' + '9' * 700 + '}')
    previous = sys.get_int_max_str_digits()
    sys.set_int_max_str_digits(640)
    try:
        with pytest.raises(ValueError):
            v2_config.V2Config.load()
        hint = worker._BindingHint()
        assert worker._account_delay(hint) == 1  # Unknown binding still schedules the TTL.
        clock[0] += 1
        assert worker._account_delay(hint) == 0
        assert not worker.run_once(v2_config.V2Config.load, hint)
    finally:
        sys.set_int_max_str_digits(previous)
    assert _scalar(select(jobs.c.digest)) is None and _scalar(select(refs.c.sid)) == 'B'


@pytest.mark.asyncio
async def test_fence_is_forgotten_at_its_deadline_without_a_fallback_or_hint(paired, monkeypatch):
    cfg, clock, enroll, stop, _ = paired
    cfg.save()
    target = enroll('A', A)
    enroll('B', B)
    stop(target)
    monkeypatch.setattr(worker, 'dispatch', lambda *_: 204)
    assert worker.run_once(lambda: cfg)
    with get_cached_sqlite_engine().begin() as conn:
        conn.execute(jobs.update().values(forget_at=clock[0]+1))
    start = time.monotonic()
    monkeypatch.setattr(worker.time, 'time', lambda: clock[0] + time.monotonic() - start)
    async with serving():
        assert _scalar(select(jobs.c.digest)) is not None
        await asyncio.wait_for(_until(lambda: _scalar(select(jobs.c.digest)) is None), ASYNC_WAIT_TIMEOUT_SECONDS)
        assert enroll('again', A)


def test_deadline_crossed_while_identifying_binding_needs_no_extra_wait(paired, monkeypatch):
    cfg, clock, enroll, _, _ = paired
    cfg.save()
    enroll('keeper', B)
    with get_cached_sqlite_engine().begin() as conn:
        conn.execute(refs.update().values(expires_at=clock[0]+1))
    read = v2_config.V2Config.load_if_changed
    def slow(*args):
        clock[0] += 2
        return read(*args)
    monkeypatch.setattr(v2_config.V2Config, 'load_if_changed', slow)
    assert worker._account_delay(worker._BindingHint()) == 0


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
                                      and _scalar(select(refs.c.sid)) is None), ASYNC_WAIT_TIMEOUT_SECONDS)
