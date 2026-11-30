"""Only a live grant for this holder, acquisition and this registry may touch either store."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import os
import sqlite3

import pytest

from config import paths
from storage import device_cutover as cut
from storage.device_cutover_admission import _completed_handoff
from storage.db import get_cached_sqlite_engine
from storage.importer import ensure_sqlite_state
from tests.fixtures.cutover_admission import admitted, registry, seal_main
from vibe import runtime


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


def test_process_thread_lease_and_registry_binding(monkeypatch, tmp_path):
    ensure_sqlite_state()
    runtime.acquire_service_instance_lock()
    try:
        with runtime.ui_start_exclusion(timeout_seconds=0) as gate, admitted(gate) as guard:
            with get_cached_sqlite_engine(tmp_path/'another.sqlite').begin() as wrong:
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
                    try:
                        guard.require_live()
                    except cut.CutoverNotReady:
                        os._exit(0)
                    os._exit(1)
                assert os.waitpid(pid, 0) == (pid, 0)
            path = paths.get_runtime_dir() / 'ui-start.lock'
            if os.name != 'nt':  # Windows prevents renaming an open lock file.
                moved = path.with_suffix('.old')
                path.rename(moved)
                path.touch(mode=0o600)
                with monkeypatch.context() as m, pytest.raises(cut.CutoverNotReady):
                    forbid_io(m)
                    cut.verify_sealed_source(guard=guard)
                path.unlink()
                moved.rename(path)
            guard.require_live()
            gate.release()
            gate.acquire()  # same thread, object, path and inode, **different** acquisition
            with monkeypatch.context() as m, pytest.raises(cut.CutoverNotReady):
                forbid_io(m)
                cut.verify_sealed_source(guard=guard)
        with runtime.ui_start_exclusion(timeout_seconds=0) as fresh, admitted(fresh) as new:
            with pytest.raises(cut.CutoverNotReady):
                cut.verify_sealed_source(guard=guard)
            assert _completed_handoff.get() is new
            seal_main(new)
            assert cut.verify_sealed_source(guard=new).private is None
        with closing(sqlite3.connect(paths.get_sqlite_state_path())) as db:
            assert db.execute("SELECT value_json FROM state_meta WHERE key='compatibility_epoch'").fetchone() == ('4',)
    finally:
        runtime.release_service_instance_lock()
