"""Candidate service's one startup handoff, entered only by a build shipping the cut.

The live UI gate, service lifetime lock and completed process census belong to
this thread. Restart status, command arguments and environment never grant admission.
"""
from __future__ import annotations

from contextlib import closing, contextmanager, ExitStack, nullcontext
from dataclasses import dataclass
import json
import math
from time import time as wall_time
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
from storage.compatibility import CompatibilityEpochError, read_compatibility_epoch
from storage.lock import MigrationLockTimeout
from vibe import device_cutover_processes as processes
from vibe import runtime
from vibe.device_start_result import REFUSALS, REGISTRY_REFUSALS as _REGISTRY_REFUSALS, STORAGE_REFUSALS, start_result

_RESTART_TRIGGER = 'device-storage-handoff'
# Leave ordinary controller startup its own budget. A deadline abandons this
# attempt; it is never evidence that a generation exited.
_DRAIN_SECONDS = 15.0


class DeviceNotReady(RuntimeError):
    code = 'device_channel_not_ready'

    def __init__(self, message, last_observed_blocker: processes.Blocker | None = None):
        super().__init__(message)
        self.last_observed_blocker = last_observed_blocker


def require_service_owner():
    if not runtime.current_process_owns_service_instance():
        raise runtime.ServiceAlreadyRunningError(lock_path=runtime.get_service_lock_path())


@dataclass(frozen=True)
class GuardHeld:
    guard: admission.CutoverAdmissionGuard

    def before_preparation(self):
        require_service_owner()
        with guarded_storage_result():
            self.guard.require_live()


@dataclass(frozen=True)
class OrdinaryPreparation:
    def before_preparation(self):
        require_service_owner()


@dataclass(frozen=True)
class PreCutDeferred:
    reason: str
    last_observed_blocker: processes.Blocker | None = None

    def before_preparation(self):
        require_service_owner()
        # Recheck the actual registry before any configuration-backed store
        # bootstraps. The migration owner repeats the selection under its lock.
        from storage.device_migration_target import cut_epoch, device_boundary
        from storage.migrations import alembic_config, declared_compatibility_epoch, preflight_database
        from alembic.script import ScriptDirectory

        path = paths.get_sqlite_state_path()
        with _terminal_storage_check('registry_phase_unknown'):
            cfg = alembic_config(path)
            decision = preflight_database(path, cfg=cfg, read_only=True)
            graph = ScriptDirectory.from_config(cfg)
            cut = device_boundary(graph)
            if decision.compatible_open:
                # target() excluded cut evidence in the same snapshot in which
                # preflight verified the unfamiliar stamp, epoch and schema.
                # The parent is a fence, not a request to restamp the database.
                if (cut is not None and decision.effective_revision == cut.down_revision
                        and decision.compatibility_epoch is not None and decision.compatibility_epoch < cut_epoch(cut)):
                    return
                raise InvalidCutoverState('Compatible open did not verify a pre-cut registry')
            targets = {rev.revision for rev in graph.get_revisions(decision.effective_revision)}
            if cut is None or declared_compatibility_epoch(graph, targets) >= cut_epoch(cut):
                raise InvalidCutoverState('Deferred device start requires the pre-cut migration fence')


@dataclass(frozen=True)
class PartialCutDeferred:
    reason: str
    last_observed_blocker: processes.Blocker | None = None

    def before_preparation(self):
        raise DeviceNotReady('Partial device storage cut requires fresh recovery admission', self.last_observed_blocker)


@dataclass(frozen=True)
class Paired:
    private_available: bool

    def before_preparation(self):
        require_service_owner()


@dataclass(frozen=True)
class RegistryUnknown:
    reason: str = 'registry_phase_unknown'

    def before_preparation(self):
        if self.reason == 'registry_recovery_files_present':
            raise InvalidCutoverState('Cannot initialize the registry with unattributed SQLite recovery files present')
        if self.reason == 'registry_link_target_missing':
            raise InvalidCutoverState('Registry link target is missing')
        raise InvalidCutoverState('Cannot establish the device storage registry phase')


class InvalidCutoverState(RuntimeError):
    pass


class _MissingRegistryTarget(InvalidCutoverState):
    pass


class _RegistryRecoveryFiles(InvalidCutoverState):
    pass


def _sqlite_contention(exc):
    return isinstance(exc, admission.CutoverBusy) or admission.sqlite_contention(exc)


def guarded_storage_result():
    """Report only for the service issuer's thread; never for ordinary preparation."""
    guard = admission._completed_handoff.get()
    if guard is None or guard._holder[:2] != (os.getpid(), threading.current_thread()):
        return nullcontext()
    return _terminal_storage_check('device_recovery_failed', busy_reason='device_recovery_busy')


@contextmanager
def _terminal_storage_check(reason, *, busy_reason='registry_busy'):
    """Record failure of this storage operation, never substitute a diagnostic error."""
    try:
        yield
    except Exception as exc:
        try:
            from sqlalchemy.exc import DBAPIError

            storage_error = exc.orig if isinstance(exc, DBAPIError) else exc
            busy = isinstance(storage_error, MigrationLockTimeout) or _sqlite_contention(storage_error)
            _status(busy_reason if busy else reason)
        except Exception:
            # A full or unreadable volume can also prevent publication. The
            # launch must still fail with the original storage exception.
            pass
        raise


def cut_state(*, budget_seconds: float = 5.0) -> str:
    # Share the ordinary sqlite3.connect read budget (5 seconds), not one
    # budget per retry. LOCKED can return before SQLite's busy handler waits.
    deadline = time.monotonic() + max(0.0, budget_seconds)
    while True:
        try:
            return _read_cut_state(timeout=max(0, deadline - time.monotonic()))
        except (sqlite3.OperationalError, admission.CutoverBusy) as exc:
            if _sqlite_contention(exc):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise  # Preserve ordinary preparation's SQLite error.
                time.sleep(min(0.05, remaining))
                continue
            from storage.migrations import _needs_hot_journal_recovery

            if not _needs_hot_journal_recovery(exc, paths.get_sqlite_state_path()):
                raise
            # Only admitted recovery can establish the phase of a hot journal.
            return 'registry_recovery'


def _read_cut_state(*, timeout) -> str:
    """Decide from the main registry only. No ordinary store/ORM/repair path.

    In particular a corrupt paired receipt must not send startup back through
    either seal. The read-only registry transaction observes committed WAL too;
    an immutable view of a live main database could miss its last commit.
    """
    from storage.db import inspect_registry_path, RegistryPathError

    path = paths.get_sqlite_state_path()
    try:
        inspect_registry_path(path, require_link_target=True)
    except RegistryPathError as exc:
        if exc.reason == 'registry_link_target_missing':
            raise _MissingRegistryTarget(str(exc)) from exc
        raise _RegistryRecoveryFiles(str(exc)) from exc
    try:
        entry = path.lstat()
    except FileNotFoundError:
        if any(os.path.lexists(str(path) + suffix) for suffix in ('-wal', '-shm', '-journal')):
            raise _RegistryRecoveryFiles('Main registry missing with SQLite recovery files present') from None
        return 'initial'
    try:
        info = path.stat()  # Ordinary startup follows a registry alias; a cut guard never does.
    except FileNotFoundError:
        if stat.S_ISLNK(entry.st_mode):
            raise _MissingRegistryTarget('Registry link target is missing') from None
        raise
    if not stat.S_ISREG(info.st_mode):
        raise InvalidCutoverState('Cannot identify the device storage registry')
    if info.st_size == 0:
        # Even a first-transaction journal is recovery evidence, not an
        # invitation to run the empty move over the database that owns it.
        if any(os.path.lexists(str(p) + suffix) for p in {path, path.resolve()}
               for suffix in ('-wal', '-shm', '-journal')):
            raise _RegistryRecoveryFiles('Empty main registry with SQLite recovery files present')
        return 'initial'
    with closing(sqlite3.connect(path.absolute().as_uri() + '?mode=ro', uri=True, timeout=timeout)) as db:
        db.execute('PRAGMA query_only=ON')
        db.execute('BEGIN')
        epoch = read_compatibility_epoch(db)
        # A cut receipt with a missing epoch is damage, not a predecessor.
        # The metadata table itself is absent in some pre-protocol registries.
        has_meta = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='state_meta'").fetchone()
        from storage.device_cutover import PHASE_KEY
        from storage.device_migration_target import cut_epoch, device_boundary
        from storage.migrations import _script_directory, alembic_config

        graph = _script_directory(alembic_config(path))
        boundary = device_boundary(graph)
        if boundary is None:
            raise InvalidCutoverState('Cannot identify the device storage cut in the installed graph')
        first = cut_epoch(boundary)
        row = (db.execute('SELECT 1 FROM state_meta WHERE key=?', (PHASE_KEY,)).fetchone() if has_meta else None)
        if row is None and (epoch is None or epoch < first):
            # Missing receipt alone is not evidence of pre-cut state if sealed
            # tables survived. Never restore, stamp or repair a partial cut here.
            from storage.device_cutover import MAIN_TABLES, PREFIX

            if any(db.execute('SELECT 1 FROM sqlite_master WHERE name=?', (PREFIX + t,)).fetchone() for t in MAIN_TABLES):
                raise InvalidCutoverState('Sealed schedule without a device storage cut receipt')
            if epoch is None and (not db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='alembic_version'"
            ).fetchone() or not db.execute('SELECT 1 FROM alembic_version WHERE length(version_num)>0 LIMIT 1').fetchone()):
                return 'uninitialized'  # Existing file, including zero bytes. Ordinary repair owns it.
            return 'predecessor'
        if epoch is None or epoch < first or row is None:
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
            cut.require_completed_main(db)  # A completed cut does not depend on today's Health store.
        else:
            if epoch != first:
                raise InvalidCutoverState('Incomplete cut has advanced past its breaking epoch')
            _require_cut_revision(db, graph, boundary, first, cut)
        return phase


def _require_cut_revision(db, graph, boundary, first, cut):
    """A partial cut is the exact breaking stamp and its sealed main shape, not 'at head'."""
    from storage.migration_policy import classify_migration_source
    from storage.migrations import declared_compatibility_epoch

    stamps = db.execute('SELECT version_num FROM alembic_version LIMIT 2').fetchall()
    if stamps != [(boundary.revision,)]:
        raise InvalidCutoverState('Unknown partial-cut revision')
    source = Path(boundary.path).read_text(encoding='utf-8')
    if (classify_migration_source(source).declared != 'breaking'
            or declared_compatibility_epoch(graph, {boundary.down_revision}) != first - 1):
        raise InvalidCutoverState('Partial cut does not carry the supported breaking revision')
    cut._main_names(db)
    for name in cut.MAIN_TABLES:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (cut.PREFIX + name,)).fetchone():
            raise InvalidCutoverState('Partial cut is missing a sealed schedule table')


def _startup_phase():
    try:
        return cut_state()
    except _RegistryRecoveryFiles:
        return 'registry_recovery_files_present'
    except _MissingRegistryTarget:
        return 'registry_link_target_missing'
    except (sqlite3.DatabaseError, OSError, CompatibilityEpochError, InvalidCutoverState, admission.CutoverNotReady) as exc:
        if _sqlite_contention(exc):
            from storage.device_empty_move import released_health_protected
            if runtime.current_process_owns_service_instance() and released_health_protected(paths.get_sqlite_state_path()):
                _status('registry_busy')
            raise
        return 'registry_unreadable' if isinstance(exc, (sqlite3.DatabaseError, OSError)) else 'unknown'


def _unguarded(phase, reason, generation=None, blocker=None):
    require_service_owner()
    if phase == 'paired':
        from storage.device_cutover import completed_start_private_available

        path = paths.get_sqlite_state_path()
        try:
            with closing(sqlite3.connect(path.absolute().as_uri() + '?mode=ro', uri=True)) as db:
                db.execute('BEGIN')
                available = completed_start_private_available(db)
        except (OSError, sqlite3.DatabaseError, admission.CutoverNotReady) as exc:
            if _sqlite_contention(exc):
                _status('registry_busy')
                raise
            _status('registry_phase_unknown')
            return RegistryUnknown()
        if not available:
            _status('private_store_unavailable')  # Diagnostic, not proof of loss or authorization to replace.
        else:
            # This service owns startup and has proved the pair. A refusal from
            # a previous launch must not be rendered as the current outcome.
            _remove_status_file(_status_path())
        return Paired(private_available=available)
    if phase == 'predecessor':
        # Negative cut evidence alone doesn't make a foreign/corrupt stamp a
        # verified predecessor. Ask the ordinary owner, read-only, and never
        # recover or reinterpret an incompatible registry on deferral.
        from storage.migrations import IncompatibleDatabaseRevisionError, preflight_database
        try:
            preflight_database(paths.get_sqlite_state_path(), read_only=True)
        except (IncompatibleDatabaseRevisionError, sqlite3.DatabaseError, OSError) as exc:
            if _sqlite_contention(exc):
                _status('registry_busy')
                raise
            phase = 'unknown'
    if generation is not None:
        blocker = generation.blocker('awaiting_exit')
    if phase in ('initial', 'uninitialized', 'predecessor'):
        if not _has_device_data():
            return PreCutDeferred(reason, blocker)
        _status(reason, generation, blocker=blocker)
        return PreCutDeferred(reason, blocker)
    if phase in ('main', 'sealed'):
        _status('partial_cut_waiting_for_recovery', blocker=blocker)
        return PartialCutDeferred(reason, blocker)
    refusal = phase if phase in _REGISTRY_REFUSALS else 'registry_phase_unknown'
    _status(refusal)
    return RegistryUnknown(refusal)


def _ordinary_start(phase):
    if phase in _REGISTRY_REFUSALS or phase in ('paired', 'unknown', 'uninitialized'):
        return _unguarded(phase, 'registry_uninitialized')
    if phase == 'predecessor':
        info = paths.get_sqlite_state_path().lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            # An alias is usable by ordinary preparation but cannot be bound
            # to the cut guard. Don't replace it or tighten ordinary repair.
            return _unguarded(phase, 'coverage_unknown')
    return None


def _status_path() -> Path:
    # Never use restart_status.json: the HTTP status renderer returns it verbatim.
    return paths.get_runtime_dir() / 'device-handoff.json'


def _status(reason: str, generation: processes.Generation | None = None, *, blocker: processes.Blocker | None = None) -> None:
    # Status is diagnostic on every path, including contention. Neither token
    # resolution nor a failed write may replace the outcome being reported.
    try:
        _publish_status(reason, generation, blocker=blocker)
    except Exception:
        pass


_listener_wait = None  # Only the publishing service can retire this diagnostic.


def _publish_status(reason, generation, *, blocker):
    global _listener_wait
    payload = {'reason': reason, 'code': DeviceNotReady.code, 'recorded_at': wall_time(),
               'writer_pid': os.getpid(), 'writer_start': runtime.process_start_token(os.getpid())}
    if generation is not None:
        blocker = generation.blocker('awaiting_exit')
        payload.update(pid=blocker.pid, start=blocker.start)
    if blocker is not None:
        payload['last_observed_blocker'] = blocker.fields()
    path = _status_path()
    write_atomic(path, json.dumps(payload))
    _listener_wait = (path, payload['recorded_at']) if reason == 'waiting_for_new_listener' else None


def _remove_status_file(path):
    try:
        info = path.lstat()
        if stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
            path.unlink()
    except OSError:
        pass  # An optional diagnostic is never a startup prerequisite.


async def retire_listener_wait():
    if _listener_wait is not None:
        import asyncio
        await asyncio.to_thread(_retire_own_wait, _listener_wait)


def _retire_own_wait(pending):
    global _listener_wait
    try:
        path, stamp = pending
        if pending == _listener_wait and path == _status_path():
            status = local_status() or {}
            if (status.get('reason') == 'waiting_for_new_listener' and status['writer_pid'] == os.getpid()
                    and status.get('recorded_at') == stamp and status['writer_start'] == runtime.process_start_token(os.getpid())):
                _remove_status_file(path)
            if not path.exists() or (status and status.get('recorded_at') != stamp):
                _listener_wait = None
    except Exception:
        pass  # Never turn a successful dispatch proof into a failure over a diagnostic.


def local_status() -> dict | None:
    return _read_local_status()


def refused_start_result(*, pid: int, writer_start: str, since: float) -> dict | None:
    """Require both launcher-observed identity fields and this invocation's time window."""
    if (type(pid) is not int or not 0 < pid <= 2**31-1 or not processes.valid_birth(writer_start)
            or type(since) not in (float, int) or not 0 <= since <= wall_time()):
        return None
    status = _read_local_status(child_pid=pid, child_start=writer_start, since=since)
    if status is not None and status['start_result']['reason'] in REFUSALS:
        return status['start_result']
    return None


def _read_local_status(*, child_pid=None, child_start=None, since=None):
    from core.private_fs import is_private

    try:
        path = _status_path()
        before = path.lstat()
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
            return None
        # Do not block on a substituted pipe or follow a substituted link. A
        # platform without safe open flags cannot supply this optional receipt.
        if not hasattr(os, 'O_NOFOLLOW') or not hasattr(os, 'O_NONBLOCK'):
            return None
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not os.path.samestat(before, info)
                    or info.st_uid != os.geteuid() or not is_private(path, info.st_mode, fd=fd)
                    or info.st_size > 4096):
                return None
            data = os.read(fd, 4097)
        finally:
            os.close(fd)
        if len(data) > 4096:
            return None
        entry = json.loads(data)
    except (OSError, ValueError, RecursionError):
        return None
    if not isinstance(entry, dict) or not isinstance(entry.get('reason'), str) or entry['reason'] not in _REGISTRY_REFUSALS | STORAGE_REFUSALS | {
        'waiting_for_previous_ui', 'waiting_for_previous_service', 'waiting_for_new_listener',
        'coverage_unknown', 'waiting_for_admission', 'sealing', 'registry_uninitialized',
        'partial_cut_waiting_for_recovery', 'installer_busy', 'private_store_unavailable', 'device_cut_space_short',
    }:
        return None
    # A dead startup/supervisor cannot still be waiting or sealing. Keep an
    # explicit refusal: it is the last attempt's outcome, not an active wait.
    pid, start = entry.get('writer_pid'), entry.get('writer_start')
    if type(pid) is not int or not 0 < pid <= 2**31-1 or not processes.valid_birth(start):
        return None
    if child_pid is not None:
        stamp = entry.get('recorded_at')
        if (pid != child_pid or start != child_start or type(stamp) not in (float, int) or not since <= stamp <= wall_time()
                or not math.isfinite(stamp)):
            return None
    refusals = _REGISTRY_REFUSALS | STORAGE_REFUSALS | {'coverage_unknown', 'partial_cut_waiting_for_recovery'}
    if entry['reason'] not in refusals and runtime.process_start_token(pid) != start:
        return None
    result = dict(reason=entry['reason'], code=DeviceNotReady.code, writer_pid=pid, writer_start=start)
    stamp = entry.get('recorded_at')
    if type(stamp) in (int, float) and 0 <= stamp <= wall_time():
        result['recorded_at'] = stamp
    blocker = processes.Blocker.from_status(entry.get('last_observed_blocker'))
    if blocker:
        result['last_observed_blocker'] = blocker.fields()
        if entry['reason'] in ('waiting_for_previous_ui', 'waiting_for_previous_service'):
            result.update(pid=blocker.pid, start=blocker.start)
    # Keep the handoff reason for old local diagnostics. The start result is
    # more specific: a conflicting PID record is not a confirmed predecessor.
    # Neither spelling is ever consumed as authority to stop a process.
    result['start_result'] = start_result(entry['reason'], blocker)
    return result


def _not_ready(message):
    # Only diagnostic. A local record never grants admission or authorizes a stop.
    return DeviceNotReady(message, processes.Blocker.from_status((local_status() or {}).get('last_observed_blocker')))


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


def _stop_refusal(records: dict[str, int | None], generations: set[processes.Generation]) -> processes.CoverageUnknown | None:
    """None only for an unchanged, freshly verified selection. A refusal never names a stop target."""
    if records != _role_pids():
        return processes.CoverageUnknown()
    for role, pid in records.items():
        if not pid:
            continue
        try:
            if psutil.Process(pid).status() == psutil.STATUS_ZOMBIE:
                continue
            token = runtime.process_start_token(pid)
            if token is None:
                return processes.CoverageUnknown()
            if processes.Generation(pid, token, role) not in generations:
                # Attribute the refusal only if publication and birth still agree.
                # No command evidence for this selection; don't invent an entry.
                if (processes.valid_birth(token) and records == _role_pids()
                        and runtime.process_start_token(pid) == token):
                    return processes.CoverageUnknown(processes.Blocker(
                        pid, token, 'process command unreadable', 'record_conflict'))
                return processes.CoverageUnknown()
        except psutil.NoSuchProcess:
            continue  # This recorded process no longer needs a stop.
        except (psutil.Error, OSError):
            return processes.CoverageUnknown()
    return None


class _StopPublication(runtime._RuntimePidRecord):
    """Classify just this numeric publication, under the ordinary PID writer lock."""
    @classmethod
    def _from_identities(cls, pid, path, stamp, identities):
        if path.with_suffix('.pid.json').is_symlink():
            raise ValueError('Unverified PID companion')
        matched = False
        for item in identities:
            saved = item.get('stamp')
            if (type(item.get('pid')) is not int or item['pid'] <= 0 or not isinstance(saved, list)
                    or len(saved) != 2 or not all(type(n) is int for n in saved) or 'start_token' not in item
                    or (item['start_token'] is not None and not processes.valid_birth(item['start_token']))):
                raise ValueError('Malformed PID companion')
            if item['pid'] == pid and saved == stamp:
                if matched or item['start_token'] is None:
                    raise ValueError('Ambiguous or unreadable published birth')
                matched = True
        return super()._from_identities(pid, path, stamp, identities)


def _publications():
    return {role: _StopPublication.read(path) for role, path in (
        ('service', paths.get_runtime_pid_path()), ('ui', paths.get_runtime_ui_pid_path()))}


def _held_service_publication(pid, start):
    """A record read through the same physical handle on which contention was observed."""
    path = runtime.get_service_lock_path()
    try:
        with path.open('r+', encoding='utf-8') as lock:
            if runtime._take_lock_file(lock):  # Unlike _try_lock_file, errors are not contention.
                runtime._unlock_file(lock)
                return False
            obj = os.fstat(lock.fileno())
            lock.seek(0)
            record = json.load(lock)
            return (stat.S_ISREG(obj.st_mode) and os.path.samestat(obj, path.stat())
                    and isinstance(record, dict) and record.get('pid') == pid and record.get('start_token') == start)
    except (OSError, UnicodeError, ValueError):
        return False


class _StopSelection:
    """Private to a supervisor census. No issuer or storage guard consumes these witnesses."""
    def __init__(self, publications):
        self.publications = publications
        self.witnessed = {}

    def witness(self, role, proc, start, argv):
        record = self.publications[role]
        other = self.publications['ui' if role == 'service' else 'service']
        if (not record or record.pid != proc.pid or not processes.valid_birth(start)
                or (other and other.pid == proc.pid)):
            return False
        if record.start_token is not None:
            ok = record.start_token == start
        elif role == 'service':
            ok = _held_service_publication(proc.pid, start)
        else:
            # A released republication can leave a newer launcher's companion
            # behind. Only an identity bound to this PID and stamp counts.
            ok = processes.owns_released_ui_endpoint(proc, argv)
        if ok:
            self.witnessed[proc.pid] = (role, start)
        return ok

    def companion_conflict(self):
        # A different publisher birth vetoes even an otherwise fresh role.
        # Never blame a different role's (possibly perfectly valid) PID.
        for record in self.publications.values():
            if not record or record.start_token is None:
                continue
            try:
                if psutil.Process(record.pid).status() == psutil.STATUS_ZOMBIE:
                    continue
                live = runtime.process_start_token(record.pid)
                if not processes.valid_birth(live):
                    return processes.CoverageUnknown()
                if record.start_token != live:
                    blocker = (processes.Blocker(record.pid, live, 'process command unreadable', 'record_conflict')
                               if runtime.process_start_token(record.pid) == live else None)
                    return processes.CoverageUnknown(blocker)
            except psutil.NoSuchProcess:
                continue
        return None


def stopped_generations() -> set[processes.Generation]:
    """Precondition for promoting the existing stop, not admission to storage."""
    retained = previous_service()
    for _ in range(3):
        try:
            publications = _publications()
            records = {role: rec.pid if rec else None for role, rec in publications.items()}
            selection = _StopSelection(publications)
            try:
                conflict = selection.companion_conflict()
                if conflict:
                    raise conflict
                # Retention is wait evidence, never evidence to stop its current occupant.
                recorded = processes.recorded_pids() | {g.pid for g in retained}
                observed = processes.discover(retained=set(), recorded=recorded, stop_witness=selection.witness)
                retained = {g for g in retained if not g.exited()} | observed
                if selection.witnessed:
                    home = paths.get_vibe_remote_dir().stat()
                    user = os.path.normcase(psutil.Process().username()) if os.name != 'posix' else ''
                    for pid, (role, birth) in tuple(selection.witnessed.items()):
                        selected = processes._observe(pid, recorded, home, user, stop_witness=selection.witness)
                        if selected != processes.Generation(pid, birth, role):
                            raise processes.CoverageUnknown()
                refusal = _stop_refusal(records, observed)
            except processes.CoverageUnknown as exc:
                refusal = exc
            if _publications() != publications:
                refusal = processes.CoverageUnknown()  # Unattributable publication churn.
        except (psutil.Error, OSError, KeyError, ValueError, RuntimeError):
            refusal = processes.CoverageUnknown()
        if refusal is None:
            return {g for g in retained if g.role == 'service' or g.pid == records['ui']}
    _status('coverage_unknown', blocker=refusal.blocker)
    raise refusal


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
    except processes.CoverageUnknown as exc:
        _status('coverage_unknown', blocker=exc.blocker)
        raise


def service_ready_before_ui(service_pid: int) -> int:
    """One ordinary readiness budget, including its bounded database-prep allowance."""
    pid = runtime.wait_for_service_ready(service_pid, timeout=runtime.SERVICE_SLOW_START_TIMEOUT_SECONDS)
    if pid is None:
        raise _not_ready('Service did not complete its device storage handoff')
    return pid


def _active_supervisor() -> dict | None:
    from vibe.upgrade import restart_record_is_pending

    path = runtime.get_restart_status_path()
    entry = runtime.read_json(path) or {}
    return entry if restart_record_is_pending(entry, path) else None


class _Abandon(Exception):
    def __init__(self, reason, generation=None, *, blocker=None):
        self.reason, self.generation, self.blocker = reason, generation, blocker


class _RequestRestart(_Abandon):
    def __init__(self, generation, records, generations):
        super().__init__('waiting_for_previous_ui', generation)
        self.records, self.generations = records, generations


def restart_needs_handoff():
    """Select ordinary stop only on positive evidence; startup rechecks before moving."""
    phase = cut_state()
    if phase != 'predecessor':
        return phase != 'paired'
    from storage.device_cutover import MAIN_TABLES, PHASE_KEY, PREFIX
    from storage.device_empty_move import empty_at_parent
    from storage.device_migration_target import cut_epoch, device_boundary
    from storage.migrations import _script_directory, alembic_config

    main = paths.get_sqlite_state_path()
    try:
        with closing(sqlite3.connect(main.absolute().as_uri() + '?mode=ro', uri=True, timeout=0)) as db:
            db.execute('BEGIN')
            graph = _script_directory(alembic_config(main))
            cut = device_boundary(graph)
            if (cut is None or read_compatibility_epoch(db) != cut_epoch(cut) - 1
                    or not Path(db.execute('PRAGMA database_list').fetchone()[2]).samefile(main)):
                return True
            stamps = db.execute('SELECT version_num FROM alembic_version LIMIT 2').fetchall()
            if len(stamps) != 1 or not any(r.revision == stamps[0][0] for r in graph.walk_revisions(head=cut.down_revision)):
                return True
            # This snapshot only decides how to stop. Older releases need not
            # have unrelated tables introduced between their stamp and the parent.
            objects = dict(db.execute('SELECT name,type FROM sqlite_schema'))
            if (any(objects.get(t) != 'table' for t in ('alembic_version', 'state_meta', 'device_health_links', *MAIN_TABLES))
                    or any(PREFIX + t in objects for t in MAIN_TABLES)
                    or db.execute('SELECT 1 FROM state_meta WHERE key=?', (PHASE_KEY,)).fetchone()):
                return True
            return not empty_at_parent(db, main)
    except Exception:
        # An optional shortcut failed. Keep all the original stop-time checks.
        return True


def _has_device_data():
    from storage.device_empty_move import has_device_data
    return has_device_data(paths.get_sqlite_state_path())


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
            if _has_device_data():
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
                raise processes.CoverageUnknown(published.blocker('respawning_ui'))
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
        require_service_owner()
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
    phase = _startup_phase()
    if phase == 'registry_recovery':
        with _terminal_storage_check('registry_phase_unknown'):
            preflight_for_write(main)
        phase = _startup_phase()
    if phase == 'initial':
        with _terminal_storage_check('registry_phase_unknown'):
            _publish_initial_registry(main)
        phase = _startup_phase()
    return phase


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
        if not runtime.service_borrow_is_live(borrow):
            raise runtime.ServiceAlreadyRunningError(lock_path=runtime.get_service_lock_path())
        if (not holder[2] or acquisition is None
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
    check_exclusion()
    phase = _drained_registry()
    check_exclusion()
    ordinary = _ordinary_start(phase)
    if ordinary is not None or phase not in ('main', 'sealed', 'predecessor'):
        held.close()  # No borrowed guard. Keep only ordinary service lifetime ownership.
        yield ordinary if ordinary is not None else _unguarded('unknown', 'registry_phase_unknown')
        return
    registry = admission.RegistryBinding(paths.get_sqlite_state_path())
    binding = admission._location()
    if binding[:3] != origin or registry.identity != binding[-1]:
        raise processes.CoverageUnknown
    guard = admission.CutoverAdmissionGuard(gate, acquisition, borrow, holder, binding, registry)
    if phase == 'predecessor':
        from storage.device_move_space import move_has_space
        if not move_has_space(registry.path, registry.path.parent / 'mobile'):
            raise _Abandon('device_cut_space_short')
    token = admission._completed_handoff.set(guard)
    try:
        guard.require_live()
        _status('sealing')
        from storage.device_cutover import verify_sealed_source

        if phase in ('main', 'sealed'):
            # The main migration already committed. Finish forward before
            # letting normal startup construct a store or a controller.
            with _terminal_storage_check('device_recovery_failed', busy_reason='device_recovery_busy'), runtime.service_database_preparation():
                verify_sealed_source(guard=guard)
            yield GuardHeld(guard)
        else:
            yield GuardHeld(guard)  # Includes Alembic stamp and outer commit.
            with _terminal_storage_check('device_recovery_failed', busy_reason='device_recovery_busy'), runtime.service_database_preparation():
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
        raise _not_ready('Device storage migration requires the service handoff')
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
            require_service_owner()
            phase = _startup_phase()
            if phase == 'registry_unreadable':
                from storage.device_empty_move import released_health_protected
                if not released_health_protected(paths.get_sqlite_state_path()):
                    # Let ordinary preparation diagnose the main file. Do not
                    # turn its own SQLite error into a device wait or hold.
                    yield OrdinaryPreparation()
                    return
            if phase in ('registry_recovery_files_present', 'registry_link_target_missing'):
                from storage.device_empty_move import released_health_protected
                from storage.registry_binding import ordinary_missing_registry
                main = paths.get_sqlite_state_path()
                if not main.exists() and not released_health_protected(main):
                    # No existing main and no protected private store. Keep the
                    # released SQLite initialization behavior, not a cut refusal.
                    with ordinary_missing_registry(main):
                        yield PreCutDeferred('ordinary_initialization')
                    return
            if phase in ('main', 'sealed'):
                from storage.device_empty_move import resume_empty
                if resume_empty(paths.get_sqlite_state_path()):
                    phase = _startup_phase()
            if phase in ('initial', 'predecessor'):
                from storage.device_empty_move import EmptyPublicationUnavailable, candidate
                from storage.migrations import run_migrations
                main = paths.get_sqlite_state_path()
                if phase == 'initial':
                    empty = candidate(None, main)
                else:
                    with closing(sqlite3.connect(main.absolute().as_uri() + '?mode=ro', uri=True)) as db:
                        db.execute('BEGIN')
                        empty = candidate(db, main)
                if empty:
                    # The ordinary migrator rechecks under its lock and in the cut's
                    # writer. If data appeared it leaves the cut unapplied: drain below.
                    try:
                        with runtime.service_database_preparation():
                            run_migrations(main, move_empty=True)
                    except EmptyPublicationUnavailable:
                        yield PreCutDeferred('empty_publication_unavailable')
                        return
                    phase = _startup_phase()
            ordinary = _ordinary_start(phase)
            if ordinary is not None:
                yield ordinary
                return
            try:
                gate = held.enter_context(admission.CutoverUILease())
            except MigrationLockTimeout:
                if phase in ('main', 'sealed') or _has_device_data():
                    _status('waiting_for_admission')
                held.close()  # End the borrow, not the lifetime lock.
                require_service_owner()
                runtime.release_service_instance_lock(verify_owner=True)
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
                require_service_owner()
                ordinary = _ordinary_start(_startup_phase())
                if ordinary is not None:
                    gate.release()  # Not migrating; no proof to keep.
                    yield ordinary
                    return
            with _reconciled_storage(held, gate, borrow, previous) as outcome:
                yield outcome
    except processes.CoverageUnknown as exc:
        raise _Abandon('coverage_unknown', blocker=exc.blocker) from None


@contextmanager
def storage_start():
    """Acquire the service lifetime lock already pinned; main owns final teardown."""
    from core import device_channel_release

    if not device_channel_release.SHIPS_V1:
        raise DeviceNotReady('This build does not issue a device storage handoff')
    previous = previous_service()
    with ExitStack() as held:
        for attempt in range(3):
            blocker = None
            try:
                outcome = held.enter_context(_admitted_start(previous))
                break
            except _RequestRestart as request:
                from vibe.restart_supervisor import schedule_restart

                require_service_owner()
                phase = _startup_phase()
                if phase in ('initial', 'uninitialized', 'predecessor') and not _has_device_data():
                    outcome = _unguarded(phase, request.reason, request.generation)
                    break
                refusal = _stop_refusal(request.records, request.generations)
                if refusal is not None:
                    if attempt < 2:
                        previous |= {g for g in request.generations if g.pid != os.getpid()}
                        require_service_owner()
                        runtime.release_service_instance_lock(verify_owner=True)
                        previous |= previous_service()
                        continue
                    reason, generation, blocker = 'coverage_unknown', None, refusal.blocker
                else:
                    reason, generation = request.reason, request.generation
                    if _active_supervisor() is None:
                        from vibe.upgrade import _get_source_checkout_root

                        checkout = _get_source_checkout_root()
                        require_service_owner()
                        try:
                            schedule_restart(trigger=_RESTART_TRIGGER, scope='all', python_executable=sys.executable,
                                             source_checkout=Path(checkout) if checkout else None,
                                             try_activation=True)
                        except MigrationLockTimeout:
                            reason, generation = 'installer_busy', None
                        except runtime.ServiceAlreadyRunningError:
                            raise
                        except (OSError, RuntimeError, TimeoutError):
                            # A failed restart seed is not a reason to lose ordinary service startup.
                            import logging
                            logging.getLogger(__name__).warning('Device restart was not scheduled', exc_info=True)
            except _Abandon as refused:
                reason, generation, blocker = refused.reason, refused.generation, refused.blocker
            require_service_owner()
            # The other candidate may have committed while we were waiting to
            # reacquire. A wait reason says nothing about the current phase.
            outcome = _unguarded(_startup_phase(), reason, generation, blocker)
            break
        # Outside the exception/retry boundary: never re-enter a failed migration.
        require_service_owner()
        yield outcome
    require_service_owner()  # Before main constructs a controller.
