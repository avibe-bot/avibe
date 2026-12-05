"""Storage-only test issuer, restricted to a controlled synthetic home and child set."""
from contextlib import contextmanager
import os
import time
from unittest.mock import patch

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
    from vibe import device_cutover_handoff as handoff
    # Storage tests run worker operations inline. Only the parent PID lookup
    # is synthetic; the descriptor, phase, birth token and deadline are real.
    with runtime.borrow_service_instance_lock(), patch.object(handoff.os, 'getppid', os.getpid):
        deadline = time.monotonic() + 120
        with handoff._move_scope(paths.get_sqlite_state_path(), handoff._parent(deadline), deadline) as guard:
            yield guard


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
