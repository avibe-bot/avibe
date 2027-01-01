"""``LocalJobHost``: the ``pipe`` backend of ``JobHost`` (C-7 section 7, ``recovery.md`` J1-J6).

Every command runs under ``job_wrapper.py`` in its own session: stdin closed,
stdout and stderr through a pipe into a bounded log the wrapper keeps. Nothing
in the host holds a pipe to the job, so any ``LocalJobHost`` over the same
directory, in this process or after a restart, can read, wait on, or kill it.
The host starts the wrapper as this module imported it, from a copy under
``<jobs_dir>/wrapper/`` (``core.frozen_script``): an upgrade that replaces the
installed files before the service restarts must not put a newer wrapper, whose
argv may differ, under a running host.

Job directory: ``meta.json``, ``pid``, ``decision``, ``output.log`` (the head),
``tail.log`` (the rolling tail, once the head is full), ``exit``, ``stopped``
(why the host killed it), ``wrapper.log`` (the wrapper's own diagnostics).

J1, launch handshake: the host writes ``meta.json`` and spawns the wrapper; the
wrapper writes ``pid`` and waits for ``decision``; the host records the process
identity in ``meta.json`` (J2), then decides ``go``; the wrapper runs the
command only on ``go``, and decides ``abandon`` itself if no decision comes in
time. A decision is created exclusively, through ``link(2)`` of a written
temporary file (on Windows a rename, which never replaces there), so exactly
one side decides and nobody reads it half-written.
Recovery decides ``abandon`` for a job that has none; a missing or late
``pid`` proves nothing.

J2, identity: the wrapper's argv names the job directory, a random path no
recycled pid carries, and argv is readable on every POSIX platform. The
inherited ``AVIBE_PROCESS_IDENTITY`` marker is set and fingerprinted as well,
but macOS hides the environment of its own binaries (``/bin/bash``,
``/bin/sleep``), so the marker only verifies a group whose wrapper has exited.

J3: ``meta.json.deadline_at`` is absolute. The wrapper enforces it itself, so
it holds while no host runs; ``wait`` and ``enforce_deadline`` are a second,
idempotent owner. Whoever kills records ``stopped`` first.

Windows: the tree is the wrapper's job object, ``Local\\avibe-job-<job_id>``,
which the wrapper creates and joins before it writes ``pid`` and which ends its
members when the wrapper's handle closes (``windows_job``). J2 then asks for a
wrapper that is a member of that job instead of a group leader, and a kill
terminates the job. Nothing outlives the wrapper, so a job whose wrapper is
gone is gone. Job files are replaced with POSIX semantics and read shared for
delete (``windows_files``): a reader of ``tail.log``, which the wrapper
replaces a few times a second, would otherwise make the replace fail.
"""

from __future__ import annotations

import asyncio
from concurrent.futures import Future
import contextlib
import hashlib
import io
import json
import logging
import os
import re
import secrets
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from itertools import islice
from pathlib import Path
from datetime import datetime, timedelta, timezone
from typing import Any, AsyncIterator, Awaitable, Callable, Mapping, Optional

import psutil

from core.read_attribution import track_read_op
from core.agent_core.tools import windows_files, windows_job
from core.agent_core.tools.base import CallInstance, JobStatus
from core.agent_core.tools.paths import os_reason, read_in_worker, run_to_end
from core.folder_health import read_folder
from core.agent_core.tools.shell import Shell, default_shell
from core.frozen_script import FrozenScript
from core.process_isolation import (
    DEFAULT_PROCESS_TERMINATE_TIMEOUT_SECONDS,
    KILL_SIGNAL,
    PROCESS_IDENTITY_ENV,
    PersistedProcessIdentity,
    capture_spawned_process_identity,
    inspect_process_identity,
    new_process_identity_marker,
    process_identity_subprocess_env,
    process_group_identity_status,
    process_identity_from_payload,
    process_identity_is_foreign,
    serialize_process_identity,
)

logger = logging.getLogger(__name__)

#: Adopt-or-create the once Watch (target kind ``job``) for the job's ``meta.json``; returns the Watch id.
#: Keyed by ``job_id``, so calling it again after a crash returns the same Watch (J6). The adapter promises
#: that raising means no Watch owns the job: adopt-or-create is atomic. Once it returns, the Watch owns it.
HandOver = Callable[[Mapping[str, Any]], Awaitable[str]]
#: Whether the tool call that owns a job has a durable ``tool_result`` and its Watch, if any, has settled (J5).
Settled = Callable[[Mapping[str, Any]], bool]

#: How long the wrapper waits for the host's decision before abandoning the command.
DECISION_TIMEOUT_S = 30.0
#: The host gives up on the wrapper's ``pid`` well before the wrapper gives up on a decision.
PID_TIMEOUT_S = 10.0
#: Output kept on disk per job (J4): this much from the start and this much from the end.
OUTPUT_HEAD_BYTES = 1024 * 1024
OUTPUT_TAIL_BYTES = 2 * 1024 * 1024
OUTPUT_CHUNK_BYTES = 1024 * 1024
FINISHED_JOB_RETENTION_S = 24 * 3600
# Discovery pages only names. The worklist then serves many metadata/deletion passes and survives restarts.
_PRUNE_SCAN_PAGE = 8192
_PRUNE_SETTLE_PAGE = 64
_PRUNE_LOCK = threading.Lock()


@dataclass
class _PruneDiscoveryState:
    """Shared in-progress directory scan for one canonical ``jobs_dir`` (guarded by ``_PRUNE_LOCK``)."""

    scan: Any = None
    build_inode: Optional[int] = None


_PRUNE_DISCOVERY: dict[str, _PruneDiscoveryState] = {}

STOP_TIMEOUT = "timeout"
STOP_ABORTED = "aborted"
#: A stop by anyone else, the wrapper's catchable signals included; ``kill``'s default.
STOP_KILLED = "killed"
#: The wrapper itself failed (a full disk, a bug) and stopped the command it could no longer follow.
STOP_WRAPPER_ERROR = "wrapper_error"

_WINDOWS = os.name == "nt"
#: The wrapper, with the helpers it loads beside itself on Windows, as this module was imported.
_WRAPPER = FrozenScript(
    *(
        os.path.join(os.path.dirname(os.path.abspath(__file__)), name)
        for name in ("job_wrapper.py", "windows_job.py", "windows_files.py", "job_resources.py")
    )
)
#: How long past the deadline the host leaves a live wrapper to decide (its poll interval, its
#: 0.5 s drain, and margin) before stopping the job itself.
_WRAPPER_DECIDES_S = 1.0
_JOB_ID = re.compile(r"^job_[a-z0-9]+$")
_LEGACY_JOB_ID = re.compile(r"job_[0-9a-f]{16}")
_RECOVERY_SCAN_PAGE = 256
_RECOVERY_SCAN_SLICE_S = 0.025
# tail.log starts with this line (written by the wrapper), so a reader of the file sees where it begins.
_TAIL_HEADER = re.compile(rb"\[output from byte (\d+)\]\n")
_GO = "go"
_ABANDON = "abandon"
_STATE_FILE_CHARS = 4096
_SURROGATE = re.compile("[\ud800-\udfff]")
# The host's own meta.json holds the command, which a shell cannot even take past ARG_MAX (1 MiB here).
_META_CHARS = 4 * 1024 * 1024


#: Where nobody can say why.
DID_NOT_START = "The command did not start."


class JobStartError(RuntimeError):
    """The command was not started; nothing ran."""


class JobHandOverUnavailable(RuntimeError):
    """This host has no Watch to hand a job to."""


# File reads and process checks for ``wait`` polls (every ≤100 ms per waiting
# call): off the controller loop every Session shares (a field stall sampled
# ``meta`` here). An explicit ``enforce_deadline`` has its own pool, so it never
# queues behind a backlog of polls.
_PROBE_IO = ThreadPoolExecutor(max_workers=4, thread_name_prefix="avibe-job-probe")
_ENFORCE_IO = ThreadPoolExecutor(max_workers=2, thread_name_prefix="avibe-job-enforce")



async def _off_loop(pool: ThreadPoolExecutor, func: Callable[[str], Any], job_id: str) -> tuple[Any, bool]:
    """``func(job_id)`` on ``pool``; returns ``(result, cancelled)``.

    A cancel withdraws the call if it has not started, and re-raises at once:
    nothing waits behind a queue. If it has started, its result is still awaited
    and returned with ``cancelled=True``, so the caller can finish what it owes
    (a timeout kill) before propagating the cancel.
    """
    work = pool.submit(func, job_id)
    waiter = asyncio.wrap_future(work)
    try:
        return await asyncio.shield(waiter), False
    except asyncio.CancelledError:
        if work.cancel():
            raise
        while not waiter.done():
            try:
                await asyncio.wait({waiter})
            except asyncio.CancelledError:
                pass
        if waiter.exception() is not None:
            raise
        return waiter.result(), True

def _job_object_name(job_id: str) -> str:
    """The Windows job object of a job's tree; the wrapper creates it under the same name."""
    return f"avibe-job-{job_id}"


def _open_for_reading(path: str, *, binary: bool = False) -> Any:
    """A job file, open for reading. On Windows it is shared for delete, so a writer can still replace it."""
    if not _WINDOWS:
        return open(path, "rb") if binary else open(path, encoding="utf-8", errors="replace")
    handle = os.fdopen(windows_files.open_for_reading(path), "rb")
    return handle if binary else io.TextIOWrapper(handle, encoding="utf-8", errors="replace")


def _iso(moment: datetime) -> str:
    return moment.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _ceil_ms(moment: datetime) -> datetime:
    """Round up to the millisecond ``_iso`` keeps, so a recorded deadline is never early."""
    rest = moment.microsecond % 1000
    return moment + timedelta(microseconds=1000 - rest) if rest else moment


def _parse_iso(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _write_atomic(path: str, data: str) -> None:
    tmp = f"{path}.{secrets.token_hex(4)}.tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        handle.write(data)
    (windows_files.replace if _WINDOWS else os.replace)(tmp, path)


def _meta_text(meta: Mapping[str, Any]) -> str:
    """``meta.json`` as written: UTF-8 as it is (not escaped), and never past the bound ``meta`` reads in.

    A POSIX path can hold bytes that are not UTF-8, which Python keeps as surrogate escapes; UTF-8 cannot
    carry those, so such a record is written ASCII-escaped instead, which JSON reads back exactly.
    """
    text = json.dumps(meta, indent=2, ensure_ascii=False)
    if _SURROGATE.search(text):
        text = json.dumps(meta, indent=2)
    if len(text) > _META_CHARS:
        raise ValueError(f"the job record would be {len(text)} characters, over {_META_CHARS}")
    return text


def _read_text(path: str) -> Optional[str]:
    """A small state file (``pid``, ``decision``, ``exit``, ``stopped``), read in a bound: the job's
    directory is one its command can write to."""
    try:
        with _open_for_reading(path) as handle:
            return handle.read(_STATE_FILE_CHARS).strip()
    except FileNotFoundError:
        return None


def call_instance(meta: Mapping[str, Any]) -> Optional[CallInstance]:
    """The call instance that started a job, from its ``meta.json``; ``None`` if the record names none."""
    session_id, response_id = meta.get("session_id"), meta.get("response_id")
    response_seq, tool_call_id = meta.get("response_seq"), meta.get("tool_call_id")
    if not all(isinstance(value, str) for value in (session_id, response_id, tool_call_id)):
        return None
    if not isinstance(response_seq, int) or isinstance(response_seq, bool):
        return None
    return CallInstance(session_id, response_id, response_seq, tool_call_id)


def _real_python() -> Optional[str]:
    """The Python behind the ``python.exe`` of a virtual environment on Windows, where ``install.ps1`` puts Avibe. That one only
    starts the real one and waits for it, so the wrapper was another process than the one started here, and no command ever
    began (2026-12-31). The wrapper needs nothing of the environment (``-I -S``). None: as it is, without an environment too."""
    if sys.prefix == sys.base_prefix:
        return None
    from vibe.runtime import _windows_venv_base

    try:
        base = _windows_venv_base(Path(sys.executable))
        if base.is_file():
            return str(base)
        logger.warning("The Python behind %s is not at %s", sys.executable, base)
    except OSError:
        logger.warning("The Python behind %s was not found", sys.executable, exc_info=True)
    return None


def resource_stop(reason: str | None) -> tuple[str, int, int] | None:
    # Never echo arbitrary text from a command-writable stop file.
    match = re.fullmatch(r'(processes|memory):([1-9][0-9]{0,18}):([1-9][0-9]{0,18})', reason or '')
    if match and int(match[2]) > int(match[3]):
        return match[1], int(match[2]), int(match[3])
    return None


def _call_job_id(call: CallInstance) -> str:
    # The committed response is the call's start boundary. Address its single possible job
    # directly, rather than inferring recency from filesystem timestamps or listing order.
    key = json.dumps((call.session_id, call.response_id, call.response_seq, call.tool_call_id))
    return "job_" + hashlib.sha256(key.encode("ascii")).hexdigest()[:32]


# Compare bounded filesystem evidence across the settlement/Watch lookup.
# Do not retain a page of potentially multi-megabyte metadata dictionaries.
_JobStamp = dict[str, tuple[int, int, int, int, int]]


def _stamp(info: os.stat_result) -> tuple[int, int, int, int, int]:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


@dataclass
class _Inspection:
    stamp: _JobStamp
    size: int
    meta: dict[str, Any]
    identity: Optional[PersistedProcessIdentity]


@dataclass
class PrunePass:
    """In-memory observations of one maintenance attempt; never used as deletion evidence."""

    examined: int = 0
    removed: int = 0
    skipped: Counter[str] = field(default_factory=Counter)
    deferred: int = 0
    cursor_start: int = 0
    cursor_end: int = 0
    list_size: int = 0
    stop: str = "error"
    bytes_reclaimed: int = 0


@dataclass(frozen=True)
class JobPruneStats:
    """Structured summary of one bounded finished-job retention pass."""

    scanned: int = 0
    deleted: int = 0
    skipped_live: int = 0
    skipped_recent: int = 0
    skipped_unsettled: int = 0
    skipped_watch_owned: int = 0
    skipped_invalid: int = 0
    bytes_reclaimed: int = 0
    has_more: bool = False


def live_job_candidates(directories: set[str]) -> set[str]:
    """Address job slots from the live process table, never from the jobs archive.

    These are lookup hints, not permission to signal. The caller still needs the
    job's decision and recorded process identity. Inspect each group leader once;
    only a POSIX group with no readable leader needs the inherited marker.
    """
    groups: dict[int, list[int]] = {}
    for pid in psutil.pids():
        try:
            group = pid if _WINDOWS else os.getpgid(pid)
        except OSError:
            continue
        groups.setdefault(group, []).append(pid)

    found: set[str] = set()

    def consider(path: str) -> None:
        directory, job_id = os.path.split(path)
        if directory in directories and _JOB_ID.fullmatch(job_id):
            found.add(path)

    for leader, members in groups.items():
        try:
            argv = psutil.Process(leader).cmdline() if leader in members else []
        except (OSError, psutil.Error, SystemError):
            argv = []
        if argv:
            for arg, path in zip(argv, argv[1:]):
                if arg == "avibe-job":
                    consider(path)
        elif not _WINDOWS:
            for pid in members:
                try:
                    marker = psutil.Process(pid).environ().get(PROCESS_IDENTITY_ENV, "")
                    _, sep, address = marker.partition(":")
                    if sep:
                        consider(os.fsdecode(bytes.fromhex(address)))
                except (OSError, psutil.Error, ValueError, SystemError):
                    continue
    return found


class LocalJobHost:
    """Job handles under ``jobs_dir`` (``<state>/agent_core/jobs``).

    ``hand_over`` delegates to ``on_hand_over``, which the adapter backs with
    Watch; without it, ``hand_over`` raises ``JobHandOverUnavailable``.
    """

    def __init__(
        self,
        jobs_dir: str,
        *,
        on_hand_over: Optional[HandOver] = None,
        shell: Optional[Shell] = None,
    ) -> None:
        # Canonical, so every host names a job's directory (and its wrapper's argv) the same way, whatever
        # alias it was given (``~/.vibe_remote`` -> ``~/.avibe``, ``/tmp`` -> ``/private/tmp``).
        self._jobs_dir = os.path.realpath(jobs_dir)
        self._on_hand_over = on_hand_over
        self._shell = shell or default_shell()
        # Wrappers this host spawned. Each has a reaper thread, so a finished wrapper never lingers
        # as a zombie (which would keep its process group alive), and an unreaped pid cannot be recycled.
        self._children: dict[str, subprocess.Popen] = {}
        self._late_scan = None

    @property
    def shell(self) -> Shell:
        """The shell every command of this host runs in."""
        return self._shell

    # --- paths and metadata ---------------------------------------------

    def job_dir(self, job_id: str) -> str:
        if not _JOB_ID.match(job_id):
            raise KeyError(job_id)
        return os.path.join(self._jobs_dir, job_id)

    def _path(self, job_id: str, name: str) -> str:
        return os.path.join(self.job_dir(job_id), name)

    def output_path(self, job_id: str) -> str:
        return self._path(job_id, "output.log")

    def meta(self, job_id: str) -> dict[str, Any]:
        """The job's metadata. Read in a bound: the job's directory is one its command can write to, and a
        file over the bound is refused as corrupt (``ValueError``), as unreadable JSON is."""
        try:
            with _open_for_reading(self._path(job_id, "meta.json")) as handle:
                text = handle.read(_META_CHARS + 1)
        except FileNotFoundError:
            raise KeyError(job_id) from None
        if len(text) > _META_CHARS:
            raise ValueError(f"meta.json of job {job_id} is over {_META_CHARS} characters")
        meta = json.loads(text)
        if not isinstance(meta, dict):
            raise ValueError(f"meta.json of job {job_id} is not an object")
        return meta

    def _write_meta(self, job_id: str, meta: Mapping[str, Any]) -> None:
        _write_atomic(self._path(job_id, "meta.json"), _meta_text(meta))

    def find_job(self, call: CallInstance) -> Optional[str]:
        """Look at the call's one job slot; this never enumerates the jobs directory."""
        job_id = _call_job_id(call)
        try:
            meta = self.meta(job_id)
        except KeyError:
            return None
        except (ValueError, OSError):
            logger.warning("Ignoring unreadable metadata for job slot %s", job_id)
            return None
        if call_instance(meta) != call:
            logger.warning("Ignoring mismatched call identity for job slot %s", job_id)
            return None
        return job_id

    async def find_legacy_jobs(self, calls: set[CallInstance]) -> AsyncIterator[tuple[CallInstance, Optional[str]]]:
        """Yield hits after each worker slice, and misses only when the shared cursor is exhausted.

        Only the post-readiness owner scans. Cancellation joins the current slice before closing its iterator.
        """
        pending = set(calls)
        entries = None

        def page(hits: list[tuple[CallInstance, str]]) -> bool:
            nonlocal entries
            if entries is None:
                try:
                    entries = os.scandir(self._jobs_dir)
                except FileNotFoundError:
                    return True
            deadline = time.monotonic() + _RECOVERY_SCAN_SLICE_S
            for _ in range(_RECOVERY_SCAN_PAGE):
                entry = next(entries, None)
                if entry is None:
                    return True
                # Addressed slots are never legacy evidence for a different call.
                if _LEGACY_JOB_ID.fullmatch(entry.name):
                    try:
                        call = call_instance(self.meta(entry.name))
                    except (KeyError, ValueError, OSError):
                        pass
                    else:
                        if call is not None and call in pending:
                            hits.append((call, entry.name))
                            pending.remove(call)
                            if not pending:
                                return True
                if time.monotonic() >= deadline:
                    break
            return False

        try:
            while pending:
                hits: list[tuple[CallInstance, str]] = []
                exhausted = await read_in_worker(page, hits)
                for hit in hits:
                    yield hit
                if exhausted:
                    break
                await asyncio.sleep(0.01)
            for call in pending:
                yield call, None
        finally:
            if entries is not None:
                entries.close()

    # --- decision (J1) ----------------------------------------------------

    def _create_once(self, job_id: str, name: str, value: str) -> str:
        """Create ``name`` holding ``value`` unless it exists; return what it holds, ours or the earlier writer's.

        ``link(2)`` of a written temporary file: exclusive, and never visible half-written. On Windows a rename,
        which never replaces there, and works on volumes without hard links (FAT).
        """
        target = self._path(job_id, name)
        tmp = f"{target}.{value}.{secrets.token_hex(4)}.tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            handle.write(f"{value}\n")
        try:
            (os.rename if os.name == "nt" else os.link)(tmp, target)
        except FileExistsError:
            return _read_text(target) or value
        finally:
            with contextlib.suppress(OSError):
                os.unlink(tmp)  # a leftover temp is harmless; it goes with the job directory
        # Linked: ours is durable, so nothing that fails after this may say otherwise.
        return value

    def _create_decision(self, job_id: str, value: str) -> str:
        """Try to decide; return the decision that holds, ours or the wrapper's."""
        decision = self._create_once(job_id, "decision", value)
        return decision if decision in (_GO, _ABANDON) else _ABANDON

    def _decision(self, job_id: str) -> str:
        """The job's decision; a job without one is abandoned now, as recovery requires."""
        current = _read_text(self._path(job_id, "decision"))
        if current is not None:
            return current
        self.meta(job_id)  # an unknown job raises KeyError
        return self._create_decision(job_id, _ABANDON)

    def started(self, job_id: str) -> bool:
        """Whether the command may have run. ``False`` is final: it never ran and never will."""
        return self._decision(job_id) == _GO

    # --- JobHost ------------------------------------------------------------

    async def start(
        self,
        command: str,
        *,
        cwd: str,
        env: Mapping[str, str],
        timeout_s: Optional[float],
        call: CallInstance,
    ) -> str:
        """Start ``command`` for ``call`` with ``env`` as its whole environment; return once it may run.

        Raises ``JobStartError`` when the command did not start.
        """
        if not sys.executable:
            raise JobStartError("No Python interpreter is available to run the command.")
        # A queued launch can be skipped. Once it starts, join the worker on cancellation so we
        # know which undecided wrapper to abandon, even if cancellation raced its return.
        claim = Future()
        spawned: list[str] = []

        def spawn(host, command, cwd, env, timeout_s, call):
            if not claim.set_running_or_notify_cancel():
                raise asyncio.CancelledError
            result = host._spawn(command, cwd, env, timeout_s, call)
            spawned.append(result[0])
            return result

        try:
            job_id, proc, marker, meta = await run_to_end(read_folder(
                cwd, lambda: spawn(self, command, cwd, env, timeout_s, call),
                abandon=lambda late: self._create_decision(late[0], _ABANDON),
            ), claim=claim)
            identity = await self._await_pid(job_id, proc, marker)
        except asyncio.CancelledError:
            if spawned:
                # The same atomic decision used before worker-based spawn. Do not queue Stop
                # behind unrelated default-executor work while the wrapper awaits its decision.
                self._create_decision(spawned[0], _ABANDON)
            raise
        # No await between publishing go and transferring ownership to the caller.
        decision = self._record_and_decide(job_id, meta, identity)
        if decision != _GO:
            raise JobStartError(DID_NOT_START)
        return job_id

    def _spawn(
        self,
        command: str,
        cwd: str,
        env: Mapping[str, str],
        timeout_s: Optional[float],
        call: CallInstance,
    ) -> tuple[str, subprocess.Popen, str, dict[str, Any]]:
        """The job directory, ``meta.json``, and the wrapper, which waits for the decision (J1)."""
        job_id = _call_job_id(call)
        job_dir = self.job_dir(job_id)
        created = datetime.now(timezone.utc)
        deadline = _ceil_ms(created + timedelta(seconds=timeout_s)) if timeout_s is not None else None
        may_speak = env.get("AVIBE_SPEECH_CALL")
        to_user = may_speak is not None and not may_speak.startswith("rooms:")  # ``core.speech_route.ROOMS_ONLY``
        meta: dict[str, Any] = {
            "version": 1,
            "job_id": job_id,
            "session_id": call.session_id,
            "response_id": call.response_id,
            "response_seq": call.response_seq,
            "tool_call_id": call.tool_call_id,
            "backend": "pipe",
            "command": "" if to_user else command,
            **({"speaks_by_send": True} if to_user else {}),
            "cwd": cwd,
            "timeout_s": timeout_s,
            "created_at": _iso(created),
            "state_dir": job_dir,
            "process": None,
            "terminal": None,
            "watch_id": None,
            "deadline_at": _iso(deadline) if deadline is not None else None,
        }
        try:
            # Checked before anything exists: a record the host could not read back would leave the job unmanaged.
            _meta_text(meta)
        except ValueError:
            raise JobStartError(
                f"Could not start the command: its job record would be over {_META_CHARS} characters."
            ) from None
        try:
            wrapper = _WRAPPER.path(os.path.join(self._jobs_dir, "wrapper"))
        except OSError as exc:
            raise JobStartError(f"Could not start the command: {os_reason(exc)}.") from exc
        os.makedirs(self._jobs_dir, exist_ok=True)
        try:
            os.mkdir(job_dir, 0o700)
        except FileExistsError as exc:
            raise JobStartError("This tool call already has a job directory.") from exc
        self._write_meta(job_id, meta)

        # A POSIX child may outlive its wrapper. Keep its slot address with the
        # random marker so even a fresh host can find that group without a scan
        # of history. Hex keeps the fingerprint input ASCII for every OS path.
        marker = new_process_identity_marker()
        if not _WINDOWS:
            marker += ":" + os.fsencode(job_dir).hex()
        child_env = process_identity_subprocess_env(marker, env)
        if not child_env.get('AVIBE_SPEECH_CALL'):
            child_env.pop('AVIBE_SPEECH_CALL', None)
        if self._shell.powershell:
            # Python writes a pipe in the ANSI code page otherwise; the bootstrap makes everything else UTF-8. Only
            # its standard streams: UTF-8 mode would also change the encoding of every file it opens.
            child_env.setdefault("PYTHONIOENCODING", "utf-8")
        argv = [
            sys.executable,
            "-I",
            "-S",
            "-B",  # on Windows the wrapper loads its helpers by path: no bytecode written beside them
            wrapper,
            "avibe-job",
            job_dir,
            repr(DECISION_TIMEOUT_S),
            str(OUTPUT_HEAD_BYTES),
            str(OUTPUT_TAIL_BYTES),
            repr(deadline.timestamp()) if deadline is not None else "-",
            *self._shell.prepare(command, job_dir),
        ]
        open(self.output_path(job_id), "ab").close()
        diagnostics = os.open(
            self._path(job_id, "wrapper.log"),
            os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_BINARY", 0),
            0o600,
        )
        # Windows: its own process group, so no console control event of the service reaches it, and no console
        # window, which its shell and every console program under it share.
        windows = (
            {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW, "executable": _real_python()}
            if _WINDOWS else {}
        )
        try:
            proc = subprocess.Popen(
                argv,
                cwd=cwd,
                env=child_env,
                stdin=subprocess.DEVNULL,
                stdout=diagnostics,
                stderr=diagnostics,
                start_new_session=True,
                **windows,
            )
        except OSError as exc:
            self._create_decision(job_id, _ABANDON)
            raise JobStartError(f"Could not start the command: {os_reason(exc)}.") from exc
        finally:
            os.close(diagnostics)
        self._children[job_id] = proc
        threading.Thread(target=self._reap, args=(job_id, proc), name=f"avibe-{job_id}-reaper", daemon=True).start()
        return job_id, proc, marker, meta

    def _record_and_decide(
        self, job_id: str, meta: dict[str, Any], identity: Optional[PersistedProcessIdentity]
    ) -> str:
        """Record the identity (J2), then decide: ``go`` only with an identity on record."""
        if identity is not None:
            meta["process"] = {**serialize_process_identity(identity), "pgid": identity.pid}
            self._write_meta(job_id, meta)
        return self._create_decision(job_id, _GO if identity is not None else _ABANDON)

    async def _await_pid(self, job_id: str, proc: subprocess.Popen, marker: str) -> Optional[PersistedProcessIdentity]:
        deadline = time.monotonic() + PID_TIMEOUT_S
        pid_path = self._path(job_id, "pid")
        while time.monotonic() < deadline:
            text = _read_text(pid_path)
            if text:
                heads = _heads_its_tree(job_id, proc.pid)
                if heads is None:
                    return None
                if text != str(proc.pid) or not heads:
                    logger.error("Job %s wrapper reported pid %s, expected %s", job_id, text, proc.pid)
                    return None
                return capture_spawned_process_identity(proc.pid, marker)
            if proc.poll() is not None:
                return None
            await asyncio.sleep(0.002)
        return None

    def exited_without_group(self, job_id: str) -> bool:
        """Can full stop skip a Watch slot no live process named?

        A POSIX child can outlive the shell and wrapper. Older markers do not
        advertise a slot, but the Watch still names it. Probe its recorded PGID
        with signal 0: existence calls for verification, never for a signal.
        On Windows the job object cannot outlive its wrapper.
        """
        if self._exit_code(job_id) is None:
            return False
        if _WINDOWS:
            return True
        identity = self._identity(job_id)
        return identity is None or not _group_exists(identity.pid)

    def status(self, job_id: str) -> JobStatus:
        exit_code = self._exit_code(job_id)
        if exit_code is not None:
            return JobStatus("exited", exit_code)
        if self._decision(job_id) != _GO:
            return JobStatus("gone")
        if self._alive(job_id):
            return JobStatus("running")
        # Once the wrapper attempted a resource stop, report the result even
        # if an orphan survives. Do not leave the caller waiting on that orphan.
        if self._orphaned_group_runs(job_id) and not resource_stop(self.stop_reason(job_id)):
            return JobStatus("running")
        # The wrapper writes `exit` before it exits, so look once more.
        exit_code = self._exit_code(job_id)
        return JobStatus("exited", exit_code) if exit_code is not None else JobStatus("gone")

    async def wait(self, job_id: str, *, deadline_s: Optional[float]) -> JobStatus:
        """Wait until exit, or at most ``deadline_s`` seconds from now; enforce the job's own deadline meanwhile."""
        end = None if deadline_s is None else time.monotonic() + max(0.0, deadline_s)
        delay = 0.005
        while True:
            (overdue, current), cancelled = await _off_loop(_PROBE_IO, self._probe, job_id)
            if overdue:
                # An owed timeout kill completes even if the caller was cancelled meanwhile.
                await self.kill(job_id, reason=STOP_TIMEOUT)
                if cancelled:
                    raise asyncio.CancelledError
                final, cancelled = await _off_loop(_PROBE_IO, self.status, job_id)
                if cancelled:
                    raise asyncio.CancelledError
                return final
            if cancelled:
                raise asyncio.CancelledError
            if current.state != "running":
                return current
            if end is not None:
                remaining = end - time.monotonic()
                if remaining <= 0:
                    return current
                delay = min(delay, remaining)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 0.1)

    def output(self, job_id: str, since: int = 0) -> tuple[bytes, int]:
        """At most ``OUTPUT_CHUNK_BYTES`` of raw output after offset ``since``; call again until empty.

        Offsets count the command's whole output. Past the kept head, a reader
        that falls behind the kept tail jumps forward: the new offset then
        exceeds ``since + len(data)`` by the bytes dropped from disk (J4).
        """
        # The loop watchdog identifies this method by its own code object.
        with track_read_op("job_output"):
            head_path = self.output_path(job_id)
            try:
                head_size = os.path.getsize(head_path)
            except FileNotFoundError:
                self.meta(job_id)
                return b"", since
            if since < head_size:
                with _open_for_reading(head_path, binary=True) as handle:
                    handle.seek(since)
                    data = handle.read(min(OUTPUT_CHUNK_BYTES, head_size - since))
                return data, since + len(data)
            try:
                with _open_for_reading(self._path(job_id, "tail.log"), binary=True) as handle:
                    header = _TAIL_HEADER.fullmatch(handle.readline(64))
                    if header is None:
                        raise ValueError("tail.log header")
                    tail_start = int(header.group(1))
                    start = max(since, tail_start)
                    handle.seek(start - tail_start, os.SEEK_CUR)
                    data = handle.read(OUTPUT_CHUNK_BYTES)
            except (FileNotFoundError, ValueError):
                return b"", since
            return data, start + len(data)

    async def kill(self, job_id: str, *, reason: str = STOP_KILLED) -> None:
        """Terminate the job's process tree, background children included, if it is provably the job's.

        ``reason`` is recorded first (``stop_reason``), so whoever reports the
        job later can say why it ended.
        """
        # The sequence runs to its end once begun: verification records ``stopped``, so stopping short of
        # the signals, or of the SIGKILL fallback, would leave a running group. A cancel is re-raised after.
        await run_to_end(self._kill(job_id, reason))

    async def _kill(self, job_id: str, reason: str) -> None:
        identity = self._verify_for_kill(job_id, reason)
        if identity is None:
            return
        if _WINDOWS:
            if not await _terminate_job(job_id, identity.pid):
                logger.warning("Job %s job object survived termination", job_id)
        elif not await _terminate_group(identity.pid):
            logger.warning("Job %s process group %s survived termination", job_id, identity.pid)

    def _verify_for_kill(self, job_id: str, reason: str) -> Optional[PersistedProcessIdentity]:
        """The identity to signal, once the group is provably the job's, with ``reason`` recorded; else ``None``."""
        if self._decision(job_id) != _GO:
            return None
        identity = self._identity(job_id)
        if identity is None:
            logger.warning("Job %s has no recorded process identity; not signaling", job_id)
            return None
        if not (self._alive(job_id, for_kill=True) or self._group_carries_marker(identity)):
            if not _WINDOWS and _group_exists(identity.pid):
                logger.warning("Job %s process group %s cannot be verified; not signaling", job_id, identity.pid)
            return None
        try:
            self._create_once(job_id, "stopped", reason)  # the first stopper's reason wins
        except OSError:
            # Recording is best effort at every stopper: the kill matters more than the record.
            logger.warning("Could not record why job %s was stopped", job_id, exc_info=True)
        return identity

    async def hand_over(self, job_id: str) -> str:
        """Give the job to its Watch: adopt-or-create through ``on_hand_over``, then record the id (J6).

        Raising means no Watch owns the job: it never raises after ``on_hand_over`` returned.
        """
        meta = self.meta(job_id)
        if meta.get("watch_id"):
            return meta["watch_id"]
        if self._on_hand_over is None:
            raise JobHandOverUnavailable("No Watch is available to take over the command.")
        watch_id = await self._on_hand_over(meta)
        # The Watch owns the job from here on, so nothing below may undo the handover: the recorded id
        # is a cache, and adopt-or-create finds the Watch by job id without it.
        try:
            self._record_watch(job_id, watch_id)
        except (OSError, KeyError, ValueError):
            logger.warning(
                "Job %s is Watch %s, but its meta.json could not record that", job_id, watch_id, exc_info=True
            )
        return watch_id

    def _record_watch(self, job_id: str, watch_id: str) -> None:
        meta = self.meta(job_id)
        meta["watch_id"] = watch_id
        self._write_meta(job_id, meta)

    # --- deadline (J3) and reporting --------------------------------------

    async def enforce_deadline(self, job_id: str) -> bool:
        """Kill the job if its ``deadline_at`` has passed while it runs; ``True`` if it was killed.

        Only the wrapper sees the shell exit, and it publishes the exit after draining the output, so a
        running job may already have ended on time: a live wrapper decides timeout versus exit. The
        host stops the job as the second owner once the wrapper has not, ``_WRAPPER_DECIDES_S`` late.
        """
        overdue, cancelled = await _off_loop(_ENFORCE_IO, self._overdue, job_id)
        if overdue:
            await self.kill(job_id, reason=STOP_TIMEOUT)
        if cancelled:
            raise asyncio.CancelledError
        return overdue

    def _probe(self, job_id: str) -> tuple[bool, Optional[JobStatus]]:
        """One ``wait`` poll, off the loop: overdue (to be killed), else the current status."""
        if self._overdue(job_id):
            return True, None
        return False, self.status(job_id)

    def _overdue(self, job_id: str) -> bool:
        deadline_at = self.meta(job_id).get("deadline_at")
        if not deadline_at:
            return False
        late = (datetime.now(timezone.utc) - _parse_iso(deadline_at)).total_seconds()
        return late >= _WRAPPER_DECIDES_S and self.status(job_id).state == "running"

    def stop_reason(self, job_id: str) -> Optional[str]:
        """Why the host killed the job (``"timeout"``, or the caller's reason), if it did."""
        return _read_text(self._path(job_id, "stopped"))

    def unconfirmed_stop(self, job_id: str, reason: str | None) -> bool:
        """Off-loop, observation only. A recorded attempt is not proof of exit."""
        if not resource_stop(reason):
            return False
        try:
            identity = self._identity(job_id)
            if _WINDOWS or identity is None or identity.pid <= 1:
                return True
            # Give kernel exit teardown a bounded interval, not a signal grace.
            # The group number is not authority to send another signal.
            end = time.monotonic() + 0.3
            checked_members = False
            while True:
                exists = _group_exists(identity.pid)
                left = end - time.monotonic()
                if left <= 0:
                    return True
                if not exists:
                    return False
                if sys.platform == "linux" and not checked_members and left <= 0.1:
                    # Use the tail of the same budget, only for a lingering group.
                    checked_members = True
                    if _only_dead_members(identity.pid, end):
                        return False
                    continue
                time.sleep(min(0.02, left))
        except (OSError, KeyError, ValueError, OverflowError):
            return True

    def late_stops(self) -> dict[Path, tuple[dict[str, Any], str]]:
        """Bounded outbox of late breaches, not a scan of job history.

        A link is only a hint. Require the actual stop record, immutable shell
        result, and the original call identity before routing anything.
        """
        from core.agent_core.tools.job_limit_copy import limit_line

        stops = {}
        # Retain the directory cursor across bounded batches. A damaged or
        # stale page must not starve later notices, even if it cannot be removed.
        if self._late_scan is None:
            try:
                self._late_scan = os.scandir(Path(self._jobs_dir, 'limits'))
            except FileNotFoundError:
                return stops
        try:
            entries = list(islice(self._late_scan, 16))
        except OSError:
            self._late_scan.close()
            self._late_scan = None
            raise
        if len(entries) < 16:
            self._late_scan.close()
            self._late_scan = None
        for entry in entries:
            job_id = entry.name
            try:
                if not _JOB_ID.fullmatch(job_id) or not entry.is_file(follow_symlinks=False):
                    continue
                meta = self.meta(job_id)
                call = call_instance(meta)
                if not call or _call_job_id(call) != job_id or meta.get('job_id') != job_id:
                    continue
                if not os.path.samefile(entry.path, self._path(job_id, 'stopped')):
                    continue
                code = self._exit_code(job_id)
                reason = self.stop_reason(job_id)
                breach = resource_stop(reason)
                if code is None or not breach:
                    continue
                uncertain = self.unconfirmed_stop(job_id, reason)
                line = limit_line(*breach, exit_code=code, uncertain=uncertain)
                stops[Path(entry.path)] = meta, line
            except (OSError, KeyError, ValueError, RecursionError):
                continue
        return stops

    def never_began(self, job_id: str) -> bool:
        """Whether its wrapper has noted that the shell could not be started."""
        return os.path.exists(self._path(job_id, "unstarted"))

    # --- maintenance (J5) -------------------------------------------------

    def prepare_prune(self) -> bool:
        """Discover one page of names off-loop; return whether a worklist is ready.

        Directory iteration order and seek cookies are not portable. Use a disposable byte-offset
        worklist instead. An interrupted *discovery* can be rebuilt; once published, a restart only
        reads the next page at the saved offset, without opening the jobs directory for discovery.
        """
        with _PRUNE_LOCK:
            return self._prepare_prune()

    def _prepare_prune(self) -> bool:
        worklist, cursor, building = self._prune_paths()
        if os.path.isfile(worklist):
            self._close_prune_scan()
            return True
        state = _PRUNE_DISCOVERY.get(self._jobs_dir)
        if state is None or state.scan is None:
            try:
                scan = os.scandir(self._jobs_dir)
            except FileNotFoundError:
                return True
            try:
                _write_atomic(building, "")
                build_inode = os.stat(building).st_ino
            except OSError:
                scan.close()
                raise
            state = _PruneDiscoveryState(scan=scan, build_inode=build_inode)
            _PRUNE_DISCOVERY[self._jobs_dir] = state
        try:
            with open(building, "ab") as out:
                # Another process or reset may have replaced .prune-build. Never publish a partial list.
                if os.fstat(out.fileno()).st_ino != state.build_inode:
                    self._close_prune_scan()
                    return False
                deadline = time.monotonic() + 0.25
                count = 0
                for count, entry in enumerate(islice(state.scan, _PRUNE_SCAN_PAGE), 1):
                    if _JOB_ID.fullmatch(entry.name):
                        out.write(entry.name.encode("ascii") + b"\n")
                    if time.monotonic() >= deadline:
                        return False
            if count == _PRUNE_SCAN_PAGE:
                return False
            # No cursor from the previous rotation may point into the new worklist.
            _write_atomic(cursor, "0")
            os.replace(building, worklist)
        except OSError:
            self._close_prune_scan()
            raise
        self._close_prune_scan()
        return True

    def _close_prune_scan(self) -> None:
        state = _PRUNE_DISCOVERY.pop(self._jobs_dir, None)
        if state is not None and state.scan is not None:
            state.scan.close()
            state.scan = None

    def _prune_paths(self) -> tuple[str, str, str]:
        return (
            os.path.join(self._jobs_dir, ".prune-list"),
            os.path.join(self._jobs_dir, ".prune-offset"),
            os.path.join(self._jobs_dir, ".prune-build"),
        )

    def prune(
        self,
        settled: Settled,
        *,
        older_than_s: float = FINISHED_JOB_RETENTION_S,
        max_jobs: int = 4096,
        max_time_s: float = 15,
        unsettled_watches: Optional[Callable[[list[str]], set[str]]] = None,
        report: Optional[PrunePass] = None,
        now: Optional[float] = None,
    ) -> list[str]:
        """Prune one bounded page of the durable worklist; never use it as deletion evidence."""
        if report is None:
            report = PrunePass()
        if max_jobs <= 0 or max_time_s <= 0:
            report.stop = "batch_done" if max_jobs <= 0 else "time_cap"
            return []
        with _PRUNE_LOCK:
            if not self._prepare_prune():
                report.stop = "discovery_pending"
                return []
            return self._prune(settled, older_than_s, max_jobs, max_time_s, unsettled_watches, report, now=now)

    def _prune(
        self,
        settled: Settled,
        older_than_s: float,
        max_jobs: int,
        max_time_s: float,
        unsettled_watches: Optional[Callable[[list[str]], set[str]]],
        report: PrunePass,
        *,
        now: Optional[float] = None,
    ) -> list[str]:
        removed: list[str] = []
        now_ts = time.time() if now is None else now
        cutoff = now_ts - older_than_s
        deadline = time.monotonic() + max_time_s
        worklist, cursor, _ = self._prune_paths()
        try:
            stream = open(worklist, "rb")
        except FileNotFoundError:
            report.stop = "list_exhausted"
            return removed
        live_candidates = live_job_candidates({self._jobs_dir})
        with stream:
            size = report.list_size = os.fstat(stream.fileno()).st_size
            try:
                offset = int(_read_text(cursor) or "0")
                if not 0 <= offset <= size:
                    offset = 0
            except ValueError:
                offset = 0
            stream.seek(offset)
            report.cursor_start = report.cursor_end = offset
            stop = "batch_done"
            for examined in range(0, max_jobs, _PRUNE_SETTLE_PAGE):
                if time.monotonic() >= deadline:
                    stop = "time_cap"
                    break
                if stream.tell() == size:
                    break
                candidates: list[tuple[int, str, _JobStamp]] = []
                for _ in range(min(max_jobs - examined, _PRUNE_SETTLE_PAGE)):
                    position = stream.tell()
                    if time.monotonic() >= deadline:
                        stop = "time_cap"
                        break
                    if not (line := stream.readline(256)):
                        break
                    report.examined += 1
                    if not re.fullmatch(rb"job_[a-z0-9]+\n", line):
                        report.skipped["invalid"] += 1
                        continue
                    name = line[:-1].decode("ascii")
                    try:
                        inspection = self._inspect_prunable(name, cutoff, report, live_candidates=live_candidates)
                        if inspection is not None:
                            if settled(inspection.meta):
                                candidates.append((position, name, inspection.stamp))
                            else:
                                report.skipped["unsettled"] += 1
                    except (KeyError, FileNotFoundError):
                        report.skipped["vanished"] += 1
                    except (ValueError, NotADirectoryError):
                        report.skipped["invalid"] += 1
                    except OSError:
                        report.skipped["io_error"] += 1
                # Check Watch ownership *after* durable results, as before, but share the query
                # for this page instead of scanning Watch definitions separately for each job.
                owned = unsettled_watches([name for _, name, _ in candidates]) if candidates and unsettled_watches else set()
                for index, (position, name, stamp) in enumerate(candidates):
                    if name in owned:
                        report.skipped["watch_owned"] += 1
                        continue
                    if index and time.monotonic() >= deadline:
                        report.deferred += len(candidates) - index
                        stop = "time_cap"
                        stream.seek(position)  # Resume at the first candidate we didn't finish.
                        break
                    try:
                        fresh = self._inspect_prunable(name, cutoff, report, live_candidates=live_candidates)
                        if fresh is None:
                            continue
                        if fresh.stamp != stamp:
                            report.skipped["young"] += 1
                            continue
                        shutil.rmtree(self.job_dir(name))
                        removed.append(name)
                        report.removed += 1
                        report.bytes_reclaimed += fresh.size
                    except (KeyError, FileNotFoundError):
                        report.skipped["vanished"] += 1
                    except (ValueError, NotADirectoryError):
                        report.skipped["invalid"] += 1
                    except OSError:
                        report.skipped["io_error"] += 1
                offset = stream.tell()
            _write_atomic(cursor, str(offset))
            report.cursor_end = offset
        if offset == size:
            os.unlink(worklist)
            stop = "list_exhausted"
        report.stop = stop
        return removed

    def _inspect_prunable(
        self,
        name: str,
        cutoff: float,
        report: PrunePass,
        *,
        live_candidates: Optional[set[str]] = None,
    ) -> _Inspection | None:
        job_dir = self.job_dir(name)
        dir_info = os.lstat(job_dir)
        if stat.S_ISLNK(dir_info.st_mode) or not stat.S_ISDIR(dir_info.st_mode):
            report.skipped["unexpected_shape"] += 1
            return None
        resolved = os.path.realpath(job_dir)
        try:
            if os.path.commonpath([self._jobs_dir, resolved]) != self._jobs_dir or resolved == self._jobs_dir:
                report.skipped["unexpected_shape"] += 1
                return None
        except ValueError:
            report.skipped["unexpected_shape"] += 1
            return None
        if live_candidates and (job_dir in live_candidates or resolved in live_candidates):
            report.skipped["running"] += 1
            return None
        stamp = {".": _stamp(dir_info)}
        total_bytes = 0
        with os.scandir(job_dir) as entries:
            # Runtime artifacts are a small flat set. Unexpected trees, symlinks, or oversized
            # directories could make either the age check or recursive deletion unsafe or unbounded.
            found = False
            for index, entry in enumerate(entries):
                found = True
                info = entry.stat(follow_symlinks=False)
                if index >= 64 or stat.S_ISLNK(info.st_mode) or stat.S_ISDIR(info.st_mode):
                    report.skipped["unexpected_shape"] += 1
                    return None
                if info.st_mtime > cutoff:
                    report.skipped["young"] += 1
                    return None
                stamp[entry.name] = _stamp(info)
                total_bytes += info.st_size
            if not found:
                report.skipped["empty"] += 1
                return None
        meta = self.meta(name)
        inspection = _Inspection(stamp, total_bytes, meta, self._identity_from_meta(meta))
        # An exited wrapper can still be draining children that hold its pipe.
        if self._alive(name, inspection) or self._orphaned_group_runs(name, inspection):
            report.skipped["running"] += 1
            return None
        if self._exit_code(name) is None and _unverified_live_pid(self._path(name, "pid"), inspection.identity):
            report.skipped["running"] += 1
            return None
        return inspection

    # --- internals --------------------------------------------------------

    def _exit_code(self, job_id: str) -> Optional[int]:
        text = _read_text(self._path(job_id, "exit"))
        if text is None:
            return None
        try:
            return int(text)
        except ValueError:
            return None

    def _identity(self, job_id: str) -> Optional[PersistedProcessIdentity]:
        return self._identity_from_meta(self.meta(job_id))

    @staticmethod
    def _identity_from_meta(meta: dict[str, Any]) -> Optional[PersistedProcessIdentity]:
        process = meta.get("process")
        if not isinstance(process, dict) or process.get("pgid") != process.get("pid"):
            return None
        return process_identity_from_payload(
            {key: process.get(key) for key in ("pid", "create_time", "worker_fingerprint")}, process.get("pid")
        )

    def _alive(self, job_id: str, inspection: _Inspection | None = None, *, for_kill: bool = False) -> bool:
        """Whether the job's wrapper still runs: our child, or the process whose argv names this job."""
        child = self._children.get(job_id)
        if child is not None:
            if _WINDOWS:
                return child.poll() is None  # checks the process handle directly
            # waitpid can reap the wrapper before the reaper publishes returncode. POSIX poll()
            # also returns None while wait() owns its lock. Check the session leader first;
            # any surviving children still need the separate orphaned-group marker check.
            return _heads_its_tree(job_id, child.pid) is True and child.returncode is None
        identity = inspection.identity if inspection is not None else self._identity(job_id)
        if identity is None:
            return False
        if _WINDOWS and not windows_job.process_running(identity.pid):
            return False  # an ended process stays readable for a moment, and its object for as long as it is held
        try:
            argv = psutil.Process(identity.pid).cmdline()
        except (psutil.Error, OSError, SystemError):
            # Gone, a zombie, or unreadable: none of them proves the job still runs.
            return False
        job_dir = self.job_dir(job_id)
        if not any(argv[i : i + 2] == ["avibe-job", job_dir] for i in range(len(argv) - 1)):
            return False
        live = inspect_process_identity(identity.pid)
        # A recorded wrapper's argv can still name the original job directory
        # after a copy. Keep observing it, but don't signal on that alone.
        if for_kill and (live is None or not live.home_readable):
            return False
        return live is None or not live.other_home

    def belongs_to_another_home(self, job_id: str) -> bool:
        """Tell a copied Watch from a job that actually died without an exit code."""
        identity = self._identity(job_id)
        if identity is None:
            return False
        live = inspect_process_identity(identity.pid)
        if live is not None and process_identity_is_foreign(identity, live):
            return True
        return process_group_identity_status(identity.pid, identity, logger, "agent job") == "foreign"

    def _orphaned_group_runs(self, job_id: str, inspection: _Inspection | None = None) -> bool:
        """The wrapper was killed on its own (SIGKILL), but its group still provably runs the job.

        Never on Windows: the tree ends with the wrapper's handle to its job object.
        """
        if _WINDOWS:
            return False
        identity = inspection.identity if inspection is not None else self._identity(job_id)
        if identity is None or not _group_exists(identity.pid):
            return False
        # A denied home lookup must not turn a marked, running group into a
        # lost job or make it eligible for pruning. Only a match allows kill.
        return process_group_identity_status(identity.pid, identity, logger, "agent job") in {"match", "home_unknown"}

    def _group_carries_marker(self, identity: PersistedProcessIdentity) -> bool:
        return process_group_identity_status(identity.pid, identity, logger, "agent job") == "match"

    def _reap(self, job_id: str, proc: subprocess.Popen) -> None:
        """The reaper thread: wait for the wrapper, then drop it from the registry."""
        proc.wait()
        if self._children.get(job_id) is proc:
            del self._children[job_id]


def _heads_its_tree(job_id: str, pid: int) -> Optional[bool]:
    """Whether the wrapper ``pid`` heads the job's tree: it leads its own process group, or on Windows it is
    in the job object it creates before it writes ``pid``. ``None`` when the process is already gone."""
    if _WINDOWS:
        job = windows_job.open_job(_job_object_name(job_id))
        if job is None:
            return False
        try:
            return windows_job.job_contains(job, pid)
        finally:
            windows_job.close_handle(job)
    try:
        return os.getpgid(pid) == pid
    except ProcessLookupError:
        return None


async def _terminate_job(
    job_id: str, wrapper_pid: int, timeout_s: float = DEFAULT_PROCESS_TERMINATE_TIMEOUT_SECONDS
) -> bool:
    """Windows: end the verified job's tree through its job object; ``True`` once none of it runs.

    The job is ended only while the wrapper is one of its members. A job that cannot be opened, or that the
    wrapper has left, has lost or is losing its last handle, and with it every member (``KILL_ON_JOB_CLOSE``).
    """
    job = windows_job.open_job(_job_object_name(job_id))
    if job is None:
        return True
    try:
        if not windows_job.job_contains(job, wrapper_pid):
            return True
        windows_job.terminate_job(job)
        deadline = time.monotonic() + timeout_s
        # The job counts a process out before the process has ended; ``status`` asks the wrapper itself.
        while windows_job.active_processes(job) or windows_job.process_running(wrapper_pid):
            if time.monotonic() >= deadline:
                return False
            await asyncio.sleep(0.02)
        return True
    finally:
        windows_job.close_handle(job)


def _only_dead_members(pgid: int, end: float) -> bool:
    """Linux report only: a signal-zero probe can find a group of unreaped exits.

    Never infer absence from an empty/filtered list, an unreadable member or
    a zombie thread leader with other threads. Include the wrapper itself.
    """
    try:
        if os.readlink('/proc/self') != str(os.getpid()):
            return False
        with open('/proc/self/mountinfo', 'rb') as mounts:
            for line in mounts:
                if time.monotonic() >= end:
                    return False
                fields = line.split()
                if fields[4] == b'/proc':
                    if fields[3] != b'/' or fields[-3] != b'proc' or b'hidepid=' in line:
                        return False
                    break
            else:
                return False

        def snapshot() -> set[tuple[int, int]]:
            dead = set()
            with os.scandir('/proc') as entries:
                for entry in entries:
                    if time.monotonic() >= end:
                        return set()
                    if not entry.name.isdecimal():
                        continue
                    pid = int(entry.name)
                    try:
                        if os.getpgid(pid) != pgid:
                            continue
                    except ProcessLookupError:
                        continue
                    with open(f'/proc/{pid}/stat', 'rb', buffering=0) as stream:
                        # comm may contain parentheses and newlines. Fields 3, 5, 6, 20 and 22.
                        fields = stream.read(4096).rsplit(b') ', 1)[1].split()
                    if (fields[0] not in (b'Z', b'X') or int(fields[2]) != pgid
                            or int(fields[3]) != pgid or fields[17] != b'1'):
                        return set()
                    dead.add((pid, int(fields[19])))
            return dead

        members = snapshot()
        return bool(members) and members == snapshot() and time.monotonic() < end
    except (OSError, IndexError, ValueError, OverflowError):
        return False


def _group_exists(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


async def _terminate_group(pgid: int, timeout_s: float = DEFAULT_PROCESS_TERMINATE_TIMEOUT_SECONDS) -> bool:
    """SIGTERM the verified group, then SIGKILL what is left; ``True`` once the group is gone.

    The group was verified just before. A process group id is not reused while
    the group exists, so signaling it until it is gone reaches only its members.
    Signals go out from the event loop at once, never queued behind the shared
    worker threads; the waits between them are asynchronous.
    """
    if pgid <= 1 or pgid == os.getpgrp():
        logger.error("Refusing to signal process group %s", pgid)
        return False
    for sig in (signal.SIGTERM, KILL_SIGNAL):
        try:
            os.killpg(pgid, sig)
        except ProcessLookupError:
            return True
        except PermissionError:
            return False
        deadline = time.monotonic() + timeout_s
        while _group_exists(pgid):
            if time.monotonic() >= deadline:
                break
            await asyncio.sleep(0.02)
        else:
            return True
    return not _group_exists(pgid)


def _unverified_live_pid(pid_path: str, identity: Optional[PersistedProcessIdentity]) -> bool:
    """Fail closed when a job without an exit file names a live process whose identity is unverified."""
    text = _read_text(pid_path)
    if not text:
        return False
    try:
        pid = int(text)
    except ValueError:
        return False
    if pid <= 0:
        return False
    if identity is not None and identity.pid == pid:
        # Recorded process identity was already checked by _alive() and _orphaned_group_runs().
        return False
    try:
        proc = psutil.Process(pid)
        return proc.is_running() and proc.status() != psutil.STATUS_ZOMBIE
    except psutil.AccessDenied:
        # AccessDenied implies the process exists; fail closed for an unverified PID.
        return True
    except (psutil.Error, OSError):
        return False


def prune_finished_jobs(
    jobs_dir: str | os.PathLike[str],
    *,
    settled: Settled,
    max_age_seconds: float = FINISHED_JOB_RETENTION_S,
    max_entries_per_pass: int = 2048,
    max_time_s: float = 15.0,
    unsettled_watches: Optional[Callable[[list[str]], set[str]]] = None,
    now: Optional[float] = None,
) -> JobPruneStats:
    """Safely prune up to ``max_entries_per_pass`` finished job directories under ``jobs_dir``.

    Reuses ``LocalJobHost``'s durable worklist, shared discovery state, and ``_PRUNE_LOCK`` so
    concurrent callers share progress without duplicating work or resetting ``.prune-build``.
    Requires an explicit J5 ``settled`` predicate and fails closed on invalid inputs, symlinks,
    or live/unsettled jobs.
    """
    if max_entries_per_pass <= 0 or max_time_s <= 0 or not callable(settled):
        return JobPruneStats()
    raw_root = os.fspath(jobs_dir)
    try:
        root_info = os.lstat(raw_root)
    except OSError:
        return JobPruneStats()
    if stat.S_ISLNK(root_info.st_mode) or not stat.S_ISDIR(root_info.st_mode):
        return JobPruneStats()

    canonical = os.path.realpath(raw_root)
    report = PrunePass()
    started = time.monotonic()
    discovery_deadline = started + min(max_time_s, 2.0)
    host = LocalJobHost(canonical)

    with _PRUNE_LOCK:
        try:
            ready = host._prepare_prune()
            while not ready and time.monotonic() < discovery_deadline:
                ready = host._prepare_prune()
        except OSError:
            return JobPruneStats()
        if not ready:
            return JobPruneStats(has_more=True)

        remaining_s = max_time_s - (time.monotonic() - started)
        if remaining_s <= 0:
            return JobPruneStats(has_more=True)

        try:
            host._prune(
                settled,
                max_age_seconds,
                max_entries_per_pass,
                remaining_s,
                unsettled_watches,
                report,
                now=now,
            )
        except OSError:
            return JobPruneStats(has_more=True)

    return JobPruneStats(
        scanned=report.examined,
        deleted=report.removed,
        skipped_live=report.skipped["running"],
        skipped_recent=report.skipped["young"],
        skipped_unsettled=report.skipped["unsettled"],
        skipped_watch_owned=report.skipped["watch_owned"],
        skipped_invalid=report.skipped["invalid"] + report.skipped["unexpected_shape"] + report.skipped["empty"],
        bytes_reclaimed=report.bytes_reclaimed,
        has_more=report.stop != "list_exhausted",
    )
