"""Storage-only test issuer, restricted to a controlled synthetic home and child set."""
from contextlib import contextmanager
import os
import threading

import psutil
from sqlalchemy import create_engine
from sqlalchemy.pool import NullPool

from config import paths
from storage import device_cutover_admission as admission
from vibe import runtime


@contextmanager
def admitted(gate, predecessors=()):
    # Fixture-owned child identities, never product discovery or a process census.
    generation = gate.held_acquisition(paths.get_runtime_dir() / 'ui-start.lock')
    if generation is None:
        raise admission.CutoverNotReady('UI admission has not closed')
    for pid, start in predecessors:
        try:
            proc = psutil.Process(pid)
            current = runtime.process_start_token(proc.pid)
            if not current or not start or current == start:
                raise admission.CutoverNotReady('fixture predecessor has not exited')
        except psutil.NoSuchProcess:
            pass
    with runtime.borrow_service_instance_lock() as borrow:
        guard = admission.CutoverAdmissionGuard(gate, generation, borrow,
            (os.getpid(), threading.current_thread(), runtime.process_start_token(os.getpid())), admission._location(),
            admission.RegistryBinding(paths.get_sqlite_state_path()))
        token = admission._completed_handoff.set(guard)
        try:
            guard.require_live()
            yield guard
        finally:
            admission._completed_handoff.reset(token)
            # Never leave an outer migration transaction able to commit outside the scope.
            for db in guard._registries:
                db.close()


@contextmanager
def registry(guard):
    engine = create_engine('sqlite://', creator=guard.connect_registry, poolclass=NullPool)
    try:
        with engine.begin() as conn:
            conn.exec_driver_sql('PRAGMA foreign_keys=ON')
            conn.exec_driver_sql('BEGIN IMMEDIATE')
            yield conn
            guard.require_live()
    finally:
        engine.dispose()


def seal_main(guard, *, stamp=True):
    from storage.device_cutover import seal_schedule
    with registry(guard) as conn:
        seal_schedule(conn, guard=guard)
        if stamp:
            # Storage-unit fixture only. It seals explicitly, outside Alembic;
            # it cannot demonstrate that a shipping service reaches this stamp.
            from storage.device_migration_target import device_boundary
            from storage.migrations import _script_directory, alembic_config
            boundary = device_boundary(_script_directory(alembic_config(paths.get_sqlite_state_path())))
            conn.exec_driver_sql('UPDATE alembic_version SET version_num=?', (boundary.revision,))
