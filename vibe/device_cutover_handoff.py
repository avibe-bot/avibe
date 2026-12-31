"""One bounded, optional device-storage attempt for an already-owned service.

SQLite may spend arbitrary time inside a statement, and filesystem reads, fsync
and process enumeration do not accept a Python deadline. Run storage in a
short-lived child, not a future which can keep mutating a home after timeout.
The service owns discovery; only its private pipe can authorize the cut. No UI
lease, stop decision, restart job or installer participates.
"""
from __future__ import annotations

from contextlib import closing, contextmanager
from dataclasses import dataclass
import json
import logging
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
from vibe import device_cutover_processes as processes, device_storage_state, runtime
from vibe.device_storage_state import (
    BASELINE_KEY, DeviceStorageState, LOW_SPACE, QUIET, QUIET_LOW_SPACE, QUIET_NO_RESTART, READY, RESTAGE_KEY,
    UNUSABLE, UNUSABLE_KEY, WAITING, WAITING_NO_RESTART,
)

_BUDGET = 10.0
_EXIT_SETTLE = 1.0  # Time for an exiting process to be reaped, shared by all read races in this start.
_NON_RESTART_REASONS = frozenset(('argv_unavailable', 'handoff_unavailable'))


_WORKER_REASONS = frozenset(('census', 'low_space', 'lock_held', 'reset_pending', 'address_cutoff_pending',
                             'handoff_unavailable', 'transient_io', 'unknown'))


_LOG_REASONS = _WORKER_REASONS | processes._REASONS | {
    'previous_service', 'previous_page', 'page_publication_pending', 'incomplete_inventory',
    'census_deadline', 'budget_exhausted', 'owner_unavailable',
}


@dataclass(frozen=True)
class _WaitReason:
    code: str = 'unknown'
    subject: processes.Blocker | processes.Generation | None = None
    settled: bool = False
    source: str = ''
    holder_pid: int | None = None
    holder_role: str = 'unknown'

    def fields(self):
        # Only closed codes, a class label and a PID. Never render the subject itself (birth included).
        fields = ' reason=' + (self.code if self.code in _LOG_REASONS else 'unknown')
        if self.subject is not None:
            pid, label = self.subject.pid, self.subject.label
            if type(pid) is int and 0 < pid < 2**32 and label in processes._LABELS:
                fields += f' pid={pid} label="{label}"'
        if self.source == 'sqlite':
            fields += ' source=sqlite'
        elif self.source == 'file':
            fields += f' source=file holder_pid={self.holder_pid or "unknown"} holder_role={self.holder_role}'
        return fields + (' settle=exhausted' if self.settled else '')


def _holder_role(pid):
    # Advisory only. Stay on the bounded helper thread; never enumerate processes.
    try:
        birth = runtime.process_start_token(pid)
        if birth:
            service = runtime.read_service_instance_lock_record() or {}
            if service.get('pid') == pid and service.get('start_token') == birth:
                return 'service'
            page = runtime.read_json(paths.get_runtime_dir() / 'device-page.json') or {}
            if page.get('pid') == pid and page.get('birth') == birth:
                return 'page'
            return 'other'
    except Exception:
        pass
    return 'unknown'


def _worker_reason(detail):
    """Parse only the closed worker vocabulary, never forward arbitrary worker text."""
    if detail in _WORKER_REASONS:
        return _WaitReason(detail)
    if detail in ('lock_held sqlite', 'address_cutoff_pending sqlite'):
        return _WaitReason(detail.split()[0], source='sqlite')
    if detail.startswith('lock_held file '):
        raw = detail.removeprefix('lock_held file ')
        if raw == '-':
            return _WaitReason('lock_held', source='file')
        if (0 < len(raw) <= 10 and raw.isascii() and raw.isdecimal()
                and not raw.startswith('0') and int(raw) < 2**32):
            pid = int(raw)
            return _WaitReason('lock_held', source='file', holder_pid=pid, holder_role=_holder_role(pid))
    return None


def _ignore_reason(reason):
    pass


def _page_record(pid, birth):
    from vibe import __version__
    from vibe.build_identity import get_build_identity

    home = paths.get_vibe_remote_dir().stat()
    return {'pid': pid, 'birth': birth, 'home': [home.st_dev, home.st_ino],
            'build': [__version__, get_build_identity().as_dict()],
            'capability': 'no-private-access-before-activation-v1'}


def _current_page(generation):
    """Current entries publish their promise not to use private storage before activation."""
    if generation.role != 'ui':
        return False
    try:
        return (runtime.read_json(paths.get_runtime_dir() / 'device-page.json') == _page_record(generation.pid, generation.start)
                and runtime.process_start_token(generation.pid) == generation.start)
    except (ValueError, OSError):
        return False


def publish_page_entry():
    """Optional evidence for discovery, never a prerequisite for binding the page."""
    try:
        pid = os.getpid()
        if birth := runtime.process_start_token(pid):
            runtime.write_json(paths.get_runtime_dir() / 'device-page.json', _page_record(pid, birth))
    except Exception:
        pass


def _wait_for_page(page, deadline):
    while time.monotonic() < deadline:
        try:
            if _current_page(page) or page.exited():
                return True
        except processes.CoverageUnknown:
            pass  # An unreadable birth has not demonstrated exit.
        time.sleep(min(.05, max(0., deadline - time.monotonic())))
    return False


def _drained(previous, deadline, *, note=_ignore_reason):
    live = set(previous)
    recheck = set()
    remaining = _EXIT_SETTLE
    settle = None

    def pause_settle():
        # Preserve the unused allowance before an ordinary retirement/publication wait.
        nonlocal remaining, settle
        if settle is not None:
            remaining = max(0., settle - time.monotonic())
            settle = None

    def retry_read():
        nonlocal settle
        now = time.monotonic()
        if settle is None:
            settle = min(deadline, now + remaining)
        if now < settle:
            time.sleep(min(.05, settle - now))
        return time.monotonic() < settle

    now = time.monotonic()
    retirement_deadline = now + max(0., deadline - now) / 2
    while time.monotonic() < deadline:
        try:
            live = processes.discover(retained=live, recorded=processes.recorded_pids(), current_page=_current_page,
                                      recheck=recheck)
        except processes.PagePublicationPending as pending:
            # Re-read publication for this birth, not the import roots, while it
            # starts. Rescan everyone before handing permission to the worker.
            pause_settle()
            if not _wait_for_page(pending.generation, deadline):
                note(_WaitReason('page_publication_pending', pending.generation))
                return False
            continue
        except processes.CoverageUnknown as doubt:
            if not doubt.read_race or not retry_read():
                blocker = doubt.blocker
                note(_WaitReason(blocker.reason if blocker else 'incomplete_inventory', blocker, doubt.read_race))
                return False  # Stable entry, origin, home or inventory uncertainty will not settle on exit time.
            continue
        if not live:
            clear = time.monotonic() < deadline
            if not clear:
                note(_WaitReason('census_deadline'))
            return clear
        if any(g.role == 'ui' for g in live):
            # Resolved page, possibly observed just before publication. A
            # previously witnessed predecessor is never excused by a later file.
            prior = next((g for g in live if g in previous), None)
            if prior is not None:
                note(_WaitReason('previous_page' if prior.role == 'ui' else 'previous_service', prior))
                return False
            for page in [g for g in live if g.role == 'ui']:
                # The current page publishes before it binds. An already-serving
                # same-home page without that publication is not in its launch race.
                try:
                    if not _current_page(page) and processes.has_listener(page) and not _current_page(page):
                        note(_WaitReason('previous_page', page))
                        return False
                except processes.CoverageUnknown:
                    if not retry_read():
                        note(_WaitReason('identity_unverified', page, True))
                        return False
                    break  # Re-read listener / publication. Denial does not establish a late publisher.
                pause_settle()
                if not _wait_for_page(page, deadline):
                    note(_WaitReason('page_publication_pending', page))
                    return False
                live.discard(page)
            continue
        pause_settle()
        if time.monotonic() >= retirement_deadline:
            note(_WaitReason('previous_service', next(iter(live))))
            return False
        time.sleep(min(.1, max(0., retirement_deadline - time.monotonic())))
    note(_WaitReason('census_deadline'))
    return False


def previous_service():
    record = runtime.read_service_instance_lock_record() or {}
    pid, birth = record.get('pid'), record.get('start_token')
    return {processes.Generation(pid, birth, 'service')} if (
        type(pid) is int and pid > 0 and pid != os.getpid() and processes.valid_birth(birth)) else set()


def prepare_device_storage(*, previous=(), missing_main=False) -> DeviceStorageState:
    """Return a feature result within one wall-clock budget, including census and staging."""
    start = time.monotonic()
    state, reason = _bounded_prepare(previous, missing_main, start + _BUDGET - .1)
    elapsed = time.monotonic() - start
    try:
        logging.getLogger(__name__).info('device_storage_start state=%s elapsed_s=%.3f%s',
                                         'quiet' if state.quiet else state.state, elapsed,
                                         reason.fields() if state.state == 'waiting' else '')
    except Exception:
        pass  # Diagnostics cannot prevent service startup.
    return state


def _bounded_prepare(previous, missing_main, deadline):
    result = [(WAITING, _WaitReason())]
    child = []
    cancelled = threading.Event()
    done = threading.Event()

    def attempt():
        process = None
        try:
            if not runtime.current_process_owns_service_instance():
                result[0] = WAITING, _WaitReason('owner_unavailable')
                return
            root = str(Path(__file__).resolve().parents[1])
            code = ('import sys;sys.path.insert(0,sys.argv.pop(1));'
                    'from vibe.device_cutover_handoff import _worker;_worker()')
            from storage.migrations import alembic_dir
            argv = [sys.executable, '-IB', '-c', code, root, str(deadline), str(int(missing_main)), str(alembic_dir())]
            # _parent must see the lock holder, not a Windows venv redirector.
            process = subprocess.Popen(argv, **runtime._owned_python_options(argv, None),
                                       stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                       text=True, encoding='ascii', errors='replace')
            child.append(process)
            if cancelled.is_set():
                return
            census_notes = []
            reply = process.stdout.readline(64)
            if reply.strip() == 'census':
                # A late page may publish after ordinary retirement stops waiting.
                # End its wait before the hard deadline so the worker can classify
                # a refusal (including quiet WAITING), reply, and exit.
                remaining = max(0., deadline - time.monotonic())
                clear = _drained(previous, deadline - min(1., remaining / 2), note=census_notes.append)
                if cancelled.is_set():
                    return
                process.stdin.write('clear\n' if clear else 'wait\n')
                process.stdin.flush()
                reply = process.stdout.readline(64)
            word, _, detail = reply.strip().partition(' ')
            if len(reply) == 64 and not reply.endswith('\n'):
                # Reject the entire frame. Drain bounded chunks so a full pipe
                # does not prevent worker exit.
                word, detail = '', ''
                while not cancelled.is_set() and process.stdout.read(4096):
                    pass
            waiting = word in ('waiting', 'quiet')
            parsed = _worker_reason(detail) if waiting and detail else None
            if detail and parsed is None:
                word = ''  # Junk after a valid prefix is not a valid state reply.
            code = process.wait(timeout=max(0, deadline - time.monotonic()))
            if not code and not cancelled.is_set():
                reason = parsed or _WaitReason()
                if reason.code == 'census' and census_notes:
                    reason = census_notes[-1]
                no_restart = reason.code in _NON_RESTART_REASONS and device_storage_state._is_windows()
                if word == 'quiet':
                    if reason.code == 'low_space':
                        state = QUIET_LOW_SPACE
                    elif no_restart:
                        state = QUIET_NO_RESTART
                    else:
                        state = QUIET
                elif word == 'waiting':
                    if reason.code == 'low_space':
                        state = LOW_SPACE
                    elif no_restart:
                        state = WAITING_NO_RESTART
                    else:
                        state = WAITING
                else:
                    state = {'ready': READY, 'unusable': UNUSABLE}.get(word, WAITING)
                result[0] = state, reason
            elif time.monotonic() >= deadline:
                result[0] = WAITING, _WaitReason('budget_exhausted')
        except subprocess.TimeoutExpired:
            result[0] = WAITING, _WaitReason('budget_exhausted')
        except OSError:
            result[0] = WAITING, _WaitReason('transient_io')
        except Exception:
            pass
        finally:
            if process is not None:
                try:
                    if process.poll() is None:
                        process.kill()
                    process.wait()
                finally:
                    for pipe in (process.stdin, process.stdout):
                        try:
                            pipe.close()
                        except OSError:
                            pass  # The worker may already be gone; close its other pipe too.
            done.set()

    try:
        threading.Thread(target=attempt, daemon=True, name='device-storage-start').start()
        if done.wait(max(0, deadline - time.monotonic())):
            return result[0]
        cancelled.set()
        if child and child[0].poll() is None:
            child[0].kill()  # Only the exact child we spawned. The helper thread reaps it.
    except Exception:
        cancelled.set()
        return WAITING, _WaitReason()
    return WAITING, _WaitReason('budget_exhausted')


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
    if (time.monotonic() >= deadline or record.get('pid') != pid or not record.get('start_token')
            or record['start_token'] != runtime.process_start_token(pid)
            or record.get('phase') not in (runtime.SERVICE_PHASE_STARTING, runtime.SERVICE_PHASE_MIGRATING)
            or runtime.service_instance_lock_available() != (False, pid)):
        raise admission.CutoverBusy('No starting service owns this move')
    return pid, record['start_token']


@contextmanager
def _main_lock(main, deadline):
    """Let a queued opener finish, without borrowing the cut's time or another lock."""
    migration = MigrationFileLock(migration_lock_path_for(main), timeout_seconds=0)
    stop = min(time.monotonic() + 2., deadline - 7.5)
    waited = False
    while True:
        try:
            migration.acquire()  # Always one try, even with no wait window.
            break
        except MigrationLockTimeout:
            remaining = stop - time.monotonic()
            if remaining <= 0:
                raise
            waited = True
            # Try once more even after a clipped sleep: the holder may have just released.
            time.sleep(min(.05, remaining))
    try:
        yield waited
    finally:
        migration.release()


def _attempt(main, deadline, missing_main, script_location=None, *, binding=None, census=None, note=_ignore_reason):
    from storage import device_cutover as cut, device_empty_move as empty
    from storage.device_detach import DetachUnavailable, owned_parent
    from storage.device_pool_erase import CLEANUP_ONLY, INTENT
    from vibe.binding_admission import reset_in_progress
    from storage.device_legacy_attach import stage_paired_start
    from storage.device_move_space import move_has_space

    parent = _parent(deadline)
    if binding is None:
        binding = admission.RegistryBinding(main)
    binding.check()
    try:
        owned_parent(paths.get_state_dir(), main)
    except DetachUnavailable:
        # Do not write a diagnostic into another home's physical registry.
        return UNUSABLE
    with _main_lock(main, deadline) as waited:
        if waited:
            if _parent(deadline) != parent:
                raise admission.CutoverBusy('Starting service changed while waiting')
            binding.check()
            try:
                owned_parent(paths.get_state_dir(), main)
            except DetachUnavailable:
                return UNUSABLE
        with closing(sqlite3.connect(main.as_uri() + '?mode=ro', uri=True, timeout=0)) as db:
            db.execute('BEGIN')
            if db.execute('SELECT 1 FROM state_meta WHERE key IN (?,?,?) LIMIT 1',
                          (UNUSABLE_KEY, INTENT, CLEANUP_ONLY)).fetchone():
                return UNUSABLE
            if reset_in_progress():
                note('reset_pending')
                return WAITING
            restage = db.execute('SELECT 1 FROM state_meta WHERE key=?', (RESTAGE_KEY,)).fetchone()
            new_registry = db.execute("SELECT 1 FROM state_meta WHERE key='device.storage.new-registry.v1'").fetchone()
            if (missing_main or new_registry) and not empty.both_siblings_absent(main):
                raise admission.StoredDeviceDefect('No registry for existing private storage')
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
                # A previously paired receipt names a component already absent
                # on first inspection. Races or failed reads raise instead.
                raise admission.StoredDeviceDefect('Stored pairing is missing its private generation')
        if phase != 'paired':
            if not move_has_space(main, main.parent / 'mobile'):
                note('low_space')
                return LOW_SPACE if empty.has_device_data(main) else QUIET_LOW_SPACE
            print('census', flush=True)
            if census is None or not census():
                note('census')
                return WAITING if empty.has_device_data(main) else QUIET
            with _move_scope(main, parent, deadline, binding=binding) as guard:
                if new_registry:
                    guard.require_live()
                    if not empty.both_siblings_absent(main):
                        raise admission.StoredDeviceDefect('No registry for existing private storage')
                    with _marker_writer(binding, deadline) as db:
                        db.execute("DELETE FROM state_meta WHERE key='device.storage.new-registry.v1'")
                if not (record.get('empty_move') and empty.resume_empty(main, script_location=script_location)):
                    cut.verify_sealed_source(guard=guard)
            with closing(sqlite3.connect(main.as_uri() + '?mode=ro', uri=True, timeout=0)) as db:
                db.execute('BEGIN')
                if not cut.completed_start_private_available(db, verified=verified):
                    raise admission.CutoverNotReady('Private generation unavailable')
        from storage import device_health_address
        try:
            with _marker_writer(binding, deadline) as reg:
                device_health_address.settle(reg)
        except Exception as exc:
            # The cutoff belongs to the unfinished rename cleanup, not a diagnosis
            # of the phone. A later admitted start retries the same cutoff.
            busy = _exception_reason(exc) == 'lock_held sqlite'
            note('address_cutoff_pending sqlite' if busy else 'address_cutoff_pending')
            return WAITING
        if verified and verified[0] != cached:
            _meta(binding, deadline, BASELINE_KEY, verified[0])
        try:
            stage_paired_start(proof=verified[0] if verified else None)
        except sqlite3.OperationalError as exc:
            # SQLITE_ERROR includes programmer errors as well as schema damage.
            # Only a missing part of the stored schema establishes a bad home.
            if str(exc).startswith(('no such table:', 'no such column:', 'table has no column named ')):
                raise admission.StoredDeviceDefect('Stored device schema is incomplete') from exc
            raise
        if restage:
            with _marker_writer(binding, deadline) as reg:
                reg.execute('DELETE FROM state_meta WHERE key=?', (RESTAGE_KEY,))
    return READY


def _worker():
    """Arm lifetime enforcement before opening the registry or taking any lock."""
    import faulthandler
    from queue import SimpleQueue

    deadline = float(sys.argv[1])
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return
    # Native watchdog: even a stuck extension holding the GIL cannot extend the
    # lock lifetime. This child has stderr redirected to DEVNULL by its parent.
    faulthandler.dump_traceback_later(remaining, exit=True)
    decision = SimpleQueue()

    def read_owner_pipe():
        # Only the preparing parent holds the writing end, on Windows as on
        # POSIX. It sends at most one census result and keeps the pipe open
        # until the child exits. EOF is owner death, not migration authority.
        try:
            with os.fdopen(os.dup(sys.stdin.fileno()), 'rb', buffering=0) as owner:
                line = owner.readline(16)
                if line in (b'clear\n', b'clear\r\n', b'wait\n', b'wait\r\n'):
                    decision.put(line.startswith(b'clear'))
                    owner.read(1)
        finally:
            os._exit(1)

    threading.Thread(target=read_owner_pipe, daemon=True, name='device-storage-owner').start()
    _worker_result(deadline, decision.get)


def _worker_result(deadline, census):
    from storage.device_legacy_cut import InvalidLegacyData

    main = paths.get_sqlite_state_path().absolute()
    result = WAITING
    binding = None
    notes = []
    try:
        binding = admission.RegistryBinding(main)
        result = _attempt(main, deadline, sys.argv[2] == '1', sys.argv[3], binding=binding, census=census, note=notes.append)
    except (admission.CutoverBusy, MigrationLockTimeout, OSError) as exc:
        notes.append(_exception_reason(exc))
    except (admission.StoredDeviceDefect, InvalidLegacyData, sqlite3.DatabaseError) as exc:
        # Only a positively diagnosed storage defect can justify offering Clear.
        if not isinstance(exc, sqlite3.Error) or admission.sqlite_corruption(exc):
            result = UNUSABLE
            try:
                if binding is not None:
                    _meta(binding, deadline, UNUSABLE_KEY, True)
            except Exception:
                pass
        else:
            notes.append(_exception_reason(exc))
    except Exception as exc:
        notes.append(_exception_reason(exc))
    word = 'quiet' if result.quiet else result.state
    print(word + (' ' + (notes[-1] if notes else 'unknown') if result.state == 'waiting' else ''), flush=True)


def _exception_reason(exc):
    for error in (exc, exc.__cause__, exc.__context__):
        if isinstance(error, MigrationLockTimeout):
            return f'lock_held file {error.holder_pid or "-"}'
        if admission.sqlite_contention(error):
            return 'lock_held sqlite'
        if isinstance(error, (OSError, sqlite3.Error)):
            return 'transient_io'
    return 'handoff_unavailable' if isinstance(exc, admission.CutoverNotReady) else 'unknown'
