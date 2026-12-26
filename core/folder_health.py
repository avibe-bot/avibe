"""Process-local health and bounded access. Never resolve a path to ask about it."""

from __future__ import annotations

import asyncio
import contextvars
import logging
import os
import re
import sys
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future, wait
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TypeVar

from core.daemon_pool import DaemonPool


@dataclass(frozen=True)
class FolderSilence:
    since: float
    reason: str


def folder_message(root: str | Path, language: str) -> str:
    from vibe.i18n import t

    message = t("error.folderSilent", language, folder=Path(root).name or Path(root).anchor)
    if sys.platform == "darwin":
        message += ("" if language.startswith("zh") else " ") + t("error.folderMacQuestion", language)
    return message


class FolderTimeout(TimeoutError):
    def message(self, controller) -> str:
        return folder_message(self.args[0], getattr(getattr(controller, "config", None), "language", None) or "en")

    def __init__(self, root: str, *, started: bool, seconds: int = 0):
        super().__init__(root)
        self.seconds = seconds
        self.started = started


_T = TypeVar("_T")
_Listener = Callable[[str, FolderSilence | None], None]
_listener: _Listener | None = None
_silent: dict[str, FolderSilence] = {}
_reading: dict[str, _Access] = {}
# A Turn can itself work in a global Skill directory. Leaf reads must
# never wait on an outer Turn slot: two such Turns could wait on each other.
_shared: dict[str, _Access] = {}
_hung: dict[_Access, str] = {}
_lock = threading.RLock()


def on_folder_change(callback: _Listener | None) -> None:
    """Install one nonblocking listener. Reports can originate on any thread."""
    global _listener
    with _lock:
        _listener = callback


def folder_silence(root: str | Path) -> FolderSilence | None:
    with _lock:
        return _silent.get(os.path.abspath(root))


def command_silence(cwd: str, command: str) -> tuple[str, int] | None:
    """The closest hung ancestor, otherwise a hung path the command mentions. No disk probes."""
    with _lock:
        hung = {root: state.since for root, state in _silent.items() if state.reason == 'hang'}
    if not hung:
        return None
    directory = Path(os.path.abspath(cwd))
    root = next((str(p) for p in (directory, *directory.parents) if str(p) in hung), None)
    if root is None and isinstance(command, str):
        root = max((p for p in hung if p in command and re.search(
            r'''(?<![\w./\\-])''' + re.escape(p) + r'''(?=[/\\\s'";|&<>()]|$)''', command)), key=len, default=None)
    return (root, max(0, int(time.time() - hung[root]))) if root else None


def report_folder(root: str | Path, reason: str | None) -> None:
    """None means a read succeeded. A changed reason does not restart the clock."""
    key = os.path.abspath(root)
    with _lock:
        # A prompt and a leaf can independently own the same path. An
        # answer in one role must not clear the other's outstanding hang.
        if reason is None and key in _hung.values():
            return
        previous = _silent.get(key)
        if (previous.reason if previous else None) == reason:
            return
        if reason is None:
            _silent.pop(key, None)
        else:
            _silent[key] = FolderSilence(previous.since if previous else time.time(), reason)
        if _listener is not None:
            try:
                _listener(key, _silent.get(key))
            except Exception:
                logging.getLogger(__name__).exception("Folder change notification failed")


def _silent_area(key: str) -> bool:
    """Four children of one parent hang: that parent is silent, so no further thread is spent below it.

    Four in one child say nothing about its siblings (a mount inside a project). Never inferred for the
    home folder or anything above it: one silent disk must not close another.
    """
    home = Path.home()
    for parent in Path(key).parents:
        if home.is_relative_to(parent) or parent == Path("/Volumes"):
            return False
        if len({Path(hung).relative_to(parent).parts[:1] for hung in _hung.values() if Path(hung).is_relative_to(parent)}) >= 4:
            return True
    return False


_worker = threading.local()


def allow_processing_time(seconds: float) -> None:
    """After a successful read, allow the active worker a longer total budget.

    Never revive an expired slot. The waiter rechecks remaining() when the
    initial deadline wakes it, including after a client disconnect.
    """
    owner = getattr(_worker, 'access', None)
    with _lock:
        if owner is not None and not owner.slot.done() and owner.remaining():
            owner.timeout = max(owner.timeout, seconds)


@contextmanager
def shared_root(root: str | Path):
    """An ancestor or global root can be visited from many different workdirs.

    Reuse the current worker and deadline; do not resolve a symlink to take
    the slot. Synchronous CLI callers outside a bounded read are unchanged.
    """
    owner = getattr(_worker, "access", None)
    if owner is None or owner.nested is not None:
        yield
        return
    if not owner.remaining():
        raise FolderTimeout(owner.key, started=True, seconds=int(owner.timeout))
    access = _Access(root, owner.timeout, shared=True)
    while previous := access.acquire():
        # A shared directory may serve a queue of healthy projects. None
        # of that queue time is a read of our own project.
        with _lock:
            owner.waiting_since = time.monotonic()
        try:
            wait([previous.slot], timeout=previous.remaining())
        finally:
            with _lock:
                owner.began += time.monotonic() - owner.waiting_since
                owner.waiting_since = None
    try:
        owner.nested = access
        yield
    finally:
        with _lock:
            owner.nested = None
            access.release()


class _Access:
    """Wake ordinary overlaps without using a worker; only the syscall frees the slot."""

    def __init__(self, root, timeout, *, shared=False):
        self.slots = _shared if shared else _reading
        self.key = os.path.abspath(root)
        self.timeout = timeout
        self.slot = Future()
        self.result = Future()
        self.nested = None
        self.waiting_since = None
        self.silent_key = self.key

    def remaining(self):
        with _lock:
            if self.waiting_since is not None:
                return max(0.05, self.began + self.timeout - self.waiting_since)
            return max(0, self.began + self.timeout - time.monotonic())

    def acquire(self):
        with _lock:
            previous = self.slots.get(self.key)
            # Only the active operation has a deadline. A queue of many
            # healthy readers is not evidence of an unresponsive disk.
            if previous is None:
                if _hung and _silent_area(self.key):
                    raise FolderTimeout(self.key, started=False, seconds=int(self.timeout))
                self.began = time.monotonic()
                self.slots[self.key] = self
            elif previous.slot.done() or not previous.remaining():
                raise previous.refusal()
            return previous

    def refusal(self):
        return FolderTimeout(self.silent_key, started=False, seconds=int(time.monotonic() - self.began))

    def release(self):
        with _lock:
            del self.slots[self.key]
            _hung.pop(self, None)
            if not self.slot.done():
                self.slot.set_result(None)

    def start(self, operation, pool=None):
        context = contextvars.copy_context()

        def run():
            if pool is not None:
                with _lock:
                    self.began = time.monotonic()
                    self.waiting_since = None
            _worker.access = self
            error = None
            try:
                value = context.run(operation)
            except BaseException as exc:
                error = exc
            finally:
                del _worker.access
            with _lock:
                hung = self in _hung
                self.release()
                if isinstance(error, InterruptedError):
                    report_folder(self.silent_key, "eintr")
                elif not isinstance(error, FolderTimeout) or hung:
                    report_folder(self.silent_key, None)
            # Publish only after release. A recipient may immediately start
            # another access, including in the late-result cleanup callback.
            if error is None:
                self.result.set_result(value)
            else:
                self.result.set_exception(error)

        # Even a private ThreadPoolExecutor would join the syscall at interpreter exit.
        try:
            if pool is not None:
                # Reserve the directory before enqueueing, not a worker per waiter.
                # As with shared_root, time in the queue isn't disk silence.
                with _lock:
                    self.waiting_since = self.began
                return pool.submit(run)
            threading.Thread(target=run, daemon=True, name="folder-read").start()
        except BaseException:
            self.release()
            raise

    def expired(self):
        with _lock:
            if not self.slot.done() and not self.result.done():
                if self.nested and not Path(self.nested.key).is_relative_to(self.key):
                    self.silent_key = self.nested.key
                _hung[self] = self.silent_key
                report_folder(self.silent_key, "hang")
                self.slot.set_result(None)

    def detach(self, abandon, *, timeout):
        if timeout:
            self.expired()
        elif not self.slot.done():
            # Stop abandons the result, not the worker or its original limit.
            def check():
                if not self.slot.done():
                    if self.remaining():
                        asyncio.get_running_loop().call_later(self.remaining(), check)
                    else:
                        self.expired()
            asyncio.get_running_loop().call_later(self.remaining(), check)
        if abandon:
            def discard(result):
                if result.exception() is None:
                    threading.Thread(target=abandon, args=(result.result(),), daemon=True, name="folder-close").start()
            self.result.add_done_callback(discard)


async def _wait(future, timeout):
    # asyncio.wait does not propagate cancellation into the worker or other waiters.
    wrapped = asyncio.wrap_future(future)
    wrapped.add_done_callback(lambda f: f.exception() if not f.cancelled() else None)
    done, _ = await asyncio.wait([wrapped], timeout=timeout)
    return bool(done)


async def read_folder(root: str | Path, operation: Callable[[], _T], *, timeout: float = 3.0,
                      abandon: Callable[[_T], None] | None = None, pool: DaemonPool | None = None) -> _T:
    """Never put a transaction here. A started operation may land after timeout or cancellation."""
    access = _Access(root, timeout)
    while previous := access.acquire():
        await _wait(previous.slot, previous.remaining())
    job = access.start(operation, pool)
    try:
        while not await _wait(access.result, access.remaining()):
            if access.remaining():
                continue
            access.detach(abandon, timeout=True)
            raise FolderTimeout(access.silent_key, started=True, seconds=int(time.monotonic() - access.began))
    except asyncio.CancelledError:
        if job is not None and job.cancel():
            access.release()
        else:
            access.detach(abandon, timeout=False)
        raise
    return access.result.result()


def read_folder_sync(root: str | Path, operation: Callable[[], _T], *, timeout: float = 3.0,
                     abandon: Callable[[_T], None] | None = None) -> _T:
    """For synchronous callers only; never wait on an event loop."""
    access = _Access(root, timeout)
    while previous := access.acquire():
        wait([previous.slot], timeout=previous.remaining())
    access.start(operation)
    while not wait([access.result], timeout=access.remaining()).done:
        if access.remaining():
            continue
        access.detach(abandon, timeout=True)
        raise FolderTimeout(access.silent_key, started=True, seconds=int(time.monotonic() - access.began))
    return access.result.result()
