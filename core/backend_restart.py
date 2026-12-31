"""Backend runtime application, maintenance windows, and native credential cutovers."""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os
import re
import stat
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from typing import Any, TypeVar

from core.private_fs import take_back
from modules.agents.catalog import NATIVE_CLI_BACKENDS

logger = logging.getLogger(__name__)

_POLL_INTERVAL_SECONDS = 0.1
# After an interruption only teardown remains: native processes exiting and
# requests to a stopped runtime failing. By then the user's work is already
# interrupted, so the switch waits for that teardown rather than refusing
# beside it. This is a fault threshold, not a proof over every runtime: a
# healthy teardown takes seconds even on slow storage, and one still running
# past it keeps the switch's exclusions until it settles, so the refusal is
# accurate and a retry afterwards proceeds. It stays well inside the 300 s
# Model Hub RPC timeout the Web UI waits under.
_INTERRUPT_SETTLE_SECONDS = 120.0
# A withdrawn listing has only its CLI left to end, which the probes bound to about five seconds.
_LISTING_ENDS_WITHIN_SECONDS = 10.0
_NATIVE_BACKENDS = frozenset(NATIVE_CLI_BACKENDS)
_T = TypeVar("_T")


class NativeMigrationBlockedError(RuntimeError):
    """Credential-free refusal before native credential ownership can change."""

    def __init__(self, reason: str, backends: tuple[str, ...], *, pids: tuple[int, ...] = ()) -> None:
        super().__init__(reason)
        self.reason = reason
        self.backends = backends
        self.pids = pids


def pending_native_backends(directory: Path) -> set[str]:
    """Read only the pending transaction envelope; corrupt state blocks all."""
    try:
        data = json.loads((directory / "current.json").read_text())
    except FileNotFoundError:
        return set()
    except (OSError, ValueError):
        return set(_NATIVE_BACKENDS)
    if (
        not isinstance(data, dict)
        or type(data.get("version")) is not int
        or data.get("version") != 1
        or not isinstance(data.get("phase"), str)
        or data.get("phase") not in {
        "prepared", "withdrawn", "exposed", "reverting",
        }
    ):
        return set(_NATIVE_BACKENDS)
    blocked = data.get("backends")
    if not isinstance(blocked, list) or not blocked or any(
        not isinstance(name, str) or name not in _NATIVE_BACKENDS for name in blocked
    ):
        return set(_NATIVE_BACKENDS)
    return set(blocked)


class NativeLeasePathError(OSError):
    def __init__(self, path: Path) -> None:
        self.path = path
        super().__init__(f"Unsafe native lease path: {path}")


def _open_native_lock(path: Path):
    try:
        flags = getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        if os.name == "nt" and path.is_symlink():
            raise NativeLeasePathError(path)
        try:
            fd = os.open(path, os.O_CREAT | os.O_RDWR | flags, 0o600)
            mode = "a+b"
        except PermissionError:
            if os.name != "posix":
                raise
            # A read-only copy can still be secured and flocked by its owner.
            fd = os.open(path, os.O_RDONLY | flags)
            mode = "rb"
        try:
            if os.name == "posix":
                take_back(path, fd=fd)
            else:
                # Windows synthesizes 0666, not a POSIX permission mask.
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise NativeLeasePathError(path)
            return os.fdopen(fd, mode)
        except BaseException:
            os.close(fd)
            raise
    except OSError as exc:
        raise NativeLeasePathError(path) from exc


class NativeCredentialLease:
    """Non-reentrant, cross-process ownership of backend-native credentials.

    Every acquire opens a separate file description (not a thread-reentrant
    MigrationFileLock). Never unlink these files: waiters must share one inode.
    An explicit lease may be passed to nested owned operations across threads.

    A ``listing`` only asks a CLI for its models, so whoever needs the credential
    goes first. Its lease is marked for as long as it is held. ``claim`` leaves a
    request beside that mark, which ends the listing in whichever process it runs
    and lets none start, and takes the lease once the listing's CLI has ended.
    """

    def __init__(
        self, backends: tuple[str, ...], *, state_dir: Path | None = None, listing: bool = False,
    ) -> None:
        from config.paths import get_state_dir

        if not backends or any(name not in _NATIVE_BACKENDS for name in backends):
            raise ValueError("Unsupported native credential backend")
        self.backends = tuple(sorted(set(backends)))
        self.directory = (state_dir if state_dir is not None else get_state_dir()) / "native-takeover"
        self._handles: list[Any] = []
        self._listing = listing
        self._marked: list[str] = []

    def acquire(self, *, recovery: bool = False) -> NativeCredentialLease:
        from storage.lock import _try_lock

        if self._handles:
            raise RuntimeError("Native credential lease is not reentrant")
        try:
            try:
                self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
                info = self.directory.lstat()
            except OSError as exc:
                raise NativeLeasePathError(self.directory) from exc
            if not stat.S_ISDIR(info.st_mode) or (hasattr(os, "getuid") and info.st_uid != os.getuid()):
                raise NativeLeasePathError(self.directory)
            for backend in self.backends:
                handle = _open_native_lock(self.directory / f"{backend}.lock")
                self._handles.append(handle)
                if not _try_lock(handle):
                    raise NativeMigrationBlockedError("native_auth_in_progress", (backend,))
            if not recovery:
                if pending_native_backends(self.directory).intersection(self.backends):
                    raise NativeMigrationBlockedError("migration_recovery_pending", self.backends)
            for backend in self.backends:
                if self._listing:
                    if self._claimed(backend):
                        raise NativeMigrationBlockedError("native_auth_in_progress", (backend,))
                    self._listing_mark(backend).touch(mode=0o600)
                    self._marked.append(backend)
                else:
                    self._listing_mark(backend).unlink(missing_ok=True)
            return self
        except BaseException:
            self.release()
            raise

    def _listing_mark(self, backend: str) -> Path:
        return self.directory / f"{backend}.listing"

    def _claim_mark(self, backend: str) -> Path:
        return self.directory / f"{backend}.claim"

    def _claimed(self, backend: str) -> bool:
        try:
            # Claimants renew it while they wait, and nobody removes it: it stops counting by itself.
            return abs(time.time() - self._claim_mark(backend).stat().st_mtime) < 2
        except OSError:
            return False

    def held_by_listing(self) -> bool:
        return any(self._listing_mark(backend).exists() for backend in self.backends)

    def _claims(self, recovery: bool) -> Iterator[None]:
        """Yield between attempts, so that each kind of caller waits in its own way."""

        started = time.monotonic()
        refused_since: float | None = None
        while True:
            try:
                self.acquire(recovery=recovery)
                return
            except NativeMigrationBlockedError as error:
                if error.reason != "native_auth_in_progress":
                    raise
                now = time.monotonic()
                if all(self._listing_mark(backend).exists() for backend in error.backends):
                    self._renew_claim(error.backends)
                    refused_since = None
                    if now - started >= _LISTING_ENDS_WITHIN_SECONDS:
                        raise
                else:
                    # A listing marks its lease just after taking it and just before giving it back.
                    refused_since = now if refused_since is None else refused_since
                    if now - refused_since >= 0.1:
                        raise
            yield

    def claim_blocking(self) -> NativeCredentialLease:
        for _ in self._claims(False):
            time.sleep(0.05)
        return self

    def _renew_claim(self, backends: tuple[str, ...]) -> None:
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        for backend in backends:
            self._claim_mark(backend).touch(mode=0o600)

    @asynccontextmanager
    async def reserved(self) -> AsyncIterator[None]:
        """End a listing and let none start, for an owner that takes the lease itself further on.

        Refuses if the listing's CLI does not end in time, so that the owner never waits for it later. Who else holds
        the lease is the owner's to judge.
        """

        async def renew() -> None:
            while True:
                await asyncio.sleep(0.5)
                self._renew_claim(self.backends)

        self._renew_claim(self.backends)
        renewing = asyncio.create_task(renew())
        try:
            try:
                await self.claim(recovery=True)
                self.release()
            except NativeMigrationBlockedError:
                if self.held_by_listing():
                    raise
            yield
        finally:
            renewing.cancel()

    async def claim(self, *, recovery: bool = False) -> NativeCredentialLease:
        for _ in self._claims(recovery):
            await asyncio.sleep(0.05)
        return self

    async def run_listing(self, backend: str, listing: Awaitable[_T]) -> _T | None:
        """Run ``listing`` until it ends, or end it when someone claims the credential: then ``None``."""

        self.assert_owned(backend)
        task = asyncio.ensure_future(listing)
        try:
            while not task.done() and not self._claimed(backend):
                await asyncio.wait({task}, timeout=0.1)
        finally:
            if not task.done():
                task.cancel()
                # The credential is the CLI's until it has ended, whoever stops waiting for it meanwhile.
                await finish_native_operation(asyncio.wait({task}))
        return None if task.cancelled() else task.result()

    def assert_owned(self, backend: str) -> None:
        if backend not in self.backends or len(self._handles) != len(self.backends):
            raise RuntimeError("Native credential operation has no ownership")

    def assert_auth_custody(
        self, backend: str, *, source_id: str | None = None, new_source: bool = False
    ) -> None:
        """Authorize a native writer from durable routing, while holding its lease.

        Runtime enablement is not credential ownership. A Hub backend may
        maintain only the explicitly bound, retained native subscription, or
        create that subscription under a new Source id while the vendor's single
        native slot is empty; generic Settings/IM login and API-key writes must
        use Hub instead. Read without load-time migration writes: this is an
        admission check.
        """
        self.assert_owned(backend)
        self.assert_custody(backend, source_id=source_id, new_source=new_source)

    def assert_custody(
        self, backend: str, *, source_id: str | None = None, new_source: bool = False
    ) -> None:
        """The same answer for a reader that finds the lease with a listing."""
        from config.v2_config import AGENT_CREDENTIAL_SECTIONS, V2Config, config_recovery_refusal

        try:
            config = V2Config.load(persist_migrations=False)
        except FileNotFoundError:
            config = V2Config.default()
        except (OSError, TypeError, ValueError):
            raise NativeMigrationBlockedError("config_recovery", (backend,)) from None
        # Custody reads ``model_hub``; native writers also act on the backend's
        # Agent settings. Recovery elsewhere leaves both trustworthy.
        if config_recovery_refusal(config, *AGENT_CREDENTIAL_SECTIONS) is not None:
            raise NativeMigrationBlockedError("config_recovery", (backend,))
        hub = config.model_hub
        if backend not in hub.agents or hub.agents[backend].mode == "direct":
            return
        vendor = {"claude": "anthropic", "codex": "openai"}.get(backend)
        if source_id is not None and vendor is not None:
            native = [
                source for source in hub.sources
                if source.vendor == vendor
                and source.kind == "subscription"
                and source.supply_channel == "native_cli"
            ]
            if any(source.id == source_id for source in native):
                return
            if new_source and not native and all(source.id != source_id for source in hub.sources):
                return
        raise NativeMigrationBlockedError("native_auth_hub_owned", (backend,))

    def release(self) -> None:
        while self._marked:
            self._listing_mark(self._marked.pop()).unlink(missing_ok=True)
        # Closing the descriptor releases the OS lock, including on Windows.
        while self._handles:
            self._handles.pop().close()

    def __enter__(self) -> NativeCredentialLease:
        return self.acquire()

    def __exit__(self, *_: Any) -> None:
        self.release()


async def finish_native_operation(awaitable: Awaitable[Any]) -> Any:
    """Keep ownership until a started operation settles, even on cancellation.

    In particular, cancelling asyncio.to_thread does not stop its writer.
    """
    task = asyncio.ensure_future(awaitable)
    cancelled = False
    while True:
        try:
            result = await asyncio.shield(task)
            break
        except asyncio.CancelledError:
            if task.cancelled():
                raise
            cancelled = True
            continue
        except BaseException:
            # shield retrieved the worker exception; do not leave a writer.
            raise
    if cancelled:
        raise asyncio.CancelledError
    return result


def _native_executable_backend(executable: str, binaries: Mapping[str, str]) -> str | None:
    name = executable.replace("\\", "/").rsplit("/", 1)[-1].lower()
    for backend, binary in binaries.items():
        if executable == binary or name in {backend, f"{backend}.exe"}:
            return backend
        normalized = executable.replace("\\", "/").lower()
        if backend == "claude" and normalized.endswith("/@anthropic-ai/claude-code/cli.js"):
            return backend
        if backend == "codex" and normalized.endswith("/@openai/codex/bin/codex.js"):
            return backend
        if backend == "opencode" and normalized.endswith("/opencode-ai/bin/opencode"):
            return backend
    return None


def _launcher_family(executable: str) -> str | None:
    """Name the interpreter family that could run a native CLI as its script."""
    name = executable.replace("\\", "/").rsplit("/", 1)[-1].lower().removesuffix(".exe")
    if re.fullmatch(r"(?:pythonw?|pypy)(?:\d+(?:\.\d+)*)?", name):
        return "python"
    if name.lstrip("-") in {"sh", "bash", "dash", "zsh", "ksh", "ash"}:
        return "shell"
    if name in {"node", "nodejs", "bun"}:
        return "javascript"
    return None


def _native_process_backend(command: list[str], binaries: Mapping[str, str]) -> str | None:
    """Match a direct executable or interpreter entrypoint, never script arguments."""
    if not command:
        return None
    direct = _native_executable_backend(command[0], binaries)
    if direct:
        return direct
    name = command[0].replace("\\", "/").rsplit("/", 1)[-1].lower().removesuffix(".exe")
    family = _launcher_family(command[0])
    if family == "python":
        values = {"--check-hash-based-pycs"}
        flags = set()
    elif family == "shell":
        values = {"--rcfile", "--init-file"}
        flags = {"--noprofile", "--norc", "--login", "--posix", "--restricted", "--verbose", "--debugger"}
    elif family == "javascript":
        values = {
            "--require", "--import", "--loader", "--experimental-loader", "--conditions",
            "--env-file", "--env-file-if-exists", "--title", "--icu-data-dir",
            "--openssl-config", "--diagnostic-dir", "--input-type", "--preload",
            "--cwd", "--config", "--watch-path",
        }
        flags = {
            "--inspect", "--inspect-brk", "--inspect-wait", "--trace-warnings",
            "--no-warnings", "--enable-source-maps", "--experimental-strip-types",
            "--watch", "--check", "--no-addons",
        }
    else:
        return None

    def unknown(index: int) -> None:
        # Unknown startup syntax cannot establish that a possible native script
        # is only data. Refuse this inventory rather than guess an idle backend.
        # This is reached only BEFORE an entrypoint or non-script mode is found.
        if any(_native_executable_backend(value, binaries) for value in command[index:]):
            raise NativeMigrationBlockedError("process_inventory_unavailable", tuple(sorted(binaries)))

    index = 1
    bun_run = False
    while index < len(command):
        value = command[index]
        if value == "--" or family == "shell" and value == "-":
            return _native_executable_backend(command[index + 1], binaries) if index + 1 < len(command) else None
        if value == "-" or value in {"--help", "--version"}:
            return None
        if name == "bun" and value == "run" and not bun_run:
            bun_run = True
            index += 1
            continue
        if not value.startswith("-") and not (family == "shell" and value.startswith("+")):
            return _native_executable_backend(value, binaries)
        option, separator, _ = value.partition("=")
        if family == "javascript" and (
            option in {"--eval", "--print"} or value.startswith(("-e", "-p")) or value in {"-h", "-v"}
        ):
            return None
        if option in values:
            index += 1 if separator else 2
            continue
        if option in flags:
            index += 1
            continue
        if value.startswith("--"):
            return unknown(index)
        short = value[1:]
        if family == "javascript":
            if short[:1] in {"r", "C"}:
                index += 2 if len(short) == 1 else 1
                continue
            return unknown(index)
        for position, flag in enumerate(short):
            if (
                family == "python" and flag in "cmhV?"
                or family == "shell" and value.startswith("-") and flag in "cs"
            ):
                return None  # Code/module/stdin is not a script path or prompt.
            if flag in ("WX" if family == "python" else "oO"):
                if position == len(short) - 1:
                    index += 1  # The next token is this option's operand.
                break
            if flag not in ("bBdEiIOPqRsStuUvVx" if family == "python" else "abefhiklmnprtuvxBCEHPT"):
                return unknown(index)
        index += 1
    return None


def native_cli_processes(binaries: Mapping[str, str]) -> tuple[int, ...]:
    """Read same-user process identities without reading environments or killing.

    After managed retirement any matching process is a blocker, including login,
    interactive CLIs and untracked descendants. An incomplete inventory is not
    evidence that the native credential has no remaining reader.
    """
    import psutil

    backends = tuple(sorted(binaries))
    uid = os.getuid() if hasattr(os, "getuid") else None
    owner_field = "uids" if uid is not None else "username"
    try:
        username = psutil.Process().username() if uid is None else None
        processes = psutil.process_iter(["pid", owner_field, "name", "cmdline", "status"])
        blockers: list[int] = []
        for process in processes:
            try:
                info = process.info
                if info.get("status") in {psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD}:
                    continue
                owner = info.get(owner_field)
                owner = getattr(owner, "real", None) if uid is not None else owner
                if owner is not None and owner != (uid if uid is not None else username):
                    continue
                command = info.get("cmdline")
                if not command:
                    # A known other executable is not a CLI match, whether its
                    # owner metadata or its command line is what cannot be read.
                    # The second is every same-user setuid program, such as the
                    # ``login`` behind each macOS Terminal window. A same-user
                    # process with no name, or a launcher that could be running
                    # the CLI as its script, is conservatively refused instead.
                    name = str(info.get("name") or "")
                    if _native_process_backend([name], binaries) is None and (
                        owner is None or (name and _launcher_family(name) is None)
                    ):
                        continue
                    raise NativeMigrationBlockedError("process_inventory_unavailable", backends)
                if _native_process_backend(command, binaries) is not None:
                    if owner is None:
                        raise NativeMigrationBlockedError("process_inventory_unavailable", backends)
                    blockers.append(int(info["pid"]))
            except psutil.NoSuchProcess:
                continue
            except (psutil.AccessDenied, KeyError, TypeError, ValueError):
                raise NativeMigrationBlockedError("process_inventory_unavailable", backends) from None
        return tuple(sorted(set(blockers)))
    except psutil.NoSuchProcess:
        raise NativeMigrationBlockedError("process_inventory_unavailable", backends) from None
    except (psutil.Error, OSError, ValueError):
        raise NativeMigrationBlockedError("process_inventory_unavailable", backends) from None


class BackendRestartCoordinator:
    """Serialize backend cutovers without stopping Avibe's service process.

    ``renew(backend, config_save)`` applies persisted runtime config without
    waiting for or interrupting work. ``refresh(backend, forced)`` tears a
    runtime down, and only a native credential cutover uses it.
    """

    def __init__(
        self,
        controller: Any,
        refresh: Callable[[str, bool], Awaitable[None]],
        *,
        renew: Callable[[str, bool], Awaitable[Any]],
        settle_timeout: float = _INTERRUPT_SETTLE_SECONDS,
        poll_interval: float = _POLL_INTERVAL_SECONDS,
        process_inventory: Callable[[Mapping[str, str]], tuple[int, ...]] = native_cli_processes,
    ) -> None:
        self.controller = controller
        self._refresh = refresh
        self._renew = renew
        # How long a cutover waits for the teardown of the work it interrupted.
        self._settle_timeout = max(0.0, settle_timeout)
        self._poll_interval = max(0.001, poll_interval)
        self._tasks: dict[str, asyncio.Task[Any]] = {}
        self.retiring_configured: set[Any] = set()
        self._request_locks: dict[str, asyncio.Lock] = {}
        self._outcomes: dict[str, dict[str, str]] = {}
        self._migration_backends: set[str] = set()
        self._handoffs: set[asyncio.Task[None]] = set()
        self._migration_auth_owners: dict[str, tuple[asyncio.Task, NativeCredentialLease]] = {}
        self._process_inventory = process_inventory

    def _blocked_backends(self) -> set[str]:
        service = getattr(self.controller, "model_hub_service", None)
        return set(getattr(service, "migration_blocked_backends", set())) | pending_native_backends(
            self._native_state_dir() / "native-takeover"
        )

    def _native_state_dir(self) -> Path:
        from config.paths import get_state_dir

        service = getattr(self.controller, "model_hub_service", None)
        event_path = getattr(getattr(service, "events", None), "path", None)
        return Path(event_path).parent if isinstance(event_path, (str, Path)) else get_state_dir()

    def restore_migration_blocks(self) -> None:
        """Apply recovered durable exclusions before any producer is admitted."""
        for backend in self._blocked_backends():
            self.controller.agent_service.begin_backend_drain(backend)
            self.controller.session_turns.begin_backend_drain(backend)

    @staticmethod
    def _migration_targets(backends: tuple[str, ...]) -> tuple[str, ...]:
        if not isinstance(backends, tuple) or any(backend not in _NATIVE_BACKENDS for backend in backends):
            raise ValueError("Unsupported native migration backend")
        return tuple(sorted(set(backends)))

    def assert_native_auth_available(self, backend: str) -> None:
        if backend in self._migration_backends or backend in self._blocked_backends():
            raise NativeMigrationBlockedError("migration_in_progress", (backend,))

    def _assert_no_native_login(self, targets: tuple[str, ...]) -> None:
        auth_service = getattr(self.controller, "agent_auth_service", None)
        flows = getattr(auth_service, "_flows_by_id", {})
        for backend in targets:
            if any(
                getattr(flow, "backend", None) == backend
                and getattr(flow, "state", "starting") not in {"success", "failed", "cancelled"}
                for flow in flows.values()
            ):
                raise NativeMigrationBlockedError("native_auth_in_progress", (backend,))

    def _native_binaries(self, targets: tuple[str, ...]) -> dict[str, str]:
        result: dict[str, str] = {}
        config = getattr(self.controller, "config", None)
        resolve = getattr(getattr(self.controller, "agent_auth_service", None), "_get_cli_binary", None)
        for backend in targets:
            if callable(resolve):
                # This existing owner handles raw/compat config and reloads a
                # configured path omitted by a disabled compatibility backend.
                result[backend] = str(resolve(backend, strict=True))
                continue
            backend_config = getattr(config, backend, None) or getattr(getattr(config, "agents", None), backend, None)
            result[backend] = str(
                getattr(backend_config, "binary", None)
                or getattr(backend_config, "cli_path", None)
                or backend
            )
        return result

    def reconcile_migration_auth(self, snapshot: dict[str, dict[str, Any]]) -> None:
        """Update retired consumers only for the task holding this migration guard."""
        try:
            task = asyncio.current_task()
        except RuntimeError:
            task = None
        owned = {
            backend: lease for backend, (owner, lease) in self._migration_auth_owners.items()
            if task is not None and owner is task
        }
        targets = tuple(sorted(owned))
        if not owned or any(backend not in owned for backend in snapshot):
            raise NativeMigrationBlockedError("native_reconciliation_unowned", targets)
        ready = getattr(self.controller.agent_service, "is_backend_ready", None)
        draining = getattr(self.controller.session_turns, "_draining_backends", ())
        for backend, lease in owned.items():
            lock = self._request_locks.get(backend)
            if (
                backend not in self._migration_backends
                or lock is None or not lock.locked()
                or not callable(ready) or ready(backend)
                or backend not in draining
            ):
                raise NativeMigrationBlockedError("native_reconciliation_unowned", targets)
            try:
                lease.assert_owned(backend)
            except RuntimeError:
                raise NativeMigrationBlockedError("native_reconciliation_unowned", targets) from None
        mirror = getattr(
            getattr(self.controller, "agent_auth_service", None),
            "reconcile_native_auth_snapshot", None,
        )
        if not callable(mirror):
            raise NativeMigrationBlockedError("native_reconciliation_unavailable", targets)
        mirror(snapshot)

    @asynccontextmanager
    async def migration_guard(
        self, backends: tuple[str, ...], *, external_processes: bool = True
    ) -> AsyncIterator[Callable[[], Awaitable[None]]]:
        """Yield an idle recheck under the same lease and closed admissions.

        Every caller applies an explicit user decision, so running work on a
        target backend is interrupted rather than awaited: its turns settle and
        its runtime is torn down before the strict retirement below.
        Call the recheck immediately before native withdrawal and CPA activation:
        external CLIs do not participate in Avibe's advisory ownership protocol.
        No external process is ever terminated by the check. Authentication
        reconciliation is synchronous and available only to this guard's task
        after retirement, while its existing lease and both gates remain owned.
        A mode-only switch passes ``external_processes=False``: it changes no
        native credential, so a CLI running outside Avibe is not a reader it
        has to exclude.
        """
        targets = self._migration_targets(backends)
        closed: list[str] = []
        restarts: dict[str, asyncio.Task[None]] = {}
        unretired: set[str] = set()
        async with AsyncExitStack() as locks:
            for backend in targets:
                await locks.enter_async_context(self._request_locks.setdefault(backend, asyncio.Lock()))
                restart = self._tasks.get(backend)
                if restart is not None and not restart.done():
                    # A backend still held as migrating under its lock is a
                    # teardown an earlier switch handed off: the work it
                    # interrupted is still stopping. Anything else is an
                    # ordinary restart, which may be draining live work.
                    reason = (
                        "migration_teardown_in_progress"
                        if backend in self._migration_backends
                        else "backend_restart_in_progress"
                    )
                    raise NativeMigrationBlockedError(reason, (backend,))
            self._assert_no_native_login(targets)
            lease = await NativeCredentialLease(targets, state_dir=self._native_state_dir()).claim(recovery=True)
            self._migration_backends.update(targets)
            try:
                for backend in targets:
                    self.controller.agent_service.begin_backend_drain(backend)
                    self.controller.session_turns.begin_backend_drain(backend)
                    closed.append(backend)
                for backend in targets:
                    await self.controller.agent_service.prepare_backend_restart(backend)
                # A forced restart owns the interruption and teardown, and it
                # reopens admission only after the teardown. The switch waits
                # for it up to the settle bound, and leaving early, by timeout
                # or cancellation, never cuts the teardown short.
                for backend in targets:
                    if await self._has_active_turns(backend):
                        restarts[backend] = self._start_restart(backend)
                loop = asyncio.get_running_loop()
                deadline = loop.time() + self._settle_timeout
                for backend in targets:
                    restart = restarts.get(backend)
                    if restart is not None:
                        await asyncio.wait({restart}, timeout=max(0.0, deadline - loop.time()))
                        if not restart.done():
                            raise NativeMigrationBlockedError("native_runtime_busy", (backend,))
                        if restart.cancelled() or restart.exception() is not None:
                            raise NativeMigrationBlockedError("native_retirement_failed", (backend,))
                    while await self._has_active_turns(backend):
                        if loop.time() >= deadline:
                            raise NativeMigrationBlockedError("native_runtime_busy", (backend,))
                        await asyncio.sleep(self._poll_interval)
                self._assert_no_native_login(targets)
                for backend in targets:
                    agent = self.controller.agent_service.agents.get(backend)
                    if agent is None:
                        # A disabled backend has no controller-owned runtime.
                        # The mandatory process inventory still checks its CLI.
                        continue
                    retire = getattr(agent, "retire_for_native_migration", None)
                    if not callable(retire):
                        raise NativeMigrationBlockedError("native_retirement_unavailable", (backend,))
                    try:
                        await finish_native_operation(retire())
                    except Exception:
                        unretired.add(backend)
                        raise NativeMigrationBlockedError("native_retirement_failed", (backend,)) from None
                    # The runtime is retired and relaunches on demand, so a failed
                    # earlier restart no longer describes it.
                    if self._outcomes.get(backend, {}).get("state") == "failed":
                        self._outcomes.pop(backend, None)
                async def verify_idle() -> None:
                    for backend in targets:
                        lease.assert_owned(backend)
                        if await self._has_active_turns(backend):
                            raise NativeMigrationBlockedError("native_runtime_busy", (backend,))
                    self._assert_no_native_login(targets)
                    if not external_processes:
                        return
                    pids = await asyncio.to_thread(self._process_inventory, self._native_binaries(targets))
                    if pids:
                        raise NativeMigrationBlockedError("external_native_processes", targets, pids=pids)

                await verify_idle()
                task = asyncio.current_task()
                if task is None:
                    raise NativeMigrationBlockedError("native_reconciliation_unowned", targets)
                for backend in targets:
                    self._migration_auth_owners[backend] = (task, lease)
                yield verify_idle
            finally:
                for backend in targets:
                    self._migration_auth_owners.pop(backend, None)
                # A teardown still running keeps the guard's exclusions: its
                # backends stay migrating and closed, and the lease stays held,
                # until it settles. Retries meanwhile refuse as a restart in
                # progress instead of waiting for it.
                pending = {backend: task for backend, task in restarts.items() if not task.done()}
                try:
                    self._migration_backends.difference_update(set(targets) - set(pending))
                    await self._reopen_after_guard(
                        [backend for backend in closed if backend not in pending], restarts, unretired
                    )
                finally:
                    if pending:
                        self._hand_off_guard(pending, lease, restarts, unretired)
                    else:
                        lease.release()

    def backend_lock(self, backend: str) -> asyncio.Lock:
        """The lock every application of ``backend``'s config holds."""
        return self._request_locks.setdefault(backend, asyncio.Lock())

    async def admit_configured(self, agent: Any) -> None:
        """Recheck durable enablement after queue and checkpoint waits, before native launch."""
        from core import configured_backend_runtime as configured

        async with self.backend_lock(agent.name):
            rows = await asyncio.to_thread(configured.definitions, agent.name)
            if (not rows or not rows[0]["enabled"]
                    or self.controller.agent_service.agents.get(agent.name) is not agent):
                raise KeyError(agent.name)
            # A committed edit may precede its IPC receipt. Adopt it on this turn,
            # without bringing an absent adapter back into routing.
            await agent.renew_runtime(configured.enabled_argv(rows[0]), config_save=True)

    async def _reconcile_configured(self, backend: str, *, config_save: bool) -> str:
        from core import configured_backend_runtime as configured
        from core.run_settlement import SETTLED_BY_BACKEND_DISABLED

        lock = self.backend_lock(backend)
        async with lock:
            service = self.controller.agent_service
            teardown_key = f"disabled:{backend}"
            if not await service.retry_pending_under_lock(teardown_key, lock):
                raise RuntimeError("backend_teardown_pending")
            rows = await asyncio.to_thread(configured.definitions, backend)
            agent = service.agents.get(backend)
            if rows and rows[0]["enabled"]:
                argv = configured.enabled_argv(rows[0])
                if agent is None:
                    configured.register(self.controller, backend, argv)
                else:
                    await agent.renew_runtime(argv, config_save=config_save)
                return "restarted"

            # A deleted row is the desired absent state, not an unavailable
            # controller. Detach before awaiting any terminal/queue cleanup.
            service.agents.pop(backend, None)
            if agent is not None:
                self.retiring_configured.add(agent)

            async def retire() -> None:
                try:
                    # Includes recovered session owners even without a process.
                    await asyncio.wait_for(
                        self.interrupt_backend(backend, reason=SETTLED_BY_BACKEND_DISABLED), configured.INTERRUPT_SECONDS
                    )
                finally:
                    if agent is not None:
                        await agent.shutdown_runtime(settle_reason=SETTLED_BY_BACKEND_DISABLED)
                        self.retiring_configured.discard(agent)

            # Do not register a successor or acknowledge removal until this
            # generation's processes and stale session owners have both settled.
            if not await service.run_until_done(teardown_key, retire, retry_lock=lock):
                raise RuntimeError("backend_teardown_pending")
            return "disabled" if rows else "absent"

    async def request_restart(self, backend: str, *, config_save: bool = False) -> str:
        """Apply a backend's persisted runtime config; nothing waits or is interrupted.

        Running work finishes on the runtime it started on and new turns start
        on the renewed one. A disabled backend's agent retires: it admits no new
        message, and its running work still finishes. ``config_save`` marks a
        request that only applies a saved runtime config, so a backend may skip
        renewal when no launch input changed. Credential flows, manual
        restarts, and installs renew always.
        """
        from storage.configured_assistants import configured_id

        if configured_id(backend):
            return await self._reconcile_configured(backend, config_save=config_save)
        self.assert_native_auth_available(backend)
        lock = self._request_locks.setdefault(backend, asyncio.Lock())
        async with lock:
            self.assert_native_auth_available(backend)
            try:
                await self._renew(backend, config_save)
            except BaseException as exc:
                self._outcomes[backend] = {"state": "failed", "error": str(exc) or type(exc).__name__}
                raise
            self._outcomes[backend] = {"state": "applied"}
        return "restarted"

    async def run_when_idle(self, backend: str, operation: Callable[[], Awaitable[_T]]) -> _T | None:
        """Run ``operation`` while ``backend`` admits no turn, then refresh it.

        Unattended maintenance can simply try again later, so this never waits
        out or cancels work: it returns ``None`` without running ``operation``
        when a turn, cutover, migration, or native login already holds the
        backend. Admission stays closed only while ``operation`` replaces the
        CLI, so no turn launches a half-installed binary. Messages that arrive
        meanwhile are deferred to the renewed runtime.
        """
        lock = self._request_locks.setdefault(backend, asyncio.Lock())
        async with lock:
            if backend in self._migration_backends or backend in self._blocked_backends():
                return None
            existing = self._tasks.get(backend)
            if existing is not None:
                if not existing.done():
                    return None
                self._on_done(backend, existing)
            try:
                self._assert_no_native_login((backend,))
                # A login in either process holds this lease for its whole flow,
                # so owning it until the refresh keeps one off a replaced CLI.
                lease = NativeCredentialLease((backend,), state_dir=self._native_state_dir()).acquire()
            except NativeMigrationBlockedError:
                return None

            task: asyncio.Task[_T] | None = None
            try:
                agent_service = self.controller.agent_service
                session_turns = self.controller.session_turns
                agent_service.begin_backend_drain(backend)
                session_turns.begin_backend_drain(backend)
                busy = True
                try:
                    await agent_service.prepare_backend_restart(backend)
                    busy = await self._has_active_turns(backend)
                finally:
                    # Nothing changed, so deferred messages resume on the same runtime.
                    if busy and backend not in self._blocked_backends():
                        agent_service.end_backend_drain(backend)
                        await session_turns.end_backend_drain(backend)
                if not busy:
                    task = asyncio.create_task(
                        self._maintain(backend, operation, lease), name=f"backend-maintenance:{backend}"
                    )
                    self._tasks[backend] = task
                    task.add_done_callback(lambda completed, name=backend: self._on_done(name, completed))
            finally:
                if task is None:
                    lease.release()
            if task is None:
                return None

        # A cancelled requester, such as the update checker at shutdown, still
        # waits for the install and the refresh that picks it up.
        return await finish_native_operation(task)

    async def _maintain(
        self, backend: str, operation: Callable[[], Awaitable[_T]], lease: NativeCredentialLease
    ) -> _T:
        refreshed = False
        try:
            try:
                return await operation()
            finally:
                # Even a failed operation may have replaced the CLI.
                await self._renew(backend, False)
                refreshed = True
        finally:
            try:
                if backend not in self._blocked_backends():
                    self.controller.agent_service.end_backend_drain(backend)
                    await self.controller.session_turns.end_backend_drain(backend, resume_deferred=refreshed)
            finally:
                lease.release()

    def _on_done(self, backend: str, task: asyncio.Task[Any]) -> None:
        current = self._tasks.get(backend) is task
        if current:
            self._tasks.pop(backend, None)
        try:
            task.result()
            if current:
                self._outcomes[backend] = {"state": "applied"}
        except asyncio.CancelledError:
            if current:
                self._outcomes[backend] = {"state": "failed", "error": "cancelled"}
            logger.info("Backend restart cancelled for %s", backend)
        except Exception as exc:
            if current:
                self._outcomes[backend] = {"state": "failed", "error": str(exc) or type(exc).__name__}
            logger.exception("Backend restart failed for %s", backend)

    def snapshot(self, backend: str) -> dict[str, str | bool]:
        """Read application without starting another cutover or credential probe."""
        if backend in self._blocked_backends() or backend in self._migration_backends:
            return {"state": "draining"}
        lock = self._request_locks.get(backend)
        if lock is not None and lock.locked():
            return {"state": "draining"}
        task = self._tasks.get(backend)
        if task is not None:
            if not task.done():
                return {"state": "draining"}
            if task.cancelled():
                return {"state": "failed", "error": "cancelled"}
            error = task.exception()
            if error is not None:
                return {"state": "failed", "error": str(error) or type(error).__name__}
        outcome = self._outcomes.get(backend)
        if task is None and outcome and outcome["state"] == "failed":
            return dict(outcome)
        from config.v2_compat import AppCompatConfig

        config = getattr(self.controller, "config", None)
        registered = backend in self.controller.agent_service.agents
        # Optional compat sections are None only for disabled backends. Claude
        # stays registered with an explicit flag. Use loaded state, never disk
        # or a stale successful outcome to excuse unexpected missing agents.
        if isinstance(config, AppCompatConfig):
            disabled = (
                backend in NATIVE_CLI_BACKENDS and backend != "claude"
                and getattr(config, backend) is None and not registered
            ) or (
                backend == "claude" and registered and config.claude.enabled is False
            )
            if disabled:
                return {"state": "applied", "disabled": True}
        # Startup-installed agents need no recent restart receipt.
        if not registered:
            return {"state": "unavailable"}
        return {"state": "applied"}

    async def interrupt_backend(self, backend: str, *, reason: str | None = None) -> None:
        """Settle every turn and Activity running on ``backend`` ahead of a
        forced stop or refresh.

        ``reason`` is the settlement and picks the notice: a runtime refresh by
        default, or ``SETTLED_BY_BACKEND_DISABLED`` when the user turned the
        backend off.
        """
        from core.run_settlement import SETTLED_BY_BACKEND_REFRESH

        settled_by = reason or SETTLED_BY_BACKEND_REFRESH
        session_ids = self.controller.session_turns.active_runtime_session_ids_for_backend(backend)
        await self.controller.session_turns.release_for_backend_refresh(
            backend=backend,
            base_session_ids=session_ids,
            settled_by=settled_by,
        )
        await self.controller.agent_service.force_cancel_backend_turns(backend)
        self.controller.agent_service.force_end_backend_activities(backend, reason=settled_by)

    async def _has_active_turns(self, backend: str) -> bool:
        service = self.controller.agent_service
        if service.runtime_turn_tokens_for_backend(backend):
            return True
        probe = getattr(service, "backend_runtime_active", None)
        if not callable(probe):
            return False
        result = probe(backend)
        if inspect.isawaitable(result):
            result = await result
        return bool(result)

    async def _reopen_after_guard(
        self, backends: list[str], restarts: dict[str, asyncio.Task[None]], unretired: set[str]
    ) -> None:
        for backend in backends:
            if backend in self._blocked_backends():
                continue
            restart = restarts.get(backend)
            # Like the restart path, deferred turns resume only on a runtime
            # that was refreshed and not left half retired.
            refreshed = backend not in unretired and (
                restart is None or (not restart.cancelled() and restart.exception() is None)
            )
            self.controller.agent_service.end_backend_drain(backend)
            await self.controller.session_turns.end_backend_drain(backend, resume_deferred=refreshed)

    def _hand_off_guard(
        self,
        pending: dict[str, asyncio.Task[None]],
        lease: NativeCredentialLease,
        restarts: dict[str, asyncio.Task[None]],
        unretired: set[str],
    ) -> None:
        async def reopen(backends: list[str]) -> None:
            self._migration_backends.difference_update(backends)
            await self._reopen_after_guard(backends, restarts, unretired)

        async def release() -> None:
            waiting = dict(pending)
            try:
                # Each backend reopens when its own teardown settles; only the
                # shared lease waits for all of them.
                while waiting:
                    done, _ = await asyncio.wait(waiting.values(), return_when=asyncio.FIRST_COMPLETED)
                    settled = [backend for backend, task in waiting.items() if task in done]
                    for backend in settled:
                        del waiting[backend]
                    await reopen(settled)
            finally:
                try:
                    await reopen(list(waiting))
                finally:
                    lease.release()

        task = asyncio.create_task(release(), name="migration-guard-handoff")
        self._handoffs.add(task)
        task.add_done_callback(self._handoffs.discard)

    def _start_restart(self, backend: str) -> asyncio.Task[None]:
        task = asyncio.create_task(self._run(backend), name=f"backend-restart:{backend}")
        self._tasks[backend] = task
        task.add_done_callback(lambda completed, name=backend: self._on_done(name, completed))
        return task

    async def _run(self, backend: str) -> None:
        """Interrupt a cutover backend's work, then tear its runtime down."""
        forced = False
        refreshed = False
        try:
            if await self._has_active_turns(backend):
                forced = True
                await self.interrupt_backend(backend)
            await self._refresh(backend, forced)
            refreshed = True
        finally:
            # Runtime admission opens before durable queues are flushed. A flush
            # therefore always enters the refreshed generation. A migration
            # guard, or the handoff it left, reopens a backend it still holds.
            if backend not in self._blocked_backends() and backend not in self._migration_backends:
                self.controller.agent_service.end_backend_drain(backend)
                await self.controller.session_turns.end_backend_drain(backend, resume_deferred=refreshed)

    async def wait(self, backend: str) -> None:
        """Testing/diagnostic hook: wait for the current restart, if any."""
        task = self._tasks.get(backend)
        if task is not None:
            await asyncio.shield(task)
