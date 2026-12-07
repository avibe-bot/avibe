"""Only a live grant for this holder, acquisition and this registry may touch either store."""
from concurrent.futures import ThreadPoolExecutor
import threading
from contextlib import closing, ExitStack
import os
import sqlite3

import pytest

from config import paths
from storage import device_cutover as cut, device_cutover_admission as admission
from storage.device_cutover_admission import CutoverUILease, _completed_handoff
from storage.db import sqlite_url
from storage.importer import ensure_sqlite_state
from tests.fixtures.cutover_admission import admitted, registry, seal_main
from vibe import device_cutover_handoff as handoff, runtime


def forbid_io(monkeypatch):
    monkeypatch.setattr(cut, '_connect', lambda *_: pytest.fail('storage opened before admission'))
    monkeypatch.setattr(cut, '_constructor', lambda *_: pytest.fail('entered constructor before admission'))


def test_unissued_and_missing_never_enter_storage(monkeypatch):
    forbid_io(monkeypatch)
    for fn, args in [(cut.seal_schedule, (None,)), (cut.verify_sealed_source, ())]:
        with pytest.raises(TypeError):
            fn(*args)
        for invalid in (False, True, None, object()):
            with pytest.raises(cut.CutoverNotReady):
                fn(*args, guard=invalid)


def test_service_is_born_pinned_then_becomes_the_same_ordinary_acquisition(monkeypatch):
    ensure_sqlite_state()
    acquired, publish = threading.Event(), threading.Event()
    active, leave = threading.Event(), threading.Event()
    record = runtime._write_service_instance_lock_record
    def before_publication(file, phase):
        record(file, phase)
        acquired.set()
        assert publish.wait(10)
    monkeypatch.setattr(runtime, '_write_service_instance_lock_record', before_publication)
    def candidate():
        with runtime.borrow_service_instance_lock() as token:
            assert runtime.service_borrow_is_live(token)
            active.set()
            assert leave.wait(10)
        assert not runtime.service_borrow_is_live(token)
        return runtime.current_process_owns_service_instance()
    try:
        with ThreadPoolExecutor(max_workers=1) as worker:
            job = worker.submit(candidate)
            try:
                assert acquired.wait(10)
                runtime.release_service_instance_lock()  # no published handle yet
                assert runtime.service_instance_lock_available()[0] is False
                publish.set()
                assert active.wait(10)
                with pytest.raises(RuntimeError, match='is borrowed'):
                    runtime.release_service_instance_lock()
                assert runtime.service_instance_lock_available()[0] is False
            finally:
                publish.set()
                leave.set()
            assert job.result(timeout=10)
        assert runtime.service_instance_lock_available()[0] is False
        with pytest.raises(RuntimeError, match='fresh service acquisition'):
            with runtime.borrow_service_instance_lock():
                pytest.fail('promoted a published ordinary handle')
    finally:
        runtime.release_service_instance_lock()
    assert runtime.service_instance_lock_available()[0] is True


def test_process_thread_lease_and_registry_binding(monkeypatch, tmp_path, precut_registry):
    from sqlalchemy import create_engine

    ensure_sqlite_state()
    wrong_path = tmp_path / 'another.sqlite'
    with ExitStack() as stack:
        # Borrow an already-open independent registry: a redirected migration URL
        # or unbound connection is refused before touching either store.
        other = create_engine('sqlite://', creator=lambda: sqlite3.connect(wrong_path))
        stack.callback(other.dispose)
        wrong = stack.enter_context(other.begin())
        stack.callback(runtime.release_service_instance_lock)
        with CutoverUILease() as gate, admitted(gate) as guard:
            with pytest.raises(cut.CutoverNotReady, match='Unexpected device migration registry'):
                handoff.alembic_guard(sqlite_url(wrong_path))
            wrong.exec_driver_sql('BEGIN IMMEDIATE')
            with monkeypatch.context() as m, pytest.raises(cut.CutoverNotReady):
                forbid_io(m)
                cut.seal_schedule(wrong, guard=guard)
            with registry(guard) as reg:
                with monkeypatch.context() as m:
                    m.setenv('AVIBE_HOME', str(tmp_path/'different-home'))
                    forbid_io(m)
                    for fn, args in [(cut.seal_schedule,(reg,)), (cut.verify_sealed_source,())]:
                        with pytest.raises(cut.CutoverNotReady):
                            fn(*args,guard=guard)
            def wrong_thread():
                with pytest.raises(RuntimeError):
                    gate.release()
                with pytest.raises(RuntimeError):
                    runtime.release_service_instance_lock()
                with pytest.raises(cut.CutoverNotReady):
                    cut.verify_sealed_source(guard=guard)
            with ThreadPoolExecutor(max_workers=1) as worker:
                worker.submit(wrong_thread).result(timeout=5)
            if hasattr(os,'fork'):
                pid = os.fork()
                if pid == 0:
                    for release in (gate.release, runtime.release_service_instance_lock):
                        try:
                            release()
                        except RuntimeError:
                            continue
                        os._exit(2)
                    try:
                        guard.require_live()
                    except cut.CutoverNotReady:
                        os._exit(0)
                    os._exit(1)
                assert os.waitpid(pid, 0) == (pid, 0)
            # The page start gate is no longer a dependency of the move scope.
            gate.release()
            guard.require_live()
            gate.acquire()
            # Replacing the physical service lock invalidates the guard before I/O.
            lock_path = runtime.get_service_lock_path()
            if os.name != 'nt':  # Windows prevents renaming an open lock file.
                moved = lock_path.with_suffix('.old')
                lock_path.rename(moved)
                lock_path.touch(mode=0o600)
                try:
                    with monkeypatch.context() as m, pytest.raises(cut.CutoverNotReady):
                        forbid_io(m)
                        cut.verify_sealed_source(guard=guard)
                finally:
                    lock_path.unlink(missing_ok=True)
                    moved.rename(lock_path)
            # A replaced parent birth token, vanished owner, or expired deadline invalidates the guard.
            with monkeypatch.context() as m, pytest.raises(cut.CutoverNotReady):
                m.setattr(runtime, 'process_start_token', lambda _pid: 'different-birth')
                forbid_io(m)
                cut.verify_sealed_source(guard=guard)
            with monkeypatch.context() as m, pytest.raises(cut.CutoverNotReady):
                m.setattr(runtime, 'service_instance_lock_available', lambda: (True, None))
                forbid_io(m)
                cut.verify_sealed_source(guard=guard)
            with monkeypatch.context() as m, pytest.raises(cut.CutoverNotReady):
                m.setattr(admission.time, 'monotonic', lambda: guard._deadline + 1.0)
                forbid_io(m)
                cut.verify_sealed_source(guard=guard)
            guard.require_live()
        assert runtime.current_process_owns_service_instance()  # same handle, now ordinary
        runtime.release_service_instance_lock()
        with CutoverUILease() as fresh, admitted(fresh) as new:
            with pytest.raises(cut.CutoverNotReady):
                cut.verify_sealed_source(guard=guard)
            assert _completed_handoff.get() is new
            seal_main(new)
            assert cut.verify_sealed_source(guard=new).private is None
        with closing(sqlite3.connect(paths.get_sqlite_state_path())) as db:
            assert db.execute("SELECT value_json FROM state_meta WHERE key='compatibility_epoch'").fetchone() == ('4',)
