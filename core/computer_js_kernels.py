"""Controller-owned persistent JavaScript kernels for ``vibe computer js``.

One Node process per Avibe Session keeps top-level bindings between calls.
The kernel holds no desktop capability of its own: every call opens an
ordinary exact-Turn script connection (``ComputerScriptSessionManager``) and
the kernel uses that token only while the call executes. The Controller's
existing ``/internal/computer-script`` routes therefore keep every safety rule
(target locks, observe-first, handle descriptors).

Lifecycle, all owned here:

- started lazily by the first call; a call that started a kernel reports
  ``kernel_fresh: true`` so the agent knows earlier bindings are gone;
- calls in one Session are serialized;
- a call is cancelled at its timeout or when its Turn ends; a kernel that does
  not settle the cancel is killed and the call reports ``js_kernel_reset``;
- killed on ``js-reset``, idle, Session archive, Computer Use off, and service
  shutdown. The kernel also exits when the Controller's socket closes.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import itertools
import json
import logging
import os
from pathlib import Path
import signal
import socket
import tempfile
from typing import TYPE_CHECKING, Any, Callable

from core.computer_cli import COMPUTER_JS_CONNECTION_LEASE_SECONDS as _CONNECTION_LEASE_SECONDS
from vibe.computer_process import AsyncWindowsProcess, WindowsKernelPipe, create_windows_process
from vibe.computer_script_runner import (
    _failure_envelope,
    _prune_retained_artifact_runs,
    _sdk_directory,
)

if TYPE_CHECKING:
    from core.computer_script_sessions import ComputerScriptSessionManager


logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT_MS = 30_000
MAX_TIMEOUT_MS = 300_000
MAX_CODE_BYTES = 1024 * 1024
IDLE_SECONDS = 15 * 60
KILL_GRACE_SECONDS = 2.0
# Loaded CI cold starts exceeded 10s (first-call scenarios took 10.8–13.5s).
SPAWN_TIMEOUT_SECONDS = 60.0
STATUS_POLL_SECONDS = 15.0
# Each call's connection is leased for the script-connection maximum; it is
# closed as soon as the call ends, and its Turn ending invalidates it at once.
# The execution deadline starts only when the call holds the Session lock, and
# the queue cap keeps every queued call's whole wait inside this lease.
QUEUE_LIMIT = 8
_MESSAGE_LIMIT_BYTES = 16 * 1024 * 1024
_ARTIFACT_PREFIX = "avibe-computer-js-"
_KERNEL_FD_ENV = "AVIBE_COMPUTER_KERNEL_FD"
_WINDOWS = os.name == "nt"
_KERNEL_ENV_KEYS = (
    "PATH", "HOME", "TMPDIR", "LANG", "LC_ALL", "TZ",
    "SystemRoot", "WINDIR", "TEMP", "TMP", "USERPROFILE",
)
_RESET_MESSAGE = "The JavaScript kernel was reset; all bindings were discarded."


class _KernelGone(RuntimeError):
    """The kernel process ended before the call settled."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


def _envelope(
    code: str,
    message: str,
    *,
    name: str = "ControllerError",
    params: dict[str, Any] | None = None,
    ambiguous: bool = False,
) -> dict[str, Any]:
    return _failure_envelope(
        name=name,
        code=code,
        message=message,
        params=params or {},
        step="script",
        last_completed_step=None,
        screenshot_path=None,
        ambiguous=ambiguous,
    )


def _failed(
    error: dict[str, Any],
    *,
    kernel_fresh: bool = False,
) -> dict[str, Any]:
    return {
        "ok": False,
        "error": error,
        "console": "",
        "screenshots": [],
        "kernel_fresh": kernel_fresh,
    }


def _default_endpoint_payload() -> dict[str, Any]:
    from vibe.internal_client import (
        computer_script_endpoint_payload,
        resolve_computer_script_endpoint,
    )

    return computer_script_endpoint_payload(resolve_computer_script_endpoint())


def _default_node() -> Path | None:
    from vibe.desktop_runtime import private_desktop_node_bin

    return private_desktop_node_bin()


def _kernel_platform_supported() -> bool:
    from core.computer_use import windows_computer_use_supported

    return os.name == "posix" or (os.name == "nt" and windows_computer_use_supported())


def _status_invalidation_reason(status: Any) -> str | None:
    if getattr(status, "reason", None) == "desktop_runtime_unavailable":
        return "desktop_runtime_unavailable"
    if getattr(status, "status", None) == "off":
        return "computer_use_off"
    if os.name == "nt" and (
        getattr(status, "status", None) == "needs_runtime"
        or getattr(status, "reason", None) in {
            "runtime_too_old", "runtime_unavailable", "platform_unsupported", "unsupported_architecture",
        }
    ):
        return "runtime_unavailable"
    return None


def _default_status() -> Any:
    from core.computer_use import (
        ComputerUseStatus,
        desktop_computer_use_shell_is_live,
        effective_computer_use_status,
    )

    status = effective_computer_use_status()
    if (
        status.status == "off"
        and status.reason == "never_enabled"
        and not desktop_computer_use_shell_is_live()
    ):
        return ComputerUseStatus("unavailable", "desktop_runtime_unavailable")
    return status


@dataclass
class _Kernel:
    process: asyncio.subprocess.Process | AsyncWindowsProcess
    writer: asyncio.StreamWriter
    artifact_directory: Path
    ready: asyncio.Future[None]
    pending: dict[int, asyncio.Future[dict[str, Any]]] = field(default_factory=dict)
    reader_task: asyncio.Task[None] | None = None
    alive: bool = True


@dataclass(eq=False)
class _Admitted:
    """One admitted call, queued or executing, with its cancellation signal."""

    cancel: asyncio.Future[str]
    executing: bool = False
    reset_reason: str | None = None


@dataclass
class _Slot:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    kernel: _Kernel | None = None
    idle_handle: asyncio.TimerHandle | None = None
    calls: set[_Admitted] = field(default_factory=set)
    # Set once by _invalidate_slot. An invalidated slot is never reused: it
    # refuses any later lock holder and never starts a kernel.
    invalidated: str | None = None
    desktop_scope: str | None = field(default=None, repr=False)


class ComputerJsKernelManager:
    """Own one persistent JavaScript kernel per Avibe Session."""

    def __init__(
        self,
        script_sessions: "ComputerScriptSessionManager",
        *,
        node_resolver: Callable[[], Path | None] = _default_node,
        endpoint_resolver: Callable[[], dict[str, Any]] = _default_endpoint_payload,
        status_reader: Callable[[], Any] = _default_status,
        idle_seconds: float = IDLE_SECONDS,
        kill_grace_seconds: float = KILL_GRACE_SECONDS,
        status_poll_seconds: float = STATUS_POLL_SECONDS,
        queue_limit: int = QUEUE_LIMIT,
    ) -> None:
        self._script_sessions = script_sessions
        self._node_resolver = node_resolver
        self._endpoint_resolver = endpoint_resolver
        self._status_reader = status_reader
        self._idle_seconds = idle_seconds
        self._kill_grace_seconds = kill_grace_seconds
        self._status_poll_seconds = status_poll_seconds
        self._queue_limit = queue_limit
        self._slots: dict[str, _Slot] = {}
        self._in_flight: dict[str, asyncio.Future[str]] = {}
        self._call_ids = itertools.count(1)
        self._status_task: asyncio.Task[None] | None = None
        self._background: set[asyncio.Task[Any]] = set()

    # Public surface -----------------------------------------------------

    async def evaluate(
        self,
        caller_session_id: str,
        code: Any,
        timeout_ms: Any,
        *,
        desktop_credential: str | None = None,
    ) -> dict[str, Any]:
        """Run one call in the caller Session's kernel and return its report."""

        if not isinstance(code, str) or not code.strip():
            return _failed(_envelope("invalid_computer_js_code", "Code must be non-empty text."))
        if len(code.encode("utf-8")) > MAX_CODE_BYTES:
            return _failed(
                _envelope(
                    "computer_js_code_too_large",
                    "The code exceeded the size limit.",
                    params={"limit_bytes": MAX_CODE_BYTES},
                )
            )
        if (
            isinstance(timeout_ms, bool)
            or not isinstance(timeout_ms, int)
            or not 1 <= timeout_ms <= MAX_TIMEOUT_MS
        ):
            return _failed(
                _envelope(
                    "invalid_timeout",
                    "The timeout is outside the supported range.",
                    params={"max_ms": MAX_TIMEOUT_MS},
                )
            )

        from core.computer_script_sessions import ComputerScriptSessionError

        # Admission happens when the request enters, before it queues: the call
        # is bound to the Turn that issued it, never to whichever Turn is live
        # when the lock frees up.
        try:
            opened = self._script_sessions.open(
                caller_session_id, _CONNECTION_LEASE_SECONDS, desktop_credential=desktop_credential,
            )
        except ComputerScriptSessionError as exc:
            return _failed(_envelope(exc.code, exc.code))
        session_id = opened["session_id"]
        token = opened["connection_token"]
        call = _Admitted(cancel=asyncio.get_running_loop().create_future())
        self._in_flight[token] = call.cancel
        desktop_scope = self._script_sessions.desktop_kernel_scope(token)
        previous = self._slots.get(session_id)
        if previous is not None and previous.desktop_scope != desktop_scope:
            self._invalidate_slot(session_id, "desktop_authority_changed")
        slot = self._slots.setdefault(session_id, _Slot(desktop_scope=desktop_scope))
        try:
            if sum(not admitted.executing for admitted in slot.calls) >= self._queue_limit:
                return _failed(
                    _envelope(
                        "js_kernel_busy",
                        "Too many calls are already waiting in this Session.",
                        params={"queue_limit": self._queue_limit},
                    )
                )
            slot.calls.add(call)
            if not await self._acquire(slot.lock, call.cancel):
                return self._cancelled(call)
            try:
                call.executing = True
                self._cancel_idle(slot)
                return await self._evaluate_locked(slot, call, token, code, timeout_ms)
            finally:
                self._schedule_idle(slot)
                slot.lock.release()
        finally:
            slot.calls.discard(call)
            self._in_flight.pop(token, None)
            self._script_sessions.close(token)

    async def reset(self, caller_session_id: str, *, desktop_credential: str | None = None) -> dict[str, Any]:
        """Discard the caller Session's kernel and every binding in it."""

        from core.computer_script_sessions import ComputerScriptSessionError

        try:
            session_id = self._script_sessions.check_caller(caller_session_id, desktop_credential=desktop_credential)
        except ComputerScriptSessionError as exc:
            return {"ok": False, "error": _envelope(exc.code, exc.code)}
        # Invalidate on the owning loop before yielding: a delayed probe must
        # never discard a kernel admitted by a later Turn.
        slot = self._slots.get(session_id)
        discarded = bool(slot and slot.kernel and slot.kernel.alive)
        self._invalidate_slot(session_id, "reset")
        status = await self._computer_use_status()
        if _status_invalidation_reason(status) == "desktop_runtime_unavailable":
            return {
                "ok": False,
                "error": _envelope(
                    "computer_use_unavailable",
                    "Computer Use needs Avibe Desktop.",
                    params={"status": "unavailable", "reason": "desktop_runtime_unavailable"},
                ),
            }
        return {"ok": True, "discarded": discarded}

    def on_token_invalidated(self, token: str, code: str) -> None:
        """Cancel the call bound to a script connection that just ended."""

        cancel = self._in_flight.get(token)
        if cancel is not None and not cancel.done():
            cancel.set_result(code)

    def discard_session(self, session_id: str) -> None:
        """Kill a Session's kernel when the Session is archived."""

        self._invalidate_slot(session_id, "session_archived")

    def close_all(self) -> None:
        """Kill every kernel on service shutdown."""

        for session_id in list(self._slots):
            self._invalidate_slot(session_id, "shutdown")
        if self._status_task is not None:
            self._status_task.cancel()
            self._status_task = None

    def _invalidate_slot(self, session_id: str, reason: str) -> None:
        """The one entry for reset, archive, Computer Use off, and shutdown.

        It kills the kernel and cancels every call admitted to the slot: the
        executing call and every queued call report ``js_kernel_reset`` with
        ``reason``, and no queued call ever executes. The slot leaves the
        registry, so only calls admitted after this point get a new kernel.
        """

        slot = self._slots.pop(session_id, None)
        if slot is None:
            return
        slot.invalidated = reason
        self._kill_slot(slot, reason)
        for admitted in slot.calls:
            if not admitted.cancel.done():
                admitted.reset_reason = reason
                admitted.cancel.set_result("js_kernel_reset")

    def _cancelled(self, call: _Admitted, *, kernel_fresh: bool = False) -> dict[str, Any]:
        if call.reset_reason is not None:
            return {**self._reset_report(call.reset_reason), "kernel_fresh": kernel_fresh}
        code = call.cancel.result()
        return _failed(_envelope(code, code), kernel_fresh=kernel_fresh)

    # Calls --------------------------------------------------------------

    @staticmethod
    async def _acquire(lock: asyncio.Lock, cancel: asyncio.Future[str]) -> bool:
        """Wait for the Session lock unless the call's connection ends first."""

        if cancel.done():
            return False
        acquire = asyncio.ensure_future(lock.acquire())

        def give_back(task: asyncio.Future[Any]) -> None:
            if not task.cancelled() and task.exception() is None:
                lock.release()

        try:
            await asyncio.wait({acquire, cancel}, return_when=asyncio.FIRST_COMPLETED)
        except asyncio.CancelledError:
            acquire.add_done_callback(give_back)
            acquire.cancel()
            raise
        if cancel.done():
            acquire.add_done_callback(give_back)
            acquire.cancel()
            return False
        return True

    async def _evaluate_locked(
        self,
        slot: _Slot,
        call: _Admitted,
        token: str,
        code: str,
        timeout_ms: int,
    ) -> dict[str, Any]:
        if slot.invalidated is not None or call.cancel.done():
            return self._cancelled(call)
        if not _kernel_platform_supported():
            self._kill_slot(slot, "platform_unsupported")
            return _failed(_envelope("platform_unsupported", "The JavaScript kernel is unavailable on this platform."))
        status = await self._computer_use_status()
        if slot.invalidated is not None or call.cancel.done():
            return self._cancelled(call)
        invalidation = _status_invalidation_reason(status)
        if invalidation is not None:
            for session_id, candidate in list(self._slots.items()):
                if candidate is slot:
                    self._invalidate_slot(session_id, invalidation)
            return _failed(
                _envelope(
                    "computer_use_unavailable",
                    "Computer Use is off." if invalidation == "computer_use_off"
                    else "Computer Use needs Avibe Desktop."
                    if invalidation == "desktop_runtime_unavailable"
                    else "Computer Use needs a compatible Runtime.",
                    params={"status": getattr(status, "status", None), "reason": getattr(status, "reason", None)},
                )
            )
        kernel_fresh = False
        kernel = slot.kernel
        if kernel is None or not kernel.alive:
            self._ensure_status_watch()
            try:
                kernel = await self._spawn(call.cancel)
                if slot.invalidated is not None:
                    # Invalidated while starting: never hand this slot a kernel.
                    self._kill(kernel, slot.invalidated)
                    return self._cancelled(call, kernel_fresh=True)
            except _KernelGone as exc:
                if call.cancel.done():
                    return self._cancelled(call)
                return _failed(
                    _envelope(
                        "js_kernel_unavailable",
                        "The JavaScript kernel did not become ready before its startup deadline."
                        if exc.reason == "startup_timeout"
                        else "The JavaScript kernel could not be started.",
                        params={"reason": exc.reason},
                    )
                )
            slot.kernel = kernel
            kernel_fresh = True
        if call.cancel.done():
            return self._cancelled(call, kernel_fresh=kernel_fresh)
        report = await self._run_call(slot, kernel, token, call.cancel, code, timeout_ms)
        return {**report, "kernel_fresh": kernel_fresh}

    async def _run_call(
        self,
        slot: _Slot,
        kernel: _Kernel,
        token: str,
        cancel: asyncio.Future[str],
        code: str,
        timeout_ms: int,
    ) -> dict[str, Any]:
        call_id = next(self._call_ids)
        settled: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        kernel.pending[call_id] = settled
        sending: asyncio.Task[None] | None = None
        deadline = asyncio.get_running_loop().time() + timeout_ms / 1000
        try:
            sending = asyncio.create_task(self._send(
                kernel,
                {
                    "type": "eval",
                    "id": call_id,
                    "code": code,
                    "connection_token": token,
                },
            ))
            await asyncio.wait(
                {sending, cancel}, timeout=max(0, deadline - asyncio.get_running_loop().time()),
                return_when=asyncio.FIRST_COMPLETED,
            )
            if not sending.done():
                # A blocked write must not outlive a Turn or its deadline.
                self._kill_slot(slot, "unsettled")
                return self._reset_report("unsettled")
            sending.result()
            await asyncio.wait(
                {settled, cancel},
                timeout=max(0, deadline - asyncio.get_running_loop().time()),
                return_when=asyncio.FIRST_COMPLETED,
            )
            if not settled.done():
                reason = cancel.result() if cancel.done() else "js_timeout"
                async def cancel_and_settle() -> None:
                    await self._send(kernel, {"type": "cancel", "id": call_id, "code": reason})
                    await asyncio.shield(settled)

                try:
                    await asyncio.wait_for(cancel_and_settle(), self._kill_grace_seconds)
                except asyncio.TimeoutError:
                    self._kill_slot(slot, "unsettled")
            return self._report(settled.result())
        except _KernelGone as exc:
            return self._reset_report(exc.reason)
        except asyncio.CancelledError:
            # A lost request has no collector for a cooperative cancellation.
            # Reset before releasing the Session lock, including CPU-bound JS
            # that cannot receive a cancel message on either transport.
            self._kill_slot(slot, "request_cancelled")
            raise
        finally:
            if sending is not None:
                sending.cancel()
                await asyncio.gather(sending, return_exceptions=True)
            kernel.pending.pop(call_id, None)
            if settled.done() and not settled.cancelled():
                settled.exception()

    @staticmethod
    def _report(message: dict[str, Any]) -> dict[str, Any]:
        console = message.get("console")
        screenshots = message.get("screenshots")
        report: dict[str, Any] = {
            "ok": message.get("ok") is True,
            "console": console if isinstance(console, str) else "",
            "screenshots": [
                item for item in screenshots if isinstance(item, str)
            ]
            if isinstance(screenshots, list)
            else [],
        }
        if report["ok"]:
            report["result"] = message.get("result")
            if isinstance(message.get("result_text"), str):
                report["result_text"] = message["result_text"]
        else:
            error = message.get("error")
            report["error"] = (
                error
                if isinstance(error, dict)
                else _envelope(
                    "computer_script_protocol_error",
                    "The kernel returned an invalid result.",
                    ambiguous=True,
                )
            )
        return report

    @staticmethod
    def _reset_report(reason: str) -> dict[str, Any]:
        return {
            "ok": False,
            "error": _envelope(
                "js_kernel_reset",
                _RESET_MESSAGE,
                name="KernelReset",
                params={"reason": reason},
                ambiguous=True,
            ),
            "console": "",
            "screenshots": [],
        }

    # Kernel process -----------------------------------------------------

    async def _spawn(self, cancel: asyncio.Future[str]) -> _Kernel:
        # The budget includes transport connection and readiness, not just the
        # final ready message. Cancellation owns cleanup even during Popen.
        starting = asyncio.create_task(self._start_kernel())
        try:
            done, _ = await asyncio.wait(
                {starting, cancel},
                timeout=SPAWN_TIMEOUT_SECONDS,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if cancel in done:
                raise _KernelGone("startup_cancelled")
            if starting not in done:
                raise _KernelGone("startup_timeout")
            return starting.result()
        except BaseException:
            starting.cancel()
            result = (await asyncio.gather(starting, return_exceptions=True))[0]
            if isinstance(result, _Kernel):
                self._kill(result, "startup_cancelled")
            raise

    async def _start_kernel(self) -> _Kernel:
        node = self._node_resolver()
        kernel_script = _sdk_directory() / "kernel.mjs"
        if node is None or not kernel_script.is_file():
            raise _KernelGone("runtime_unavailable")
        try:
            endpoint = await asyncio.to_thread(self._endpoint_resolver)
        except Exception as exc:
            raise _KernelGone("controller_unavailable") from exc

        artifact_directory = Path(tempfile.mkdtemp(prefix=_ARTIFACT_PREFIX)).resolve()
        process = None
        kernel = None
        parent = child = None
        writer = None
        pipe = None
        environment = {
            key: os.environ[key] for key in _KERNEL_ENV_KEYS if key in os.environ
        }
        try:
            os.chmod(artifact_directory, 0o700)
            (artifact_directory / ".active").touch(mode=0o600)
            options: dict[str, Any] = {}
            if _WINDOWS:
                pipe = WindowsKernelPipe()
                environment["AVIBE_COMPUTER_KERNEL_PIPE"] = pipe.path
            else:
                parent, child = socket.socketpair()
                environment[_KERNEL_FD_ENV] = str(child.fileno())
                options = {"pass_fds": (child.fileno(),), "start_new_session": True}

            if _WINDOWS:
                spawning = asyncio.create_task(create_windows_process(
                    [str(node), str(kernel_script)],
                    env=environment, cwd=str(artifact_directory),
                ))
            else:
                spawning = asyncio.create_task(asyncio.create_subprocess_exec(
                    str(node), str(kernel_script),
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                    env=environment, cwd=str(artifact_directory), **options,
                ))
            try:
                process = await asyncio.shield(spawning)
            except asyncio.CancelledError:
                # Do not lose the process handle if cancellation lands between
                # OS creation and asyncio returning ownership to us.
                process = await spawning
                raise
            finally:
                if child is not None:
                    child.close()

            if pipe is not None:
                reader, writer = await pipe.connect(process, limit=_MESSAGE_LIMIT_BYTES)
            else:
                reader, writer = await asyncio.open_connection(sock=parent, limit=_MESSAGE_LIMIT_BYTES)
            kernel = _Kernel(
                process=process, writer=writer,
                artifact_directory=artifact_directory,
                ready=asyncio.get_running_loop().create_future(),
            )
            kernel.reader_task = asyncio.create_task(self._read(kernel, reader))
            await self._send(kernel, {
                "type": "init", "endpoint": endpoint,
                "artifact_directory": str(artifact_directory),
            })
            await kernel.ready
            return kernel
        except BaseException as exc:
            if kernel is not None:
                self._kill(kernel, "startup_cancelled")
            else:
                if process is not None:
                    try:
                        if _WINDOWS:
                            process.kill()
                        else:
                            os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    try:
                        await asyncio.wait_for(process.wait(), 5.0)
                    except asyncio.TimeoutError:
                        logger.warning("Computer Use JavaScript startup child was not reaped")
                    finally:
                        if isinstance(process, AsyncWindowsProcess):
                            process.close()
                if writer is not None:
                    writer.close()
                if parent is not None:
                    parent.close()
                await asyncio.to_thread(self._release_artifacts, artifact_directory)
            if isinstance(exc, (OSError, ValueError)):
                raise _KernelGone("spawn_failed") from exc
            raise
        finally:
            if child is not None:
                child.close()
            if pipe is not None:
                pipe.close()

    async def _read(self, kernel: _Kernel, reader: asyncio.StreamReader) -> None:
        try:
            while True:
                line = await reader.readline()
                if not line:
                    break
                message = json.loads(line)
                if message.get("type") == "ready":
                    if not kernel.ready.done():
                        kernel.ready.set_result(None)
                elif message.get("type") == "result":
                    settled = kernel.pending.get(message.get("id"))
                    if settled is not None and not settled.done():
                        settled.set_result(message)
        except (ValueError, OSError, asyncio.LimitOverrunError):
            logger.warning("Computer Use JavaScript kernel sent an invalid message")
        finally:
            self._kill(kernel, "exited")

    async def _send(self, kernel: _Kernel, message: dict[str, Any]) -> None:
        if not kernel.alive:
            raise _KernelGone("exited")
        try:
            kernel.writer.write(json.dumps(message, ensure_ascii=False).encode() + b"\n")
            await kernel.writer.drain()
        except (OSError, RuntimeError) as exc:
            self._kill(kernel, "exited")
            raise _KernelGone("exited") from exc

    def _kill(self, kernel: _Kernel, reason: str) -> None:
        if not kernel.alive:
            return
        kernel.alive = False
        try:
            if _WINDOWS:
                kernel.process.kill()
            else:
                os.killpg(kernel.process.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        kernel.writer.close()
        gone = _KernelGone(reason)
        if not kernel.ready.done():
            kernel.ready.set_exception(gone)
            kernel.ready.exception()
        for settled in kernel.pending.values():
            if not settled.done():
                settled.set_exception(gone)
        reaper = asyncio.get_running_loop().create_task(self._reap(kernel))
        self._background.add(reaper)
        reaper.add_done_callback(self._background.discard)

    async def _reap(self, kernel: _Kernel) -> None:
        try:
            await asyncio.wait_for(kernel.process.wait(), 5.0)
        except asyncio.TimeoutError:
            logger.warning("Computer Use JavaScript kernel %s was not reaped", kernel.process.pid)
        finally:
            if isinstance(kernel.process, AsyncWindowsProcess):
                kernel.process.close()
        if kernel.reader_task is not None and kernel.reader_task is not asyncio.current_task():
            kernel.reader_task.cancel()
        # Pruning walks the temp directory; keep it off the Controller loop.
        await asyncio.to_thread(self._release_artifacts, kernel.artifact_directory)

    @staticmethod
    def _release_artifacts(directory: Path) -> None:
        # Screenshots stay readable after the kernel ends; only the newest
        # inactive kernel directories are retained.
        (directory / ".active").unlink(missing_ok=True)
        _prune_retained_artifact_runs(directory.parent, _ARTIFACT_PREFIX)

    def _kill_slot(self, slot: _Slot, reason: str) -> None:
        self._cancel_idle(slot)
        if slot.kernel is not None:
            self._kill(slot.kernel, reason)
            slot.kernel = None

    # Idle and Computer Use off ------------------------------------------

    def _cancel_idle(self, slot: _Slot) -> None:
        if slot.idle_handle is not None:
            slot.idle_handle.cancel()
            slot.idle_handle = None

    def _schedule_idle(self, slot: _Slot) -> None:
        self._cancel_idle(slot)
        if slot.kernel is None or not slot.kernel.alive:
            return

        def expire() -> None:
            slot.idle_handle = None
            # A queued call re-arms the timer when it finishes.
            if not slot.lock.locked():
                self._kill_slot(slot, "idle")

        slot.idle_handle = asyncio.get_running_loop().call_later(
            self._idle_seconds,
            expire,
        )

    async def _computer_use_status(self) -> Any:
        try:
            return await asyncio.to_thread(self._status_reader)
        except Exception:
            logger.warning("Computer Use status read failed", exc_info=True)
            return None

    def _ensure_status_watch(self) -> None:
        if self._status_task is None or self._status_task.done():
            self._status_task = asyncio.get_running_loop().create_task(
                self._watch_status()
            )

    async def _watch_status(self) -> None:
        while any(
            slot.calls or (slot.kernel is not None and slot.kernel.alive)
            for slot in self._slots.values()
        ):
            await asyncio.sleep(self._status_poll_seconds)
            status = await self._computer_use_status()
            if not _kernel_platform_supported():
                for session_id in list(self._slots):
                    self._invalidate_slot(session_id, "platform_unsupported")
            elif (reason := _status_invalidation_reason(status)) is not None:
                # Executing and queued calls are cancelled with the kernel:
                # no binding outlives off or a Windows Runtime rollback.
                for session_id in list(self._slots):
                    self._invalidate_slot(session_id, reason)
