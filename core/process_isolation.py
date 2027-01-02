"""Helpers for isolating and terminating managed child processes."""

from __future__ import annotations

import errno
import hashlib
import hmac
import logging
import math
import os
import secrets
import signal
import stat
import subprocess
import sys
import time
from dataclasses import dataclass, replace
from typing import Any, Callable, Iterable, Iterator, Literal, Mapping

import psutil

from config import paths

KILL_SIGNAL = getattr(signal, "SIGKILL", signal.SIGTERM)
PROCESS_IDENTITY_ENV = "AVIBE_PROCESS_IDENTITY"
PROCESS_HOME_ENV = "AVIBE_PROCESS_HOME"
DEFAULT_PROCESS_TERMINATE_TIMEOUT_SECONDS = 3.0

#: A foreign worker is alive, but its copied record has no authority here.
ProcessLivenessStatus = Literal["alive", "gone", "foreign", "unknown"]

#: Only an unconfirmed tree needs its durable handle retained in this home.
ProcessReapOutcome = Literal["reaped", "gone", "foreign", "unconfirmed"]

#: What a LOOK established about a managed tree, with nothing signalled: something of
#: it is still there, it is provably gone, or this pass could not tell. A caller
#: deciding whether it may start a second copy of that work must treat the last two
#: differently -- only "gone" is permission.
ProcessTreePresence = Literal["present", "gone", "unknown"]


@dataclass(frozen=True)
class ProcessIdentity:
    pid: int
    create_time: float
    worker_fingerprint: str | None
    # False when the environment could not be read: the marker is unknown, which
    # is not the same as absent (``worker_fingerprint`` is then ``None`` too).
    marker_readable: bool = True
    other_home: bool = False
    home_readable: bool = True
    other_user: bool = False  # Only checked on POSIX when the environment is unreadable.
    environment_empty: bool = False  # Zero bytes on Linux: an exec under way, or erased for good.


@dataclass(frozen=True)
class PersistedProcessIdentity:
    pid: int
    create_time: float
    worker_fingerprint: str


def new_process_identity_marker() -> str:
    """Return a high-entropy marker inherited by a managed process tree."""
    return secrets.token_hex(32)


def fingerprint_process_marker(marker: str) -> str:
    return f"sha256:{hashlib.sha256(marker.encode('ascii')).hexdigest()}"


def stamp_process_home(env: dict[str, str]) -> None:
    """Bind a managed child to the launcher's physical home, not an inherited override."""
    env[PROCESS_HOME_ENV] = str(paths.physical_home(paths.get_vibe_remote_dir()))


def process_identity_subprocess_env(marker: str, base: Mapping[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ if base is None else base)
    env[PROCESS_IDENTITY_ENV] = marker
    stamp_process_home(env)
    return env


def process_belongs_to_another_home(env: Mapping[str, str]) -> bool | None:
    """True for a copy, False for local/moved/legacy, None for a failed comparison.

    The path travels with the live worker, never with the copied database. It
    can veto a signal, never authorize one. Older workers have no such path.
    """
    prior = env.get(PROCESS_HOME_ENV)
    if not isinstance(prior, str) or not os.path.isabs(prior):
        return False
    try:
        try:
            owner = os.stat(prior)
        except FileNotFoundError:
            return False  # The original directory moved.
        here = os.stat(paths.get_vibe_remote_dir())
    except (OSError, ValueError):
        return None  # A denied stat is not evidence of a move.
    return bool(
        owner.st_ino and here.st_ino and stat.S_ISDIR(owner.st_mode) and stat.S_ISDIR(here.st_mode)
        and not os.path.samestat(owner, here)
    )


def pid_belongs_to_another_home(pid: int) -> bool | None:
    """For recorded servers with their own identity proofs, apply just the live-home veto."""
    try:
        env = psutil.Process(pid).environ()
    except (psutil.Error, OSError, ValueError):
        return False
    return process_belongs_to_another_home(env)


def capture_spawned_process_identity(
    pid: int,
    marker: str,
    *,
    on_error: Callable[[BaseException], None] | None = None,
) -> PersistedProcessIdentity | None:
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return None
    try:
        create_time = float(psutil.Process(pid).create_time())
    except (psutil.Error, OSError, TypeError, ValueError, OverflowError) as exc:
        # Callers may retain a safe diagnostic without changing the fail-closed
        # identity result or gaining authority to signal an unverified pid.
        if on_error is not None:
            on_error(exc)
        return None
    if not math.isfinite(create_time) or create_time <= 0:
        return None
    return PersistedProcessIdentity(
        pid=pid,
        create_time=create_time,
        worker_fingerprint=fingerprint_process_marker(marker),
    )


def serialize_process_identity(identity: PersistedProcessIdentity) -> dict[str, Any]:
    """The JSON form of a captured identity, for any store that persists one."""

    return {
        "pid": identity.pid,
        "create_time": identity.create_time,
        "worker_fingerprint": identity.worker_fingerprint,
    }


def is_valid_worker_fingerprint(value: Any) -> bool:
    if not isinstance(value, str) or not value.startswith("sha256:") or len(value) != 71:
        return False
    return all(char in "0123456789abcdef" for char in value[7:])


def process_identity_from_payload(
    payload: Any,
    pid: int,
) -> PersistedProcessIdentity | None:
    """Rebuild a persisted identity, or ``None`` if the payload cannot be trusted.

    Deliberately strict, because the ONLY consumer of the result is a kill: a
    payload that has been truncated, hand-edited, or written by an older format
    must produce ``None`` (leave the process alone) rather than a plausible-looking
    identity that authorises signalling some unrelated pid.
    """

    if not isinstance(payload, dict):
        return None
    identity_pid = payload.get("pid")
    create_time = payload.get("create_time")
    worker_fingerprint = payload.get("worker_fingerprint")
    try:
        normalized_create_time = float(create_time)
    except (TypeError, ValueError, OverflowError):
        return None
    if (
        not isinstance(identity_pid, int)
        or isinstance(identity_pid, bool)
        or identity_pid != pid
        or not isinstance(create_time, (int, float))
        or isinstance(create_time, bool)
        or not math.isfinite(normalized_create_time)
        or normalized_create_time <= 0
        or not is_valid_worker_fingerprint(worker_fingerprint)
    ):
        return None
    return PersistedProcessIdentity(
        pid=identity_pid,
        create_time=normalized_create_time,
        worker_fingerprint=worker_fingerprint,
    )


def _marker_matches(expected: PersistedProcessIdentity, live: ProcessIdentity) -> bool:
    return live.worker_fingerprint is not None and hmac.compare_digest(
        expected.worker_fingerprint,
        live.worker_fingerprint,
    )


def process_identity_matches(
    expected: PersistedProcessIdentity,
    live: ProcessIdentity,
) -> bool:
    """Whether ``live`` is the recorded process, by its inherited marker.

    The marker is the authority, not the birth time: on macOS psutil's displayed
    create time can shift while the same execution keeps running, and a 256-bit
    marker only the managed tree inherits cannot be carried by a stranger holding
    a recycled pid.
    """

    return expected.pid == live.pid and not live.other_home and _marker_matches(expected, live)


def process_identity_is_foreign(expected: PersistedProcessIdentity, live: ProcessIdentity) -> bool:
    """Only our recorded marker in another home proves a copy, not a recycled pid."""
    return live.other_home and expected.pid == live.pid and _marker_matches(expected, live)


def process_identity_recycled(expected: PersistedProcessIdentity, live: ProcessIdentity) -> bool:
    """Whether the recorded pid now provably belongs to another process.

    A matching marker wins over a shifted birth time. With the environment
    denied, only a different real UID or a distinct Windows creation stamp
    proves reuse. POSIX wall-clock birth times can shift under a live worker.
    """

    if not live.marker_readable:
        return live.other_user or (
            os.name == "nt" and math.isfinite(live.create_time) and live.create_time > 0
            and abs(live.create_time - expected.create_time) > 1.0
        )
    return live.create_time != expected.create_time and not _marker_matches(expected, live)


def _open_process_identity(pid: int) -> tuple[psutil.Process, ProcessIdentity]:
    process = psutil.Process(pid)
    create_time = float(process.create_time())
    worker_fingerprint = None
    marker_readable = True
    other_user = False
    environment_empty = False
    try:
        env = process.environ()
        # Linux can return zero bytes from /proc/PID/environ during exec.
        # An empty mapping proves neither a missing marker nor a legacy home.
        if psutil.LINUX and not env:
            environment_empty = True
            raise psutil.AccessDenied(pid)
        marker = env.get(PROCESS_IDENTITY_ENV)
        other_home = process_belongs_to_another_home(env)
    except (psutil.NoSuchProcess, ProcessLookupError):
        # A readable creation time does not prove the process is still alive:
        # Windows can retain its process object after the native handle wait.
        # Preserve the exit evidence instead of reporting an unreadable live
        # identity, which recovery could then miscount as a fresh termination.
        raise
    except (psutil.Error, OSError):
        marker = None
        marker_readable = False
        other_home = None  # The same denied read hid the home stamp too.
        if os.name != "nt":
            try:
                other_user = process.uids().real != os.getuid()
            except (psutil.Error, OSError, AttributeError):
                pass  # No readable owner is not evidence of a stranger.
    if isinstance(marker, str) and marker:
        worker_fingerprint = fingerprint_process_marker(marker)
    return process, ProcessIdentity(
        pid=pid,
        create_time=create_time,
        worker_fingerprint=worker_fingerprint,
        marker_readable=marker_readable,
        other_home=other_home is True,
        home_readable=other_home is not None,
        other_user=other_user,
        environment_empty=environment_empty,
    )


class _RecoveryReads:
    """One retry budget per tree, shared by discovery, TERM and KILL. Never cache proof."""

    def __init__(
        self, logger: logging.Logger, label: str, expected: PersistedProcessIdentity, *, retry_reads: bool = True,
    ) -> None:
        self.expected = expected
        self.logger = logger
        self.label = label
        self.delays = iter((0.05, 0.2, 0.55) if retry_reads else ())
        self.remaining = 1.0
        self.empty: tuple[psutil.Process, ProcessIdentity] | None = None

    def retry(self) -> bool:
        # Charge time spent waiting for proof, not the TERM grace period.
        delay = next(self.delays, None)
        if delay is None or delay >= self.remaining:
            return False
        started = time.monotonic()
        time.sleep(delay)
        self.remaining -= time.monotonic() - started
        return self.remaining > 0

    def read(self, pid: int) -> tuple[psutil.Process, ProcessIdentity] | None:
        self.empty = None
        try:
            process, live = _open_process_identity(pid)
        except (psutil.NoSuchProcess, ProcessLookupError):
            raise
        except (psutil.Error, OSError, ValueError):
            return None
        # No home lookup can turn a different marker into ours.
        if live.marker_readable and (live.home_readable or not _marker_matches(self.expected, live)):
            return process, live
        if pid == self.expected.pid and process_identity_recycled(self.expected, live):
            return process, live  # Only the leader can be compared with its recorded birth.
        if live.environment_empty:
            self.empty = process, live
        return None

    def open(self, pid: int) -> tuple[psutil.Process, ProcessIdentity]:
        while (result := self.read(pid)) is None:
            if not self.retry():
                if self.empty is not None:
                    # No exec lasts this long: a program that erased its environment (a title written
                    # over it) has no marker. It must not hold a recycled pid until it exits.
                    process, live = self.empty
                    return process, replace(live, marker_readable=True)
                self.logger.warning("%s pid=%s: unreadable worker identity", self.label, pid)
                raise psutil.AccessDenied(pid)
        return result

    def mismatch(self, live: ProcessIdentity) -> None:
        reason = "another marker" if live.worker_fingerprint else "missing marker"
        if not live.marker_readable:
            reason = "recycled pid"
        elif live.other_home and _marker_matches(self.expected, live):
            reason = "another home"
        self.logger.warning("%s pid=%s: %s", self.label, live.pid, reason)


def inspect_process_identity(pid: int) -> ProcessIdentity | None:
    """Return the birth identity and inherited marker for a live process."""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return None
    try:
        _process, identity = _open_process_identity(pid)
    except (psutil.Error, OSError, ValueError):
        return None
    return identity


def probe_process_liveness(
    pid: int, *, expected_identity: PersistedProcessIdentity | None = None,
) -> ProcessLivenessStatus:
    """Say whether a pid is occupied, free, or unanswerable right now.

    ``inspect_process_identity`` collapses the third answer into ``None``, and for
    its own callers that is correct: they are deciding whether they may still
    *steer* a process, and a pid they cannot read is one they must not signal
    either way. A caller deciding whether to DISCARD the only durable handle on
    that process needs the answers apart. "Gone" retires the record because there
    is nothing left to kill; "unanswerable" -- an exhausted fd table, a
    ``/proc`` read losing a race, a platform refusing ``create_time`` -- says
    only that this pass could not look, and throwing the record away then makes a
    still-running backup unkillable by every pass after it too.

    A known foreign worker is reported separately so recovery can retire a
    copied record without charging a termination to this home.
    """

    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        # Not a pid at all, so there is no process to preserve a handle for.
        return "gone"
    try:
        _, identity = _open_process_identity(pid)
    except (psutil.NoSuchProcess, ProcessLookupError):
        return "gone"
    except (psutil.Error, OSError, ValueError):
        return "unknown"
    if expected_identity is not None and process_identity_is_foreign(expected_identity, identity):
        return "foreign"
    return "alive"


def capture_writer(pid: int | None, fingerprint: str | None) -> dict[str, Any] | None:
    """Record the direct parent too: only its death authorizes orphan Stop."""
    from vibe.runtime import process_start_token

    parent = os.getpid()
    launch = _capture_marked(pid, fingerprint, parent)
    if launch and (birth := process_start_token(parent)):
        return dict(launch, parent_pid=parent, parent_birth=birth)
    return None


def _capture_marked(pid: int | None, fingerprint: str | None, parent: int) -> dict[str, Any] | None:
    from vibe.runtime import process_start_token

    if not isinstance(pid, int) or pid <= 1 or not is_valid_worker_fingerprint(fingerprint):
        return None
    try:
        birth = process_start_token(pid)
        process, live = _open_process_identity(pid)
        if (birth and process.ppid() == parent and live.home_readable and not live.other_home and live.worker_fingerprint == fingerprint
                and math.isfinite(live.create_time) and live.create_time > 0
                and process.status() != psutil.STATUS_ZOMBIE and process_start_token(pid) == birth):
            return dict(serialize_process_identity(PersistedProcessIdentity(pid, live.create_time, fingerprint)), birth=birth)
    except (psutil.Error, OSError, TypeError, ValueError, OverflowError):
        pass
    return None


def writer_state(payload: object) -> ProcessLivenessStatus:
    """Off-loop. A reoccupied pid is gone, an unreadable launch is not."""
    from vibe.runtime import process_start_token

    if not isinstance(payload, dict):
        return "unknown"
    owner = process_identity_from_payload(payload, payload.get("pid"))
    birth = payload.get("birth")
    if not owner or owner.pid <= 1 or not isinstance(birth, str) or not birth:
        return "unknown"
    try:
        process, live = _open_process_identity(owner.pid)
        token = process_start_token(owner.pid)
        if process.status() == psutil.STATUS_ZOMBIE or (token and token != birth):
            return "gone"
        if token == birth and live.home_readable and process_identity_matches(owner, live):
            return "alive"
    except (psutil.NoSuchProcess, ProcessLookupError):
        return "gone"
    except (psutil.Error, OSError, ValueError, OverflowError):
        pass
    return "unknown"


def started_here(writer: object) -> bool:
    """A warm child of this service is not an orphan, even after losing its in-memory Turn."""
    from vibe.runtime import process_start_token

    return (isinstance(writer, dict) and writer.get("parent_pid") == os.getpid()
            and bool(writer.get("parent_birth")) and writer["parent_birth"] == process_start_token(os.getpid()))


def capture_writer_command(writer: dict, command: psutil.Process) -> dict | None:
    """Pin a marked descendant while its verified writer still owns it."""
    try:
        parents = command.parents()
        if not parents or not any(p.pid == writer["pid"] for p in parents):
            return None
        target = _capture_marked(command.pid, writer["worker_fingerprint"], parents[0].pid)
        if target and command.is_running() and writer_state(writer) == "alive":
            return dict(target, parent_pid=writer["parent_pid"], parent_birth=writer["parent_birth"])
    except (psutil.Error, OSError, KeyError):
        pass
    return None


def signal_orphan(target: dict, sig: int) -> bool:
    """A deliberate Stop only. Pin first, then recheck the old controller and its worker."""
    from vibe.runtime import _terminate_process_windows, process_start_token

    pid, parent, birth = target.get("pid"), target.get("parent_pid"), target.get("parent_birth")
    if (not isinstance(pid, int) or pid <= 1 or pid == os.getpid() or not isinstance(parent, int)
            or parent <= 1 or pid == parent or not isinstance(birth, str) or not birth):
        return False

    def verified() -> bool:
        # The old controller can have been replaced at the same pid. Windows
        # retains that original ppid; Unix may reparent to a subreaper, not init.
        token = process_start_token(parent)
        if token == birth or (not token and probe_process_liveness(parent) != "gone"):
            return False
        return writer_state(target) == "alive"

    try:
        if sys.platform == "win32":
            return _terminate_process_windows(pid, timeout=0.2, verify=verified)
        if sys.platform == "linux" and hasattr(os, "pidfd_open") and hasattr(signal, "pidfd_send_signal"):
            try:
                fd = os.pidfd_open(pid)
            except OSError as exc:
                if exc.errno != errno.ENOSYS:
                    return False
            else:
                try:
                    if not verified():
                        return False
                    try:
                        signal.pidfd_send_signal(fd, sig)
                        return True
                    except OSError as exc:
                        if exc.errno != errno.ENOSYS:
                            return False
                finally:
                    os.close(fd)
        # Python or the running kernel lacks pidfd support. Recheck even if we just held a pidfd.
        if sys.platform in ("darwin", "linux") and verified():
            os.kill(pid, sig)
            return True
    except (psutil.Error, OSError, OverflowError, ValueError):
        pass
    return False


def isolated_subprocess_kwargs(*, console: bool = True) -> dict[str, Any]:
    """Return subprocess kwargs that put a child outside this process group.

    ``console=False`` is for a console program that only ever runs in the
    background. On Windows it then gets no console window, which a parent with
    no console of its own -- the desktop app starts the service that way --
    would otherwise open for it. Desktop-managed processes always use this
    policy, including callers that leave ``console`` at its CLI default.
    """
    if os.name == "nt":
        flags = subprocess.CREATE_NEW_PROCESS_GROUP
        desktop_managed = any(
            os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}
            for name in ("AVIBE_DESKTOP_SHELL", "AVIBE_DESKTOP_MANAGED_RUNTIME")
        )
        if not console or desktop_managed:
            flags |= subprocess.CREATE_NO_WINDOW
        return {"creationflags": flags}
    return {"start_new_session": True}


def _safe_signal_known_process_group(
    pgid: int,
    pid: int,
    sig: int,
    logger: logging.Logger,
    label: str,
    *,
    expected_identity: PersistedProcessIdentity | None = None,
    require_leader: bool = True,
    recovery: _RecoveryReads | None = None,
) -> bool:
    if os.name == "nt" or not hasattr(os, "getpgid") or not hasattr(os, "killpg"):
        return False
    if expected_identity is not None:
        recovery = recovery or _RecoveryReads(logger, label, expected_identity)
        if require_leader:
            try:
                _process, live_identity = recovery.open(expected_identity.pid)
                live_pgid = os.getpgid(expected_identity.pid)
            except (ProcessLookupError, psutil.NoSuchProcess):
                logger.warning(
                    "Refusing to signal %s process group pgid=%s because its supervisor exited",
                    label,
                    pgid,
                )
                return False
            except Exception:
                logger.debug(
                    "Failed to revalidate %s process group pgid=%s before signaling",
                    label,
                    pgid,
                    exc_info=True,
                )
                return False
            if not process_identity_matches(expected_identity, live_identity):
                recovery.mismatch(live_identity)
                return False
            if live_pgid != pgid:
                logger.warning(
                    "Refusing to signal %s process group pgid=%s because its supervisor moved",
                    label,
                    pgid,
                )
                return False
        elif process_group_identity_status(pgid, expected_identity, logger, label, recovery=recovery) != "match":
            logger.warning(
                "Refusing to signal %s process group pgid=%s without a matching supervisor marker",
                label,
                pgid,
            )
            return False
    # Recheck our own group after any wait for worker proof.
    try:
        own_pgid = os.getpgrp()
    except Exception:
        logger.debug("Failed to inspect the service process group while signaling %s pid=%s", label, pid, exc_info=True)
        return False
    if pgid == own_pgid:
        logger.error(
            "Refusing to signal %s process group for pid=%s because it matches the avibe service pgid=%s",
            label,
            pid,
            own_pgid,
        )
        return False
    try:
        logger.info(
            "Signaling %s process group pgid=%s pid=%s signal=%s service_pgid=%s",
            label,
            pgid,
            pid,
            sig,
            own_pgid,
        )
        os.killpg(pgid, sig)
        return True
    except ProcessLookupError:
        return True
    except Exception:
        logger.debug("Failed to signal %s process group pgid=%s", label, pgid, exc_info=True)
        return False


def _safe_signal_process_group(pid: int, sig: int, logger: logging.Logger, label: str) -> bool:
    if os.name == "nt" or not hasattr(os, "getpgid") or not hasattr(os, "killpg"):
        return False
    try:
        pgid = os.getpgid(pid)
    except ProcessLookupError:
        return True
    except Exception:
        logger.debug("Failed to inspect process group for %s pid=%s", label, pid, exc_info=True)
        return False
    return _safe_signal_known_process_group(pgid, pid, sig, logger, label)


def signal_process_tree(process: Any, sig: int, logger: logging.Logger, label: str) -> None:
    """Signal a managed process group, falling back to the direct process."""
    pid = getattr(process, "pid", None)
    if isinstance(pid, int) and _safe_signal_process_group(pid, sig, logger, label):
        return

    try:
        logger.info("Signaling %s direct process pid=%s signal=%s", label, pid, sig)
        if sig == signal.SIGTERM:
            process.terminate()
        elif sig == KILL_SIGNAL:
            process.kill()
        else:
            process.send_signal(sig)
    except ProcessLookupError:
        return


def _process_group_exists(pgid: int, logger: logging.Logger, label: str) -> bool:
    if os.name == "nt" or not hasattr(os, "killpg"):
        return False
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except Exception:
        logger.debug("Failed to inspect %s process group pgid=%s", label, pgid, exc_info=True)
        return True
    return True


def process_group_exists(pgid: int, logger: logging.Logger, label: str) -> bool:
    """Return whether an isolated POSIX process group still has members."""
    if not isinstance(pgid, int) or isinstance(pgid, bool) or pgid <= 0:
        return False
    return _process_group_exists(pgid, logger, label)


def _group_identities(pgid: int, recovery: _RecoveryReads | None) -> Iterator[ProcessIdentity | None]:
    # The user command may be permanently unreadable. Give the anchor a
    # chance before sleeping, then revisit only unreadable members, together.
    candidates: Iterable[int] = (p.info.get("pid") for p in psutil.process_iter(["pid"]))
    while True:
        unreadable = []
        for pid in candidates:
            if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
                continue
            try:
                if os.getpgid(pid) != pgid:
                    continue
            except (OSError, ValueError, OverflowError):
                continue
            if recovery is None:
                yield inspect_process_identity(pid)
                continue
            try:
                result = recovery.read(pid)
                if result is None:
                    unreadable.append(pid)
                elif os.getpgid(pid) == pgid:
                    yield result[1]
            except (psutil.NoSuchProcess, OSError):
                yield None
        if not unreadable or recovery is None:
            return
        if not recovery.retry():
            recovery.logger.warning("%s pgid=%s: unreadable worker identity", recovery.label, pgid)
            yield None
            return
        candidates = unreadable


def process_group_identity_status(
    pgid: int,
    expected_identity: PersistedProcessIdentity,
    logger: logging.Logger,
    label: str,
    *,
    recovery: _RecoveryReads | None = None,
) -> str:
    """Return match, foreign, home_unknown, mismatch, or unknown for a persisted group.

    A marker with an unreadable home still proves activity, not authority to signal.
    """
    if (
        os.name == "nt"
        or not isinstance(pgid, int)
        or isinstance(pgid, bool)
        or pgid <= 0
        or not isinstance(expected_identity, PersistedProcessIdentity)
    ):
        return "unknown"
    saw_marker = False
    saw_unverified_member = False
    nonmatching_member = None
    try:
        for live_identity in _group_identities(pgid, recovery):
            if live_identity is not None and _marker_matches(expected_identity, live_identity):
                if not live_identity.home_readable:
                    return "home_unknown"
                if recovery and live_identity.other_home:
                    recovery.mismatch(live_identity)
                return "foreign" if live_identity.other_home else "match"
            if recovery and live_identity is not None:
                # An unmarked command alongside its anchor is normal. Report
                # a mismatch only if no member can vouch for the group.
                nonmatching_member = live_identity
            if (
                live_identity is None
                or live_identity.create_time < expected_identity.create_time
                or live_identity.worker_fingerprint is None
            ):
                saw_unverified_member = True
                continue
            saw_marker = True
    except Exception:
        logger.debug(
            "Failed to enumerate %s process group pgid=%s",
            label,
            pgid,
            exc_info=True,
        )
    if recovery and nonmatching_member is not None:
        recovery.mismatch(nonmatching_member)
    return "mismatch" if saw_marker and not saw_unverified_member else "unknown"


def _wait_for_process_group_exit(
    pgid: int,
    logger: logging.Logger,
    label: str,
    *,
    timeout: float,
) -> bool:
    deadline = time.monotonic() + max(0.0, timeout)
    while _process_group_exists(pgid, logger, label):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(0.1, remaining))
    return True


def terminate_process_group_by_pgid(
    pgid: int,
    logger: logging.Logger,
    label: str,
    *,
    expected_identity: PersistedProcessIdentity,
    terminate_timeout: float = DEFAULT_PROCESS_TERMINATE_TIMEOUT_SECONDS,
    recovery: _RecoveryReads | None = None,
) -> bool:
    """Terminate a persisted isolated group after its original leader exited."""
    if not isinstance(pgid, int) or isinstance(pgid, bool) or pgid <= 0:
        return False
    if os.name == "nt":
        return False
    try:
        own_pgid = os.getpgrp()
    except Exception:
        logger.debug("Failed to inspect the service process group before recovering %s", label, exc_info=True)
        return False
    if pgid == own_pgid:
        logger.error(
            "Refusing to terminate %s process group because pgid=%s matches the avibe service",
            label,
            pgid,
        )
        return False
    if not _process_group_exists(pgid, logger, label):
        return True
    recovery = recovery or _RecoveryReads(logger, label, expected_identity)
    if not _safe_signal_known_process_group(
        pgid,
        expected_identity.pid,
        signal.SIGTERM,
        logger,
        label,
        expected_identity=expected_identity,
        recovery=recovery,
        require_leader=False,
    ):
        return False
    if _wait_for_process_group_exit(pgid, logger, label, timeout=terminate_timeout):
        return True

    logger.warning("Escalating termination of %s process group pgid=%s", label, pgid)
    if not _safe_signal_known_process_group(
        pgid,
        expected_identity.pid,
        KILL_SIGNAL,
        logger,
        label,
        expected_identity=expected_identity,
        recovery=recovery,
        require_leader=False,
    ):
        return False
    if _wait_for_process_group_exit(pgid, logger, label, timeout=terminate_timeout):
        return True
    logger.error("%s process group pgid=%s survived forced termination", label, pgid)
    return False


def _windows_process_tree(process: psutil.Process) -> list[psutil.Process]:
    try:
        children = process.children(recursive=True)
    except psutil.NoSuchProcess:
        return []
    except psutil.Error:
        children = []
    return children + [process]


def _in_foreground_job() -> bool:
    # Foreground membership is a job-control policy, not proof of who sent
    # SIGINT. All standard streams may be redirected, so use /dev/tty.
    try:
        fd = os.open("/dev/tty", os.O_RDONLY | os.O_NOCTTY | os.O_NONBLOCK)
        try:
            return os.tcgetpgrp(fd) == os.getpgrp()
        finally:
            os.close(fd)
    except OSError:
        return False


def interrupt_foreground_process(
    process: subprocess.Popen, sig: int, *, terminate_requested: Callable[[], bool],
) -> None:
    """Stop only this child's tree, never the caller's (possibly shared) job.

    Keep psutil's PID/birth handles across reparenting. Don't look up the
    descendants by environment: they may be the recipients of a secret.
    The caller holds the Popen and does not wait concurrently.
    """
    def _refresh_descendants(deadline: float) -> list[psutil.Process]:
        # Keep PID/birth handles even after reparenting. Never resolve a
        # reaped root by its bare PID again.
        parents = list(descendants)
        if process.poll() is None:
            try:
                parents.insert(0, psutil.Process(process.pid))
            except (psutil.Error, OSError):
                pass
        targets = set(descendants)
        for parent in parents:
            if time.monotonic() >= deadline:
                break
            try:
                targets.update(parent.children(recursive=True))
            except (psutil.Error, OSError):
                pass
        return list(targets)

    if process.poll() is not None:
        return
    started = time.monotonic()
    try:
        descendants = psutil.Process(process.pid).children(recursive=True)
    except (psutil.Error, OSError):
        descendants = []
    if os.name != "nt" and sig == signal.SIGINT and _in_foreground_job():
        # Treat every foreground INT as terminal-owned: Python's handler
        # cannot tell a PID-directed INT from Ctrl-C. Never risk a second
        # interrupt. Supervisors use TERM, including during this wait.
        if process.stdin is not None and not process.stdin.closed:
            # Stop a pending write without flushing buffered input into an
            # interrupted command. The other end must see EOF before wait.
            try:
                getattr(process.stdin, "raw", process.stdin).close()
            except OSError:
                pass
        while not terminate_requested():
            try:
                process.wait(timeout=0.1)
            except subprocess.TimeoutExpired:
                continue
            _, descendants = psutil.wait_procs(descendants, timeout=0.1)
            if not descendants:
                return
        sig = signal.SIGTERM
        started = time.monotonic()
        # Capture children born during the wait before TERM can orphan them.
        descendants = _refresh_descendants(started + 0.5)
    if os.name != "nt":
        for child in descendants:
            try:
                child.send_signal(sig)
            except (psutil.Error, OSError):
                pass
    # On Windows the root was launched with CREATE_NEW_PROCESS_GROUP.
    # Windowless children have no console; still force them down below.
    grace_end = started + 0.75
    try:
        process.send_signal(signal.CTRL_BREAK_EVENT if os.name == "nt" else sig)
    except OSError:
        grace_end = started

    # Popen alone reaps the direct child. Its exit does not prove that the
    # command (or a grandchild ignoring termination) has exited.
    for force, end in ((False, grace_end), (True, started + 2.0)):
        if force:
            descendants = _refresh_descendants(started + 1.5)
            for child in descendants:
                try:
                    child.kill()
                except (psutil.Error, OSError):
                    pass
            try:
                process.kill()
            except OSError:
                pass
        try:
            process.wait(timeout=max(0.0, end - time.monotonic()))
        except (OSError, subprocess.TimeoutExpired):
            pass
        try:
            _, descendants = psutil.wait_procs(descendants, timeout=max(0.0, end - time.monotonic()))
        except (psutil.Error, OSError):
            # An unconfirmed exit must not skip escalation or caller teardown.
            pass
        if not descendants and process.returncode is not None:
            return


def _terminate_windows_process_tree(
    logger: logging.Logger,
    label: str,
    *,
    expected_identity: PersistedProcessIdentity,
    terminate_timeout: float,
    recovery: _RecoveryReads,
) -> bool:
    try:
        process, live_identity = recovery.open(expected_identity.pid)
    except (psutil.NoSuchProcess, ProcessLookupError):
        return True
    except (psutil.Error, OSError, ValueError):
        logger.debug("Failed to revalidate Windows supervisor for %s", label, exc_info=True)
        return False
    if process_identity_recycled(expected_identity, live_identity):
        return True
    if not process_identity_matches(expected_identity, live_identity):
        recovery.mismatch(live_identity)
        return False

    victims = _windows_process_tree(process)
    control_signal = getattr(signal, "CTRL_BREAK_EVENT", None)
    if control_signal is not None:
        try:
            process.send_signal(control_signal)
        except psutil.NoSuchProcess:
            # The captured descendants can still be alive after their leader exits.
            pass
        except (psutil.Error, OSError):
            # Windowless desktop children do not share a console with this
            # process. A failed console signal does not revoke the verified
            # identity: continue to the bounded, PID-reuse-safe psutil cleanup.
            logger.debug("Could not send a console signal to %s; checking its process tree", label, exc_info=True)

    _gone, alive = psutil.wait_procs(victims, timeout=terminate_timeout)
    if not alive:
        return True

    logger.warning("Escalating termination of %s after graceful timeout", label)
    for victim in reversed(alive):
        try:
            victim.terminate()
        except psutil.NoSuchProcess:
            continue
        except psutil.Error:
            logger.debug("Failed to terminate %s descendant pid=%s", label, victim.pid, exc_info=True)
    _gone, alive = psutil.wait_procs(alive, timeout=terminate_timeout)
    for victim in alive:
        try:
            victim.kill()
        except psutil.NoSuchProcess:
            continue
        except psutil.Error:
            logger.debug("Failed to kill %s descendant pid=%s", label, victim.pid, exc_info=True)
    _gone, alive = psutil.wait_procs(alive, timeout=terminate_timeout)
    if alive:
        logger.error("%s process tree survived forced termination", label)
        return False
    return True


def terminate_process_tree_by_pid(
    pid: int,
    logger: logging.Logger,
    label: str,
    *,
    expected_identity: PersistedProcessIdentity,
    terminate_timeout: float = DEFAULT_PROCESS_TERMINATE_TIMEOUT_SECONDS,
    recovery: _RecoveryReads | None = None,
) -> bool:
    """Terminate an isolated process tree identified only by its root PID.

    This is intended for recovering persisted children after their original
    ``asyncio.subprocess.Process`` handle has been lost. Unlike
    :func:`signal_process_tree`, it never falls back to a direct signal when a
    POSIX target is in the service's own process group or its group cannot be
    verified.
    """
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    if pid == os.getpid():
        logger.error("Refusing to terminate %s because pid=%s is the current process", label, pid)
        return False
    if not isinstance(expected_identity, PersistedProcessIdentity) or expected_identity.pid != pid:
        logger.error("Refusing to terminate %s pid=%s without a matching inspected identity", label, pid)
        return False

    recovery = recovery or _RecoveryReads(logger, label, expected_identity)
    try:
        process, live_identity = recovery.open(pid)
    except (ProcessLookupError, psutil.NoSuchProcess):
        # A leader can exit during the retry and leave the group behind.
        return not process_group_exists(pid, logger, label)
    except (psutil.Error, OSError, ValueError):
        logger.debug("Failed to inspect %s pid=%s before termination", label, pid, exc_info=True)
        return False
    if process_identity_recycled(expected_identity, live_identity):
        recovery.mismatch(live_identity)
        return True
    if not process_identity_matches(expected_identity, live_identity):
        recovery.mismatch(live_identity)
        return False

    if os.name == "nt":
        return _terminate_windows_process_tree(
            logger,
            label,
            expected_identity=expected_identity,
            terminate_timeout=terminate_timeout,
            recovery=recovery,
        )

    try:
        pgid = os.getpgid(pid)
    except ProcessLookupError:
        return not process_group_exists(pid, logger, label)
    except Exception:
        logger.debug("Failed to inspect %s process group pid=%s", label, pid, exc_info=True)
        return False
    if pgid != pid:
        logger.error(
            "Refusing to terminate %s pid=%s because its pgid=%s does not identify an isolated worker group",
            label,
            pid,
            pgid,
        )
        return False

    if not _safe_signal_known_process_group(
        pgid,
        pid,
        signal.SIGTERM,
        logger,
        label,
        expected_identity=expected_identity,
        recovery=recovery,
        require_leader=True,
    ):
        return False
    if _wait_for_process_group_exit(pgid, logger, label, timeout=terminate_timeout):
        return True

    logger.warning("Escalating termination of %s process group pgid=%s", label, pgid)
    if not _safe_signal_known_process_group(
        pgid,
        pid,
        KILL_SIGNAL,
        logger,
        label,
        expected_identity=expected_identity,
        recovery=recovery,
        require_leader=True,
    ):
        return False
    if _wait_for_process_group_exit(pgid, logger, label, timeout=terminate_timeout):
        return True
    logger.error("%s process group pgid=%s survived forced termination", label, pgid)
    return False


def orphaned_process_tree_presence(
    logger: logging.Logger,
    label: str,
    *,
    expected_identity: PersistedProcessIdentity,
) -> ProcessTreePresence:
    """Answer whether a recorded tree is still out there, WITHOUT signalling it.

    The read-only twin of ``reap_orphaned_process_tree``, asking the same question
    along the same two paths -- the leader by identity, then the group it leads -- for
    a caller with the opposite intent. The reap wants to stop a survivor; this wants
    to know whether starting a *second* copy of that work would collide with one, and
    a probe that killed the first copy to answer would be no answer at all.

    The three verdicts are not two. ``present`` and ``unknown`` both forbid a second
    copy, but for different reasons and with different remedies -- one is a running
    process, the other is a pass that could not look -- and only ``gone`` is proof
    that the recorded tree has stopped, which is what lets a caller both proceed and
    retire the record. On Windows there is no process group to consult: an
    occupied pid with an unreadable marker is uncertain unless reuse is proved.
    """

    if not isinstance(expected_identity, PersistedProcessIdentity):
        # Nothing trustworthy was recorded, so there is no tree this can vouch for.
        return "gone"
    pid = expected_identity.pid
    liveness = probe_process_liveness(pid, expected_identity=expected_identity)
    if liveness == "foreign":
        return "gone"
    if liveness == "unknown":
        return "unknown"
    if liveness == "alive":
        live_identity = inspect_process_identity(pid)
        if live_identity is not None and not live_identity.marker_readable:
            # An isolated group's number cannot be reissued as a pid while
            # the old group survives. A new occupant proves the tree is gone.
            return "gone" if process_identity_recycled(expected_identity, live_identity) else "unknown"
        if live_identity is None or not live_identity.home_readable:
            # Occupied, but unreadable: cannot show it is ours, cannot show it is not.
            return "unknown"
        if process_identity_matches(expected_identity, live_identity):
            return "present"
        # A stranger holds the recycled number. Our leader has exited -- which, as the
        # reap's own comment says, only starts the question: the group may live on.

    if not process_group_exists(pid, logger, label):
        return "gone"
    status = process_group_identity_status(pid, expected_identity, logger, label)
    if status == "match":
        return "present"
    if status in {"mismatch", "foreign"}:
        # This group belongs to another tree or another home.
        return "gone"
    return "unknown"


def reap_orphaned_process_tree(
    logger: logging.Logger,
    label: str,
    *,
    expected_identity: PersistedProcessIdentity,
    retry_reads: bool = True,
) -> ProcessReapOutcome:
    """Kill whatever is left of a managed tree whose owner died, by identity.

    Recovery asks one question -- "may I stop tracking this process now?" -- and it
    has four answers. ``foreign`` (a copy), ``gone`` and ``reaped`` retire the durable record
    that names the tree; ``unconfirmed`` must keep it, because the record is
    typically the only place the identity is written and discarding it makes the
    survivor unfindable by every later pass, not just this one.

    THE LEADER IS NOT THE TREE. A supervisor spawned with ``start_new_session``
    leads the group ``pgid == pid``, and on POSIX that group outlives it: if the
    supervisor is killed (an OOM kill, a crash in its own code) while the backup or
    migration under it keeps running, the pid is free while the work continues in a
    group nothing else names. So an empty pid only starts the question -- the group
    is checked next, and only a group with no members, or one whose members carry
    another tree's marker, means our tree is really gone.

    Identity throughout, never a bare pid or pgid: ``terminate_process_tree_by_pid``
    re-reads the leader's start time and ``AVIBE_PROCESS_IDENTITY`` marker, and
    ``terminate_process_group_by_pgid`` requires a surviving member to carry that
    marker, so a recycled number cannot make this signal a stranger's process.
    """

    if not isinstance(expected_identity, PersistedProcessIdentity):
        return "gone"
    pid = expected_identity.pid
    recovery = _RecoveryReads(logger, label, expected_identity, retry_reads=retry_reads)
    try:
        _, live = recovery.open(pid)
    except (psutil.NoSuchProcess, ProcessLookupError):
        pass  # Check the surviving group below.
    except (psutil.Error, OSError, ValueError):
        return "unconfirmed"
    else:
        if not process_identity_matches(expected_identity, live):
            recovery.mismatch(live)
            if process_identity_is_foreign(expected_identity, live):
                return "foreign"
            return "reaped" if process_identity_recycled(expected_identity, live) else "unconfirmed"
        try:
            if terminate_process_tree_by_pid(
                pid,
                logger,
                label,
                expected_identity=expected_identity,
                recovery=recovery,
            ):
                return "reaped"
        except Exception:
            logger.exception("Unexpected error terminating %s pid=%s", label, pid)
        if probe_process_liveness(pid) != "gone":
            return "unconfirmed"
        # The leader went away without confirming; its children may not have.

    if not process_group_exists(pid, logger, label):
        return "gone"
    status = process_group_identity_status(pid, expected_identity, logger, label, recovery=recovery)
    if status == "foreign":
        return "foreign"
    if status == "mismatch":
        # Members, but every one of them carries some other tree's marker: this pgid
        # was recycled and ours has exited.
        return "gone"
    if status != "match":
        logger.warning(
            "Could not verify what still occupies %s process group pgid=%s; leaving it "
            "tracked for a later pass",
            label,
            pid,
        )
        return "unconfirmed"
    logger.warning(
        "Reaping %s process group pgid=%s after its leader exited",
        label,
        pid,
    )
    try:
        if terminate_process_group_by_pgid(
            pid,
            logger,
            label,
            expected_identity=expected_identity,
            recovery=recovery,
        ):
            return "reaped"
    except Exception:
        logger.exception("Unexpected error terminating %s process group pgid=%s", label, pid)
    return "unconfirmed"


def processes_carrying_marker(
    worker_fingerprint: str,
    *,
    marker_env: str = PROCESS_IDENTITY_ENV,
    local_only: bool = False,
    unreadable_may_match: Callable[[psutil.Process], bool] | None = None,
) -> list[psutil.Process]:
    """This user's live, inspectable processes whose ``marker_env`` hashes to ``worker_fingerprint``.

    Best effort by design. The marked tree is a same-user, non-setuid process
    this service spawned, so its ownership and environment are readable; a process
    whose ownership or environment cannot be read (another user's, a setuid
    ``login``, a non-dumpable Linux daemon) is not one of ours and is skipped. No
    birth-time heuristic is applied: create_time can drift, the marker cannot.
    Destructive sweeps pass ``local_only``; restoration probes must still see
    a matching process in another home.
    """

    own_pid = os.getpid()
    own_uid = os.getuid() if hasattr(os, "getuid") else None
    own_user = None if own_uid is not None else psutil.Process(own_pid).username()
    found: list[psutil.Process] = []
    unknown = False
    # The cached iteration skips, once, a pid psutil has flagged as reused, so
    # a rescan could miss that pid's new holder. Each scan starts fresh.
    psutil.process_iter.cache_clear()
    # psutil rejects an attribute its platform lacks, and Windows has no uids.
    for process in psutil.process_iter(["uids"] if own_uid is not None else ["username"]):
        if process.pid == own_pid:
            continue
        if own_uid is not None:
            uids = process.info.get("uids")
            if uids is None:
                if unreadable_may_match is None:
                    continue
            elif {uids.real, uids.effective, uids.saved} != {own_uid}:
                continue
        else:
            user = process.info.get("username")
            if user != own_user and (user is not None or unreadable_may_match is None):
                continue
        try:
            env = process.environ()
            marker = env.get(marker_env)
        except (psutil.NoSuchProcess, ProcessLookupError):
            continue
        except (psutil.Error, OSError):
            # A process that the caller can independently exclude is not an
            # obstacle to settling its witness. Unknown remains distinct from gone.
            if unreadable_may_match is not None and unreadable_may_match(process):
                unknown = True
            continue
        try:
            fingerprint = fingerprint_process_marker(marker) if isinstance(marker, str) and marker else None
        except UnicodeError:
            continue
        if fingerprint is not None and hmac.compare_digest(fingerprint, worker_fingerprint):
            if local_only:
                other_home = process_belongs_to_another_home(env)
                if other_home is None:
                    unknown = True  # Keep the receipt; absence was not proved.
                    continue
                if other_home:
                    continue
            found.append(process)
    if unknown:
        raise PermissionError("process marker absence is unconfirmed")
    return found


def reap_marked_processes(
    logger: logging.Logger,
    label: str,
    *,
    worker_fingerprint: str,
    terminate_timeout: float = DEFAULT_PROCESS_TERMINATE_TIMEOUT_SECONDS,
    on_error: Callable[[BaseException], None] | None = None,
) -> ProcessReapOutcome:
    """Stop every process that inherited a managed tree's marker, wherever it is.

    Needs no pid: this finds a tree whose owner died before recording one, and
    members that left the leader's process group. Each victim is signalled through
    its retained ``psutil.Process``, which refuses a pid reused since the scan.
    ``unconfirmed`` only when a found process could not be confirmed stopped.
    """

    if not is_valid_worker_fingerprint(worker_fingerprint):
        return "gone"
    try:
        victims = processes_carrying_marker(worker_fingerprint, local_only=True)
        if not victims:
            return "gone"
        logger.warning("Reaping %d %s process(es) found by their identity marker", len(victims), label)
        for victim in victims:
            try:
                victim.terminate()
            except psutil.NoSuchProcess:
                continue
        _gone, alive = psutil.wait_procs(victims, timeout=terminate_timeout)
        for victim in alive:
            try:
                victim.kill()
            except psutil.NoSuchProcess:
                continue
        _gone, alive = psutil.wait_procs(alive, timeout=terminate_timeout)
        if not alive and not processes_carrying_marker(worker_fingerprint, local_only=True):
            return "reaped"
    except Exception as exc:
        if on_error is not None:
            on_error(exc)
        logger.warning("Could not confirm every %s process carrying its marker exited", label, exc_info=True)
    return "unconfirmed"


async def terminate_process_tree(
    process: Any,
    logger: logging.Logger,
    label: str,
    *,
    terminate_timeout: float = DEFAULT_PROCESS_TERMINATE_TIMEOUT_SECONDS,
) -> None:
    """Terminate a managed subprocess without signaling the service group."""
    import asyncio

    if getattr(process, "returncode", None) is not None:
        return

    signal_process_tree(process, signal.SIGTERM, logger, label)
    try:
        await asyncio.wait_for(process.wait(), timeout=terminate_timeout)
        return
    except asyncio.TimeoutError:
        pass

    signal_process_tree(process, KILL_SIGNAL, logger, label)
    try:
        await process.wait()
    except ProcessLookupError:
        return


async def terminate_and_communicate(
    process: Any,
    logger: logging.Logger,
    label: str,
    *,
    terminate_timeout: float = DEFAULT_PROCESS_TERMINATE_TIMEOUT_SECONDS,
) -> tuple[bytes, bytes]:
    """Terminate a process tree and drain stdout/stderr."""
    import asyncio

    if getattr(process, "returncode", None) is None:
        signal_process_tree(process, signal.SIGTERM, logger, label)
    try:
        return await asyncio.wait_for(process.communicate(), timeout=terminate_timeout)
    except asyncio.TimeoutError:
        signal_process_tree(process, KILL_SIGNAL, logger, label)
        return await process.communicate()
