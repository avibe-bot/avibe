"""One bounded, optional device-storage attempt for an already-owned service.

SQLite may spend arbitrary time inside a statement, and filesystem reads, fsync
and process enumeration do not accept a Python deadline. Run storage in a
short-lived child, not a future which can keep mutating a home after timeout.
The service owns discovery; only its private pipe can authorize the cut. No UI
lease, stop decision, restart job or installer participates.
"""
from __future__ import annotations

from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import threading
import time

from config import paths
from storage import device_cutover_admission as admission
from storage.lock import MigrationFileLock, MigrationLockTimeout, migration_lock_path_for
from vibe import device_cutover_processes as processes, runtime
from vibe.device_start_trace import trace
from vibe.device_storage_state import (
    BASELINE_KEY, DeviceStorageState, QUIET, READY, RESTAGE_KEY, UNUSABLE, UNUSABLE_KEY, WAITING,
)

_BUDGET = 10.0


def _current_page(generation):
    """Current entries publish their promise not to use private storage before activation."""
    if generation.role != 'ui':
        return False
    try:
        return runtime.read_json(paths.get_runtime_dir() / 'device-page.json') == {
            'pid': generation.pid, 'birth': generation.start,
        } and runtime.process_start_token(generation.pid) == generation.start
    except (ValueError, OSError):
        return False


def publish_page_entry():
    """Optional evidence for discovery, never a prerequisite for binding the page."""
    try:
        pid = os.getpid()
        if birth := runtime.process_start_token(pid):
            runtime.write_json(paths.get_runtime_dir() / 'device-page.json', {'pid': pid, 'birth': birth})
    except Exception:
        pass


def _drained(previous, deadline):
    live = set(previous)
    while time.monotonic() < deadline:
        try:
            live = processes.discover(retained=live, recorded=processes.recorded_pids())
        except processes.CoverageUnknown as exc:
            trace('census', decision='wait', reason=exc.blocker.reason if exc.blocker else 'unknown')
            return False
        if not any(not _current_page(g) for g in live):
            trace('census', decision='clear')
            return True
        if any(g.role == 'ui' and not _current_page(g) for g in live):
            trace('census', decision='wait', reason='respawning_ui')
            return False
        time.sleep(min(.1, max(0, deadline - time.monotonic())))
    trace('census', decision='wait', reason='timeout')
    return False


def previous_service():
    record = runtime.read_service_instance_lock_record() or {}
    pid, birth = record.get('pid'), record.get('start_token')
    return {processes.Generation(pid, birth, 'service')} if (
        type(pid) is int and pid > 0 and pid != os.getpid() and processes.valid_birth(birth)) else set()


def prepare_device_storage(*, previous=(), missing_main=False) -> DeviceStorageState:
    """Return a feature result within one wall-clock budget, including census and staging."""
    deadline = time.monotonic() + _BUDGET - .1  # leave time to cancel and return
    result = [WAITING]
    child = []
    cancelled = threading.Event()
    done = threading.Event()

    def attempt():
        process = None
        try:
            trace('service-start')
            if not runtime.current_process_owns_service_instance():
                trace('service-end', exit_kind='no-owner')
                return
            root = str(Path(__file__).resolve().parents[1])
            code = ('import sys;sys.path.insert(0,sys.argv.pop(1));'
                    'from vibe.device_cutover_handoff import _worker;_worker()')
            from storage.migrations import alembic_dir
            process = subprocess.Popen([sys.executable, '-IB', '-c', code, root, str(deadline), str(int(missing_main)),
                                        str(alembic_dir())],
                                       stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                       text=True, encoding='ascii')
            child.append(process)
            trace('spawn')
            if cancelled.is_set():
                return
            reply = process.stdout.readline(32).strip()
            if reply == 'census':
                # Draining is opportunistic. Reserve half the remaining budget
                # for the worker to finish the move or classify and return the
                # wait; a long-lived predecessor must not consume that time.
                now = time.monotonic()
                clear = _drained(previous, now + max(0., deadline - now) / 2)
                if cancelled.is_set():
                    return
                process.stdin.write('clear\n' if clear else 'wait\n')
                process.stdin.flush()
                reply = process.stdout.readline(32).strip()
            code = process.wait(timeout=max(0, deadline - time.monotonic()))
            if not code and not cancelled.is_set():
                result[0] = {'ready': READY, 'quiet': QUIET, 'unusable': UNUSABLE}.get(reply, WAITING)
                trace('service-end', exit_kind=result[0].state)
            else:
                trace('service-end', exit_kind='child-error')
        except Exception:
            trace('service-end', exit_kind='unexpected')
        finally:
            if process is not None:
                try:
                    if process.poll() is None:
                        process.kill()
                    process.wait()
                finally:
                    process.stdin.close()
                    process.stdout.close()
            done.set()

    try:
        threading.Thread(target=attempt, daemon=True, name='device-storage-start').start()
        if done.wait(max(0, deadline - time.monotonic())):
            return result[0]
        cancelled.set()
        if child and child[0].poll() is None:
            child[0].kill()  # Only the exact child we spawned. The helper thread reaps it.
        trace('service-end', reason='timeout', exit_kind='timeout')
    except Exception:
        cancelled.set()
    return WAITING


def current_guard():
    guard = admission._completed_handoff.get()
    if guard is None:
        raise admission.CutoverNotReady('No active device move')
    guard.require_live()
    return guard


def alembic_guard(url):
    guard = admission._completed_handoff.get()
    if guard is not None:
        from storage.db import sqlite_url
        guard.require_live()
        if url != sqlite_url(guard._registry.path):
            raise admission.CutoverNotReady('Unexpected device migration registry')
    return guard


@contextmanager
def _move_scope(main, parent, deadline, *, binding=None):
    if binding is None:
        binding = admission.RegistryBinding(main)
    holder = (os.getpid(), threading.current_thread())
    guard = admission.CutoverAdmissionGuard(parent, deadline, holder, admission._location(), binding)
    token = admission._completed_handoff.set(guard)
    try:
        guard.require_live()
        yield guard
    finally:
        admission._completed_handoff.reset(token)
        for db in guard._registries:
            db.close()


@contextmanager
def _marker_writer(binding, deadline):
    """Change metadata only on the registry selected for this worker's attempt."""
    from storage.device_detach import owned_parent

    with MigrationFileLock(migration_lock_path_for(binding.path), timeout_seconds=0):
        _parent(deadline)
        owned_parent(paths.get_state_dir(), binding.original)
        with closing(binding.open_writer(sqlite3.connect, timeout=0)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            binding.check()
            yield db
            binding.check()
            _parent(deadline)


def _meta(binding, deadline, key, value):
    with _marker_writer(binding, deadline) as db:
        db.execute("INSERT INTO state_meta(key,value_json,updated_at) VALUES(?,?,CURRENT_TIMESTAMP) "
                   "ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json,updated_at=excluded.updated_at",
                   (key, json.dumps(value, separators=(',', ':'))))


def _parent(deadline):
    pid = os.getppid()
    record = runtime.read_service_instance_lock_record() or {}
    if time.monotonic() >= deadline:
        failed = 'parent-deadline'
    elif record.get('pid') != pid:
        failed = 'parent-pid'
    elif not record.get('start_token') or record['start_token'] != runtime.process_start_token(pid):
        failed = 'parent-token'
    elif record.get('phase') not in (runtime.SERVICE_PHASE_STARTING, runtime.SERVICE_PHASE_MIGRATING):
        failed = 'parent-phase'
    elif runtime.service_instance_lock_available() != (False, pid):
        failed = 'parent-lock'
    else:
        return pid, record['start_token']
    trace(failed)
    raise admission.CutoverBusy('No starting service owns this move')


def _attempt(main, deadline, missing_main, script_location=None, *, binding=None):
    from storage import device_cutover as cut, device_empty_move as empty
    from storage.device_detach import DetachUnavailable, owned_parent
    from storage.device_pool_erase import CLEANUP_ONLY, INTENT
    from vibe.binding_admission import reset_in_progress
    from storage.device_legacy_attach import stage_paired_start
    from storage.device_move_space import move_has_space

    trace('parent-check')
    parent = _parent(deadline)
    if binding is None:
        binding = admission.RegistryBinding(main)
    binding.check()
    try:
        owned_parent(paths.get_state_dir(), main)
    except DetachUnavailable:
        # Do not write a diagnostic into another home's physical registry.
        return UNUSABLE
    trace('registry-lock')
    with MigrationFileLock(migration_lock_path_for(main), timeout_seconds=0):
        trace('inspect')
        with closing(sqlite3.connect(main.as_uri() + '?mode=ro', uri=True, timeout=0)) as db:
            db.execute('BEGIN')
            if db.execute('SELECT 1 FROM state_meta WHERE key IN (?,?,?) LIMIT 1',
                          (UNUSABLE_KEY, INTENT, CLEANUP_ONLY)).fetchone():
                return UNUSABLE
            if reset_in_progress():
                trace('inspect', exit_kind='reset')
                return WAITING
            restage = db.execute('SELECT 1 FROM state_meta WHERE key=?', (RESTAGE_KEY,)).fetchone()
            new_registry = db.execute("SELECT 1 FROM state_meta WHERE key='device.storage.new-registry.v1'").fetchone()
            if (missing_main or new_registry) and not empty.both_siblings_absent(main):
                raise admission.CutoverNotReady('No registry for existing private storage')
            record = cut._phase(db)
            phase = record['phase']
            cached = db.execute('SELECT CASE WHEN length(value_json)<2048 THEN value_json END '
                                'FROM state_meta WHERE key=?', (BASELINE_KEY,)).fetchone()
            try:
                cached = json.loads(cached[0]) if cached else None
            except (ValueError, TypeError):
                cached = None
            verified = []
            if phase == 'paired' and not cut.completed_start_private_available(db, cached=cached, verified=verified):
                raise admission.CutoverNotReady('Private generation unavailable')
        if phase != 'paired':
            trace('space')
            if not move_has_space(main, main.parent / 'mobile'):
                trace('space', exit_kind='low-space')
                return WAITING if empty.has_device_data(main) else QUIET
            print('census', flush=True)
            if sys.stdin.readline(16) != 'clear\n':
                return WAITING if empty.has_device_data(main) else QUIET
            trace('move')
            with _move_scope(main, parent, deadline, binding=binding) as guard:
                if new_registry:
                    guard.require_live()
                    if not empty.both_siblings_absent(main):
                        raise admission.CutoverNotReady('No registry for existing private storage')
                    with _marker_writer(binding, deadline) as db:
                        db.execute("DELETE FROM state_meta WHERE key='device.storage.new-registry.v1'")
                if not (record.get('empty_move') and empty.resume_empty(main, script_location=script_location)):
                    cut.verify_sealed_source(guard=guard)
            trace('verify')
            with closing(sqlite3.connect(main.as_uri() + '?mode=ro', uri=True, timeout=0)) as db:
                db.execute('BEGIN')
                if not cut.completed_start_private_available(db, verified=verified):
                    raise admission.CutoverNotReady('Private generation unavailable')
        if verified and verified[0] != cached:
            _meta(binding, deadline, BASELINE_KEY, verified[0])
        try:
            trace('stage')
            stage_paired_start(proof=verified[0] if verified else None)
        except sqlite3.OperationalError as exc:
            # SQLITE_ERROR includes programmer errors as well as schema damage.
            # Only a missing part of the stored schema establishes a bad home.
            if str(exc).startswith(('no such table:', 'no such column:', 'table has no column named ')):
                raise admission.CutoverNotReady('Stored device schema is incomplete') from exc
            raise
        if restage:
            with _marker_writer(binding, deadline) as reg:
                reg.execute('DELETE FROM state_meta WHERE key=?', (RESTAGE_KEY,))
    return READY


def _worker():
    from storage.device_legacy_cut import InvalidLegacyData

    main = paths.get_sqlite_state_path().absolute()
    result = WAITING
    binding = None
    try:
        trace('worker-bind')
        deadline = float(sys.argv[1])
        binding = admission.RegistryBinding(main)
        result = _attempt(main, deadline, sys.argv[2] == '1', sys.argv[3], binding=binding)
    except (admission.CutoverBusy, MigrationLockTimeout, OSError) as exc:
        trace('worker-end', exit_kind='busy' if isinstance(exc, admission.CutoverBusy) else
              'lock' if isinstance(exc, MigrationLockTimeout) else 'filesystem')
    except (admission.CutoverNotReady, InvalidLegacyData, ValueError, KeyError, TypeError, sqlite3.DatabaseError) as exc:
        # Contention and I/O are not format diagnoses. Unexpected programming
        # errors are retryable; don't bind this home permanently to a bug.
        trace('worker-end', exit_kind='sqlite' if isinstance(exc, sqlite3.Error) else 'invalid')
        if not isinstance(exc, sqlite3.Error) or admission.sqlite_corruption(exc):
            result = UNUSABLE
            try:
                if binding is not None:
                    _meta(binding, deadline, UNUSABLE_KEY, True)
            except Exception:
                pass
    except Exception:
        trace('worker-end', exit_kind='unexpected')
    trace('worker-end', exit_kind='quiet' if result.quiet else result.state)
    print('quiet' if result.quiet else result.state, flush=True)
