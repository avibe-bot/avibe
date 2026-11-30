"""Candidate service's one startup handoff, entered only by a build shipping the cut.

The live UI gate, service lifetime lock and completed process census belong to
this thread. Restart status, command arguments and environment never grant admission.
"""
from __future__ import annotations

from contextlib import closing, contextmanager, ExitStack
from dataclasses import dataclass
import json
import os
from pathlib import Path
import sqlite3
import stat
import sys
import tempfile
import threading
import time

import psutil

from config import paths
from config.atomic_io import write_atomic
from storage import device_cutover_admission as admission
from storage.compatibility import read_compatibility_epoch
from storage.lock import MigrationLockTimeout
from vibe import device_cutover_processes as processes
from vibe import runtime

_CUT_EPOCH = 4
_PHASE_KEY = 'device.storage.cut.v1'
_RESTART_TRIGGER = 'device-storage-handoff'
# Leave ordinary controller startup its own budget. A deadline abandons this
# attempt; it is never evidence that a generation exited.
_DRAIN_SECONDS = 15.0


class DeviceNotReady(RuntimeError):
    code = 'device_channel_not_ready'


@dataclass(frozen=True)
class GuardHeld:
    guard: admission.CutoverAdmissionGuard

    def before_preparation(self):
        self.guard.require_live()


@dataclass(frozen=True)
class DeviceDeferred:
    reason: str

    def before_preparation(self):
        # S3 must bind the common migration owner before registering the cut:
        # only a live grant targets it; every deferred caller targets its parent.
        from alembic.script import ScriptDirectory
        from storage.migrations import alembic_config, declared_compatibility_epoch

        graph = ScriptDirectory.from_config(alembic_config(paths.get_sqlite_state_path()))
        if declared_compatibility_epoch(graph, set(graph.get_heads())) >= _CUT_EPOCH:
            raise InvalidCutoverState('Deferred device start requires the pre-cut migration fence')


class InvalidCutoverState(RuntimeError):
    pass


def cut_state() -> str:
    try:
        return _read_cut_state()
    except sqlite3.OperationalError as exc:
        from storage.migrations import _needs_hot_journal_recovery

        if not _needs_hot_journal_recovery(exc, paths.get_sqlite_state_path()):
            raise
        # This is not fresh or evidence of a phase. Only the migration owner's
        # capacity-admitted recovery may resolve it, after all predecessors exit.
        return 'registry_recovery'


def _read_cut_state() -> str:
    """Decide from the main registry only. No ordinary store/ORM/repair path.

    In particular a corrupt paired receipt must not send startup back through
    either seal. The read-only registry transaction observes committed WAL too;
    an immutable view of a live main database could miss its last commit.
    """
    path = paths.get_sqlite_state_path()
    try:
        info = path.lstat()
    except FileNotFoundError:
        if any(os.path.lexists(str(path) + suffix) for suffix in ('-wal', '-shm', '-journal')):
            raise InvalidCutoverState('Main registry missing with SQLite recovery files present') from None
        return 'initial'
    if not stat.S_ISREG(info.st_mode) or not info.st_size:
        raise InvalidCutoverState('Cannot identify the device storage registry')
    with closing(sqlite3.connect(path.absolute().as_uri() + '?mode=ro', uri=True, timeout=0)) as db:
        db.execute('PRAGMA query_only=ON')
        db.execute('BEGIN')
        epoch = read_compatibility_epoch(db)
        # A cut receipt with a missing epoch is damage, not a predecessor.
        # The metadata table itself is absent in some pre-protocol registries.
        has_meta = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='state_meta'").fetchone()
        row = (db.execute('SELECT 1 FROM state_meta WHERE key=?', (_PHASE_KEY,)).fetchone() if has_meta else None)
        if epoch is None:
            if row is not None or not db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='alembic_version'"
            ).fetchone() or not db.execute('SELECT 1 FROM alembic_version WHERE length(version_num)>0 LIMIT 1').fetchone():
                raise InvalidCutoverState('Unrecognized device storage registry')
            return 'predecessor'
        if epoch < _CUT_EPOCH and row is None:
            return 'predecessor'
        if epoch != _CUT_EPOCH or row is None:
            raise InvalidCutoverState('Device storage cut receipt does not match the registry epoch')
        from storage import device_cutover as cut

        try:
            record = cut._phase(db)  # The same bounded receipt parser used by recovery.
        except (admission.CutoverNotReady, TypeError, ValueError, RecursionError) as exc:
            raise InvalidCutoverState('Malformed device storage cut receipt') from exc
        if record['main_file'] != [info.st_dev, info.st_ino]:
            raise InvalidCutoverState('Device storage cut receipt names a different registry')
        phase = record['phase']
        if phase == 'paired':
            cut.open_paired_source(db)  # No private SQLite open.
        return phase


def _status_path() -> Path:
    # Never use restart_status.json: the HTTP status renderer returns it verbatim.
    return paths.get_runtime_dir() / 'device-handoff.json'


def _status(reason: str, generation: processes.Generation | None = None) -> None:
    payload = {'reason': reason, 'code': DeviceNotReady.code,
               'writer_pid': os.getpid(), 'writer_start': runtime.process_start_token(os.getpid())}
    if generation is not None:
        payload.update(pid=generation.pid, start=generation.start)
    write_atomic(_status_path(), json.dumps(payload))


def local_status() -> dict | None:
    entry = runtime.read_json(_status_path())
    if not isinstance(entry, dict) or entry.get('reason') not in {
        'waiting_for_previous_ui', 'waiting_for_previous_service', 'waiting_for_new_listener',
        'coverage_unknown', 'waiting_for_admission', 'sealing',
    }:
        return None
    # A dead startup/supervisor cannot still be waiting or sealing. Keep an
    # explicit refusal: it is the last attempt's outcome, not an active wait.
    pid, start = entry.get('writer_pid'), entry.get('writer_start')
    if type(pid) is not int or pid <= 0 or not isinstance(start, str) or not start:
        return None
    if entry['reason'] != 'coverage_unknown' and runtime.process_start_token(pid) != start:
        return None
    return entry


def previous_service() -> set[processes.Generation]:
    """Capture the lock record before acquire replaces it. Absence is not proof."""
    record = runtime.read_service_instance_lock_record() or {}
    pid, start = record.get('pid'), record.get('start_token')
    if type(pid) is int and pid > 0 and pid != os.getpid() and isinstance(start, str) and start:
        return {processes.Generation(pid, start, 'service')}
    return set()


def _role_pids() -> dict[str, int | None]:
    return {'ui': runtime._read_pid_file(paths.get_runtime_ui_pid_path()),
            'service': runtime._read_pid_file(paths.get_runtime_pid_path())}


def _unchanged_stop(records: dict[str, int | None], generations: set[processes.Generation]) -> bool:
    if records != _role_pids():
        return False
    for role, pid in records.items():
        if not pid:
            continue
        try:
            if psutil.Process(pid).status() == psutil.STATUS_ZOMBIE:
                continue
            token = runtime.process_start_token(pid)
            if token is None or processes.Generation(pid, token, role) not in generations:
                return False
        except psutil.NoSuchProcess:
            continue  # This recorded process no longer needs a stop.
        except (psutil.Error, OSError):
            return False
    return True


def stopped_generations() -> set[processes.Generation]:
    """Precondition for promoting the existing stop, not admission to storage."""
    retained = previous_service()
    for _ in range(3):
        records = _role_pids()
        try:
            # A retained record requires an exit wait; it cannot, by itself,
            # classify its occupant as a stop target. Re-observe that role.
            recorded = processes.recorded_pids() | {g.pid for g in retained}
            observed = processes.discover(retained=set(), recorded=recorded)
            retained = {g for g in retained if not g.exited()} | observed
        except processes.CoverageUnknown:
            _status('coverage_unknown')
            raise
        if _unchanged_stop(records, observed):
            return {g for g in retained if g.role == 'service' or g.pid == records['ui']}
    _status('coverage_unknown')
    raise processes.CoverageUnknown('Recorded restart targets could not be verified')


def wait_for_stopped(generations: set[processes.Generation]) -> None:
    deadline = time.monotonic() + _DRAIN_SECONDS
    try:
        for generation in sorted(generations, key=lambda item: (item.role, item.pid)):
            if not generation.exited():
                _status('waiting_for_previous_' + generation.role, generation)
                while not generation.exited():
                    if time.monotonic() >= deadline:
                        return  # Not an exit proof. The candidate must rediscover.
                    time.sleep(0.1)
    except processes.CoverageUnknown:
        _status('coverage_unknown')
        raise


def service_ready_before_ui(service_pid: int) -> int:
    """One ordinary readiness budget, including its bounded database-prep allowance."""
    pid = runtime.wait_for_service_ready(service_pid, timeout=runtime.SERVICE_SLOW_START_TIMEOUT_SECONDS)
    if pid is None:
        raise DeviceNotReady('Service did not complete its device storage handoff')
    return pid


def _active_supervisor() -> dict | None:
    from vibe.upgrade import restart_record_is_pending

    path = runtime.get_restart_status_path()
    entry = runtime.read_json(path) or {}
    return entry if restart_record_is_pending(entry, path) else None


class _Abandon(Exception):
    def __init__(self, reason, generation=None):
        self.reason, self.generation = reason, generation


class _RequestRestart(_Abandon):
    def __init__(self, generation, records, generations):
        super().__init__('waiting_for_previous_ui', generation)
        self.records, self.generations = records, generations


def _drain(previous: set[processes.Generation]) -> None:
    recorded = processes.recorded_pids()
    live = processes.discover(retained=previous, recorded=recorded)
    announced = None
    deadline = time.monotonic() + _DRAIN_SECONDS
    next_check = 0.0
    while live:
        # Retiring reload parents and a service's last worker can legitimately
        # outlive their records. Do not signal them or discard their identity.
        current = min(live, key=lambda item: (item.role, item.pid))
        if current != announced:
            _status('waiting_for_previous_' + current.role, current)
            announced = current
        if time.monotonic() >= next_check:
            # Status can keep naming a retiring P long after the real UI PID
            # file publishes Q. Only the *currently published* UI is a stop
            # target. Rediscover a new publication rather than signalling P.
            roles = _role_pids()
            if roles['ui'] and not any(g.role == 'ui' and g.pid == roles['ui'] for g in live):
                updated = processes.recorded_pids()
                if roles['ui'] not in recorded or updated != recorded:
                    recorded = updated
                    live = processes.discover(retained=live, recorded=recorded)
            published = next((g for g in live if g.role == 'ui' and g.pid == roles['ui']), None)
            job = _active_supervisor()
            serving = next((g for g in live if g.role == 'ui' and g != published and processes.has_listener(g)), None)
            stopped = job is not None and 'wait_service_lock_release_seconds' in (job.get('stage_durations') or {})
            if published is not None and stopped and processes.has_container_ui_supervisor(published):
                raise processes.CoverageUnknown
            incumbent = published or serving
            if incumbent is not None and (job is None or stopped or serving is not None):
                if job is not None:
                    raise _Abandon('waiting_for_previous_ui', incumbent)  # join; never recursively seed
                own_start = runtime.process_start_token(os.getpid())
                if not own_start:
                    raise processes.CoverageUnknown
                raise _RequestRestart(incumbent, roles, live | {processes.Generation(os.getpid(), own_start, 'service')})
            next_check = time.monotonic() + 2
        if time.monotonic() >= deadline:
            raise _Abandon('waiting_for_previous_' + current.role, current)
        time.sleep(0.1)
        if not runtime.current_process_owns_service_instance():
            raise processes.CoverageUnknown
        if time.monotonic() >= deadline:
            raise _Abandon('waiting_for_previous_' + current.role, current)
        live = {g for g in live if not g.exited()}
        if not live:
            recorded = processes.recorded_pids()
            live = processes.discover(retained=set(), recorded=recorded)


def _publish_initial_registry(main):
    """Publish one closed, fully stamped database; a failed attempt owns only its staging dir."""
    from config.atomic_io import _fsync_directory
    from storage.migrations import INITIAL_REVISION, run_migrations
    from storage.mobile_store_file import rename_exclusive

    with tempfile.TemporaryDirectory(prefix='.handoff-', dir=main.parent) as directory:
        staged = Path(directory) / main.name
        run_migrations(staged, revision=INITIAL_REVISION, prune_backups_after_upgrade=False)
        with closing(sqlite3.connect(staged)) as db:
            if (db.execute('PRAGMA journal_mode=DELETE').fetchone() != ('delete',)
                    or db.execute('SELECT version_num FROM alembic_version').fetchall() != [(INITIAL_REVISION,)]):
                raise InvalidCutoverState('Cannot publish incomplete initial registry')
        if cut_state() != 'initial':
            raise InvalidCutoverState('Instance registry changed during initialization')
        if os.name == 'nt':
            os.rename(staged, main)  # Windows rename already refuses an existing destination.
        else:
            rename_exclusive(staged, main)
        _fsync_directory(main.parent)


def _drained_registry():
    """Called holding the ordinary migration lock through preparation and pairing."""
    from storage.migrations import guard_source_checkout_default_state_migration, preflight_for_write

    main = paths.get_sqlite_state_path()
    guard_source_checkout_default_state_migration(main)
    phase = cut_state()
    if phase == 'registry_recovery':
        preflight_for_write(main)
        phase = _read_cut_state()
    if phase == 'initial':
        _publish_initial_registry(main)
        phase = _read_cut_state()
    return phase, admission._location()


@contextmanager
def _reconciled_storage(held, gate, borrow, previous):
    """The sole runtime issuer. No separate factory taking an all-clear."""
    ui_path = paths.get_runtime_dir() / 'ui-start.lock'
    acquisition = gate.held_acquisition(ui_path)
    holder = (os.getpid(), threading.current_thread(), runtime.process_start_token(os.getpid()))
    def location():
        return (admission._inode(paths.get_vibe_remote_dir(), directory=True),
                admission._inode(paths.get_runtime_dir(), directory=True), admission._inode(runtime.get_service_lock_path()))
    origin = location()
    def check_exclusion():
        if (not holder[2] or not runtime.service_borrow_is_live(borrow) or acquisition is None
                or gate.held_acquisition(ui_path) is not acquisition or location() != origin):
            raise processes.CoverageUnknown
    check_exclusion()
    _drain(previous)
    check_exclusion()
    from storage.lock import MigrationFileLock, migration_lock_path_for

    try:
        held.enter_context(MigrationFileLock(migration_lock_path_for(paths.get_sqlite_state_path()),
                                             timeout_seconds=_DRAIN_SECONDS))
    except MigrationLockTimeout:
        raise _Abandon('waiting_for_admission') from None
    phase, binding = _drained_registry()
    check_exclusion()
    if phase == 'paired':
        yield
        return
    if binding[:3] != origin:
        raise processes.CoverageUnknown
    guard = admission.CutoverAdmissionGuard(gate, acquisition, borrow, holder, binding)
    token = admission._completed_handoff.set(guard)
    try:
        guard.require_live()
        _status('sealing')
        from storage.device_cutover import verify_sealed_source

        if phase in ('main', 'sealed'):
            # The main migration already committed. Finish forward before
            # letting normal startup construct a store or a controller.
            with runtime.service_database_preparation():
                verify_sealed_source(guard=guard)
            yield GuardHeld(guard)
        else:
            yield GuardHeld(guard)  # Includes Alembic stamp and outer commit.
            with runtime.service_database_preparation():
                verify_sealed_source(guard=guard)
    finally:
        admission._completed_handoff.reset(token)
        for db in guard._registries:
            db.close()
    _status('waiting_for_new_listener')


def current_guard():
    """Borrowed by the breaking revision on this same startup thread only."""
    guard = admission._completed_handoff.get()
    if guard is None:
        raise DeviceNotReady('Device storage migration requires the service handoff')
    guard.require_live()
    return guard


def alembic_guard(url: str):
    """Borrow only in the issuer thread, and never redirect a different DB.

    Absence is ordinary Alembic behavior, not permission for a breaking
    revision. The revision itself must require current_guard().
    """
    guard = admission._completed_handoff.get()
    if guard is not None:
        from storage.db import sqlite_url

        guard.require_live()
        if url != sqlite_url(paths.get_sqlite_state_path()):
            raise InvalidCutoverState('Guarded migration target is not the instance registry')
    return guard


@contextmanager
def _admitted_start(previous: set[processes.Generation]):
    try:
        # Do not wait in reverse of offline maintenance's UI -> service order.
        # No proof exists on a failed try. Give up the service lock and start
        # afresh in canonical order, retaining any new predecessor record.
        with ExitStack() as held:
            borrow = held.enter_context(runtime.borrow_service_instance_lock())
            phase = cut_state()
            if phase == 'paired':
                yield
                return
            try:
                gate = held.enter_context(admission.CutoverUILease())
            except MigrationLockTimeout:
                _status('waiting_for_admission')
                held.close()  # End the borrow, not the lifetime lock.
                runtime.release_service_instance_lock()
                deadline = time.monotonic() + 5
                while True:
                    try:
                        gate = held.enter_context(admission.CutoverUILease())
                        break
                    except MigrationLockTimeout:
                        if time.monotonic() >= deadline:
                            runtime.acquire_service_instance_lock()  # Ordinary lifetime ownership, never a grant.
                            raise _Abandon('waiting_for_admission') from None
                        time.sleep(0.05)
                previous = previous | previous_service()
                borrow = held.enter_context(runtime.borrow_service_instance_lock())
                phase = cut_state()
                if phase == 'paired':
                    gate.release()  # Not migrating; no proof to keep.
                    yield
                    return
            with _reconciled_storage(held, gate, borrow, previous) as outcome:
                yield outcome
    except processes.CoverageUnknown:
        raise _Abandon('coverage_unknown') from None


@contextmanager
def storage_start():
    """Acquire the service lifetime lock already pinned; main owns final teardown."""
    from core import device_channel_release

    if not device_channel_release.SHIPS_V1:
        raise DeviceNotReady('This build does not issue a device storage handoff')
    previous = previous_service()
    with ExitStack() as held:
        for attempt in range(3):
            try:
                outcome = held.enter_context(_admitted_start(previous))
                break
            except _RequestRestart as request:
                from vibe.restart_supervisor import schedule_restart

                if not _unchanged_stop(request.records, request.generations):
                    if attempt < 2:
                        previous |= {g for g in request.generations if g.pid != os.getpid()}
                        runtime.release_service_instance_lock()
                        previous |= previous_service()
                        continue
                    reason, generation = 'coverage_unknown', None
                else:
                    reason, generation = request.reason, request.generation
                    if _active_supervisor() is None:
                        from vibe.upgrade import _get_source_checkout_root

                        checkout = _get_source_checkout_root()
                        try:
                            schedule_restart(trigger=_RESTART_TRIGGER, scope='all', python_executable=sys.executable,
                                             source_checkout=Path(checkout) if checkout else None)
                        except (OSError, RuntimeError, TimeoutError):
                            # A failed restart seed is not a reason to lose ordinary service startup.
                            import logging
                            logging.getLogger(__name__).warning('Device restart was not scheduled', exc_info=True)
            except _Abandon as refused:
                reason, generation = refused.reason, refused.generation
            _status(reason, generation)
            outcome = DeviceDeferred(reason)
            break
        # Outside the exception/retry boundary: never re-enter a failed migration.
        yield outcome
