"""Process-local health and bounded access. Never resolve a path to ask about it."""

from __future__ import annotations

import asyncio
import contextvars
import logging
import os
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future, wait
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TypeVar


@dataclass(frozen=True)
class FolderSilence:
    since: float
    reason: str


class FolderTimeout(TimeoutError):
    def __init__(self, root: str, *, started: bool, seconds: int = 0):
        super().__init__(root)
        self.seconds = seconds
        self.started = started


_T = TypeVar("_T")
_Listener = Callable[[str, FolderSilence | None], None]
_listener: _Listener | None = None
_silent: dict[str, FolderSilence] = {}
_reading: dict[str, Future[None]] = {}
_lock = threading.RLock()


def on_folder_change(callback: _Listener | None) -> None:
    """Install one nonblocking listener. Reports can originate on any thread."""
    global _listener
    with _lock:
        _listener = callback


def folder_silence(root: str | Path) -> FolderSilence | None:
    with _lock:
        return _silent.get(os.path.abspath(root))


def report_folder(root: str | Path, reason: str | None) -> None:
    """None means a read succeeded. A changed reason does not restart the clock."""
    key = os.path.abspath(root)
    with _lock:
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


_worker = threading.local()


@contextmanager
def shared_root(root: str | Path):
    """An ancestor or global root can be visited from many different workdirs.

    Reuse the current worker and deadline; do not resolve a symlink to take
    the slot. Synchronous CLI callers outside a bounded read are unchanged.
    """
    owner = getattr(_worker, "access", None)
    if owner is None or owner.key == os.path.abspath(root):
        yield
        return
    access = _Access(root, owner.remaining())
    while previous := access.acquire():
        wait([previous], timeout=access.remaining())
    try:
        owner.nested = access
        yield
    finally:
        with _lock:
            owner.nested = None
            access.release()


class _Access:
    """Wake ordinary overlaps without using a worker; only the syscall frees the slot."""

    def __init__(self, root, timeout):
        self.key = os.path.abspath(root)
        self.began = time.monotonic()
        self.deadline = self.began + timeout
        self.slot = Future()
        self.slot.began = self.began
        self.result = Future()
        self.nested = None

    def remaining(self):
        return max(0, self.deadline - time.monotonic())

    def acquire(self):
        with _lock:
            previous = _reading.get(self.key)
            if not self.remaining() or (previous and previous.done()):
                since = previous.began if previous and previous.done() else self.began
                raise FolderTimeout(self.key, started=False, seconds=int(time.monotonic() - since))
            if previous is None:
                _reading[self.key] = self.slot
            return previous

    def release(self):
        with _lock:
            del _reading[self.key]
            if not self.slot.done():
                self.slot.set_result(None)

    def start(self, operation):
        context = contextvars.copy_context()

        def run():
            _worker.access = self
            try:
                value = context.run(operation)
            except BaseException as exc:
                if isinstance(exc, InterruptedError):
                    report_folder(self.key, "eintr")
                self.result.set_exception(exc)
            else:
                report_folder(self.key, None)
                self.result.set_result(value)
            finally:
                self.release()

        # Even a private ThreadPoolExecutor would join the syscall at interpreter exit.
        try:
            threading.Thread(target=run, daemon=True, name="folder-read").start()
        except BaseException:
            self.release()
            raise

    def detach(self, abandon, *, timeout):
        with _lock:
            if not self.slot.done():
                if self.nested is not None:
                    self.nested.detach(None, timeout=False)
                if timeout and not self.result.done():
                    report_folder(self.key, "hang")
                self.slot.set_result(None)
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
                      abandon: Callable[[_T], None] | None = None) -> _T:
    """Never put a transaction here. A started operation may land after timeout or cancellation."""
    access = _Access(root, timeout)
    while previous := access.acquire():
        await _wait(previous, access.remaining())
    access.start(operation)
    try:
        if not await _wait(access.result, access.remaining()):
            access.detach(abandon, timeout=True)
            raise FolderTimeout(access.key, started=True, seconds=int(time.monotonic() - access.began))
    except asyncio.CancelledError:
        access.detach(abandon, timeout=False)
        raise
    return access.result.result()


def read_folder_sync(root: str | Path, operation: Callable[[], _T], *, timeout: float = 3.0,
                     abandon: Callable[[_T], None] | None = None) -> _T:
    """For synchronous callers only; never wait on an event loop."""
    access = _Access(root, timeout)
    while previous := access.acquire():
        wait([previous], timeout=access.remaining())
    access.start(operation)
    if not wait([access.result], timeout=access.remaining()).done:
        access.detach(abandon, timeout=True)
        raise FolderTimeout(access.key, started=True, seconds=int(time.monotonic() - access.began))
    return access.result.result()
