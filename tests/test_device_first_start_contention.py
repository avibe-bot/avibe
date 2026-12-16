"""A stale ordinary opener must yield the first device start to the service."""
from contextlib import closing
import json
import multiprocessing
import os
from pathlib import Path
import sqlite3
from types import SimpleNamespace

import pytest
from sqlalchemy import Engine, event

from config import paths
from config.v2_config import V2Config
import main
from storage import importer, lock, migrations
from tests.fixtures.device_fresh_paired import fresh_paired_home, started_pair  # noqa: F401
from tests.fixtures.registry_positions import parent_writer_context
from tests.test_sqlite_readiness import COMPLETED, DATA_MARKER
from vibe import device_cutover_handoff as handoff, runtime

pytestmark = pytest.mark.no_sqlite_template


def _page_open(pipe, registry):
    """An independent process, including the bound listener's synchronous first check."""
    from storage import web_push_cutover
    from vibe.network_position import BindingState, binding_state

    assert paths.get_sqlite_state_path() == registry
    config = V2Config.default()
    cloud = config.remote_access.vibe_cloud
    cloud.instance_id = 'fixture-instance'
    cloud.instance_secret = 'fixture-secret'
    cloud.session_secret = 'fixture-cookie-key'
    cloud.public_url = 'https://fixture.example.test'
    assert binding_state(config) is BindingState.BOUND
    handoff.publish_page_entry()
    probe, attempt, counts = importer.probe_current_sqlite_state, lock._try_lock, importer._current_counts
    queued = False

    def observe_probe(path):
        result = probe(path)
        if not result:
            with closing(sqlite3.connect(registry)) as db:
                pipe.send(db.execute('SELECT version_num FROM alembic_version').fetchone()[0])
        return result

    def observe_try(handle):
        nonlocal queued
        result = attempt(handle)
        if not queued and not result and Path(handle.name) == lock.migration_lock_path_for(registry):
            queued = True
            pipe.send('queued')
        return result

    def hold_redundant_work(conn):
        pipe.send('counts')
        assert pipe.poll(30) and pipe.recv() == 'release'
        return counts(conn)

    importer.probe_current_sqlite_state = observe_probe
    lock._try_lock = observe_try
    importer._current_counts = hold_redundant_work
    assert pipe.poll(30) and pipe.recv() == 'probe'
    with web_push_cutover.listener_publications():
        web_push_cutover.reconcile_startup(config)
    pipe.send('done')


def test_first_start_after_upgrade_with_queued_page(tmp_path, monkeypatch):
    registry = paths.get_sqlite_state_path()
    assert registry.resolve().is_relative_to(tmp_path.resolve())
    config = V2Config.default()
    config.save()
    with parent_writer_context(monkeypatch, tmp_path, through_cut=True):
        with started_pair(monkeypatch, config, test_root=tmp_path):
            pass
    migrations.run_migrations(registry, revision='20261215_0118')
    with closing(sqlite3.connect(registry)) as db, db:
        db.execute('INSERT OR REPLACE INTO state_meta(key,value_json,updated_at) VALUES (?,?,?)',
                   (DATA_MARKER, json.dumps(COMPLETED), COMPLETED['updated_at']))
    importer.reset_ensured_sqlite_state()
    ctx = multiprocessing.get_context('spawn')
    parent, child = ctx.Pipe()
    page = ctx.Process(target=_page_open, args=(child, registry))
    order = []

    def receive():
        assert parent.poll(30), order
        order.append(parent.recv())
        return order[-1]

    def before_stamp(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith('UPDATE alembic_version SET') and not order:
            parent.send('probe')
            assert receive() == '20261215_0118'
            assert receive() == 'queued'  # Losing an actual OS try precedes the service commit.

    repair = main.prepare_sqlite_state

    def wait_for_opener(config):
        report = repair(config)
        # On the old path the opener holds migration.lock across counts. Do not
        # depend on a call that a successful second proof will eliminate.
        assert receive() in ('counts', 'done')
        return report

    monkeypatch.setattr(main, 'prepare_sqlite_state', wait_for_opener)
    page.start()
    child.close()
    event.listen(Engine, 'before_cursor_execute', before_stamp)
    try:
        with main._shipping_preparation() as prepare:
            prepare(config)
        assert (order, prepare.device_storage.state) == (['20261215_0118', 'queued', 'done'], 'ready')
        assert prepare.device_staged_generation
    finally:
        event.remove(Engine, 'before_cursor_execute', before_stamp)
        runtime.release_service_instance_lock()
        if 'counts' in order:
            parent.send('release')
        page.join(10)
        parent.close()
        if page.is_alive():
            page.kill()
            page.join(5)
    assert page.exitcode == 0


@pytest.mark.parametrize('remaining, release, tries', [
    (10., True, 2), (10., False, 41), (7.52, True, 2), (7.52, False, 2), (7., False, 1),
])
def test_main_lock_wait_preserves_cut_budget(fresh_paired_home, monkeypatch, remaining, release, tries):
    registry = paths.get_sqlite_state_path()
    # A separate descriptor outside the thread-reentrant registry owns the real OS lock.
    holder = lock._acquire_file_lock(lock.migration_lock_path_for(registry), None)
    clock = 100.
    attempts = []
    parents = []
    attempt = lock._try_lock

    def observe(handle):
        if Path(handle.name) == lock.migration_lock_path_for(registry):
            attempts.append(clock)
        return attempt(handle)

    def advance(seconds):
        nonlocal clock
        assert 0 < seconds <= .05
        clock = round(clock + seconds, 6)
        if release and not holder.closed:
            lock._release_file_lock(holder)

    monkeypatch.setattr(handoff, 'time', SimpleNamespace(monotonic=lambda: clock, sleep=advance))
    monkeypatch.setattr(handoff, '_parent', lambda deadline: parents.append(clock) or (os.getpid(), 'owner'))
    monkeypatch.setattr(lock, '_try_lock', observe)
    window = min(2., max(0., remaining - 7.5))
    expected_end = 100 + (min(.05, window) if release else window)
    try:
        if release:
            assert handoff._attempt(registry, clock + remaining, False) == handoff.READY
            assert parents[:2] == pytest.approx([100., expected_end])
        else:
            with pytest.raises(lock.MigrationLockTimeout):
                handoff._attempt(registry, clock + remaining, False)
        assert len(attempts) == tries
        assert attempts[-1] == clock == pytest.approx(expected_end)
    finally:
        if not holder.closed:
            lock._release_file_lock(holder)


@pytest.mark.parametrize('changed', ['service', 'registry', 'home'])
def test_waited_acquisition_revalidates_before_open(fresh_paired_home, monkeypatch, changed):
    from storage.registry_binding import IncompatibleDatabaseRevisionError

    registry = paths.get_sqlite_state_path()
    holder = lock._acquire_file_lock(lock.migration_lock_path_for(registry), None)

    def release(seconds):
        assert not holder.closed
        if changed == 'registry':
            registry.rename(registry.with_suffix('.original'))
            registry.touch()
        elif changed == 'home':
            os.link(registry, registry.with_suffix('.alias'))  # Same binding, no longer uniquely owned.
        lock._release_file_lock(holder)

    def parent(deadline):
        return (os.getpid(), 'successor' if changed == 'service' and holder.closed else 'original')

    try:
        monkeypatch.setattr(handoff, 'time', SimpleNamespace(monotonic=lambda: 100., sleep=release))
        monkeypatch.setattr(handoff, '_parent', parent)
        monkeypatch.setattr(sqlite3, 'connect', lambda *a, **kw: pytest.fail('opened before revalidation'))
        if changed == 'home':
            assert handoff._attempt(registry, 110., False) == handoff.UNUSABLE
        else:
            error = handoff.admission.CutoverBusy if changed == 'service' else IncompatibleDatabaseRevisionError
            with pytest.raises(error):
                handoff._attempt(registry, 110., False)
        assert holder.closed
    finally:
        if not holder.closed:
            lock._release_file_lock(holder)
