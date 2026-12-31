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
from collections.abc import Callable, Iterable
from concurrent.futures import Future, ThreadPoolExecutor, wait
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


class FolderFlushing(Exception):
    """A prompt may use its last reading. The folder is busy, not silent."""


class FolderTimeout(TimeoutError):
    def message(self, controller) -> str:
        return folder_message(self.args[0], getattr(getattr(controller, "config", None), "language", None) or "en")

    def __init__(self, root: str, *, started: bool, seconds: int = 0):
        super().__init__(root)
        self.seconds = seconds
        self.started = started
        self.pending_write = False


_T = TypeVar("_T")
_K = TypeVar("_K")
_Listener = Callable[[str, FolderSilence | None], None]
_listener: _Listener | None = None
_silent: dict[str, FolderSilence] = {}
_reading: dict[str | tuple[Callable, str] | None, _Access] = {}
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


def allow_processing_time(seconds: float, *, flushing: bool = False) -> None:
    """After a successful read, allow the active worker a longer total budget.

    Never revive an expired slot. The waiter rechecks remaining() when the
    initial deadline wakes it, including after a client disconnect.
    """
    owner = getattr(_worker, 'access', None)
    with _lock:
        if owner is not None and not owner.slot.done() and owner.remaining():
            if flushing:
                # A disk can have its entire writeback queue ahead of fsync.
                owner.began = time.monotonic()
                owner.flushing = True
                owner.timeout = seconds
            else:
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


class FolderPool(DaemonPool):
    """Admit a bounded number of active roots; healthy contention just waits.

    Under _lock. A reader borrowing an admitted worker's slot must not
    queue behind it. If the reader hangs it inherits that admission.
    """

    def __init__(self, max_workers, *, thread_name_prefix):
        super().__init__(max_workers, thread_name_prefix=thread_name_prefix)
        self.active = set()
        self.changed = Future()

    def admit(self, access):
        if len(self.active) < self._max_workers:
            self.active.add(access)
            access.lane = self
            return None
        if all(item.slot.done() for item in self.active):
            raise FolderTimeout(access.key, started=False)
        return self.changed

    def notify(self):
        ready, self.changed = self.changed, Future()
        ready.set_result(None)


class _Access:
    """Wake ordinary overlaps without using a worker; only the syscall frees the slot."""

    def __init__(self, root, timeout, *, shared=False):
        self.slots = _shared if shared else _reading
        # An opaque reservation has no path to report, not even the process cwd.
        self.key = os.path.abspath(root) if root is not None else None
        self.writing = self.flushing = False
        self.keys = (self.key,)
        self.timeout = self.step_timeout = timeout
        self.slot = Future()
        self.result = Future()
        self.nested = None
        self.cooperative = False
        self.readers = {}
        self.parent = None
        self.lane = None
        self.waiting_since = None
        self.silent_key = self.key

    def remaining(self):
        with _lock:
            if self.waiting_since is not None:
                return max(0.05, self.began + self.timeout - self.waiting_since)
            # A long flush can finish and restore a shorter chunk deadline
            # while the async waiter is asleep. Recheck on the short clock.
            return min(self.step_timeout, max(0, self.began + self.timeout - time.monotonic()))

    def acquire(self, *, quick=False):
        with _lock:
            # Reserve both sides of a move/copy together. Never hold one
            # while waiting on the other (including the reverse move).
            blockers = [self.slots[k] for k in self.keys if k in self.slots]
            # A held destination is just as relevant as a held source. If
            # either is silent, don't wait on an unrelated healthy queue.
            for blocker in sorted(blockers, key=lambda access: not access.writing):
                if blocker is not self and (blocker.slot.done() or not blocker.remaining()):
                    raise blocker.refusal()
            previous = blockers[0] if blockers else None
            # Only the active operation has a deadline. A queue of many
            # healthy readers is not evidence of an unresponsive disk.
            if previous is None:
                for key in self.keys:
                    if isinstance(key, str) and _hung and _silent_area(key):
                        raise FolderTimeout(key, started=False, seconds=int(self.timeout))
                self.began = time.monotonic()
                for key in self.keys:
                    self.slots[key] = self
            elif previous is self:
                # A cooperative worker handed this queued read its turn.
                return None
            elif quick and previous.cooperative:
                previous.readers[self] = Future()
            return previous

    def refusal(self):
        error = FolderTimeout(self.silent_key, started=False, seconds=int(time.monotonic() - self.began))
        # Only this live reservation is evidence; release forgets it.
        error.pending_write = self.writing or bool(self.parent and self.parent.writing)
        return error

    def _wake(self):
        if not self.slot.done():
            self.slot.set_result(None)
        for ready in self.readers.values():
            ready.set_result(None)
        self.readers.clear()

    def release(self):
        with _lock:
            if self.parent is None:
                for key in self.keys:
                    if self.slots.get(key) is self:
                        del self.slots[key]
            else:
                self.slots[self.key] = self.parent
                self.parent.began = time.monotonic()
                self.parent.waiting_since = None
            _hung.pop(self, None)
            self._wake()
            if self.lane:
                self.lane.active.remove(self)
                self.lane.notify()

    def start(self, operation, pool=None):
        context = contextvars.copy_context()

        def run():
            if pool is not None or self.parent:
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
                if self.silent_key is not None:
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
                if self.silent_key is not None:
                    _hung[self] = self.silent_key
                    report_folder(self.silent_key, "hang")
                self._wake()
                if self.lane:
                    self.lane.notify()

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


def folder_step(*, publish=False) -> None:
    """Finish a chunk, or check the current deadline immediately before publication.

    Lend the slot to one queued short read. Only independent readers (a
    different pool or a fresh thread, no writer locks) can borrow it. Keep
    the original stack, descriptors and locks on the original worker.
    """
    owner = getattr(_worker, 'access', None)
    if owner is None:
        return
    with _lock:
        if owner.slot.done() or not owner.remaining():
            raise owner.refusal()
        if publish:
            owner.writing = True
            return
        owner.began = time.monotonic()
        owner.timeout = owner.step_timeout
        owner.flushing = False
        if owner.parent or not owner.readers:
            return
        reader = next(iter(owner.readers))
        reader.parent = owner
        reader.began = reader.waiting_since = owner.waiting_since = owner.began
        owner.slots[reader.key] = reader
        owner.readers.pop(reader).set_result(None)
    while not wait([reader.slot], timeout=reader.remaining()).done:
        if not reader.remaining():
            reader.expired()
    with _lock:
        if owner.waiting_since is not None:
            # The borrower is still in the syscall. It alone owns release.
            reader.parent = None
            if owner.lane:
                reader.lane = owner.lane
                reader.lane.active.add(reader)
            owner.waiting_since = None
            raise reader.refusal()


async def _wait(future, timeout):
    # asyncio.wait does not propagate cancellation into the worker or other waiters.
    wrapped = asyncio.wrap_future(future)
    wrapped.add_done_callback(lambda f: f.exception() if not f.cancelled() else None)
    done, _ = await asyncio.wait([wrapped], timeout=timeout)
    return bool(done)


async def read_folder(root: str | Path | None, operation: Callable[[], _T], *, timeout: float = 3.0,
                      abandon: Callable[[_T], None] | None = None, pool: DaemonPool | None = None,
                      quick: bool = False, cooperative: bool = False, destination: Path | None = None,
                      opaque_key: tuple[Callable, str] | None = None, fallback_on_flush: bool = False) -> _T:
    """Never put a transaction here. A started operation may land after timeout or cancellation."""
    access = _Access(root, timeout)
    queued = time.monotonic() if fallback_on_flush else None
    if opaque_key is not None:
        # Admission only: no folder health reports, reader loans or token in errors.
        access.keys = (opaque_key,)
    else:
        access.cooperative = cooperative
        if destination is not None:
            access.keys = (access.key, os.path.abspath(destination))
    while True:
        # Registration and the matching wakeup must be captured together.
        with _lock:
            previous = access.acquire(quick=quick or pool is None)
            if previous is None:
                break
            slot = previous.readers.get(access, previous.slot)
            remaining = previous.remaining()
            if queued is not None and previous.flushing:
                # Only a waiting reader can leave early. Never expire the
                # writer, announce a hang, or abandon a read already started.
                budget = queued + timeout - time.monotonic()
                if budget <= 0:
                    previous.readers.pop(access, None)
                    raise FolderFlushing
                remaining = min(remaining, budget)
        try:
            await _wait(slot, remaining)
        except BaseException:
            with _lock:
                previous.readers.pop(access, None)
                if access.parent:
                    access.release()
            raise
        with _lock:
            previous.readers.pop(access, None)
    # Never freeze a lending writer behind unrelated disks that occupy a
    # pool. A borrower is already bounded by the lender's admission.
    if not access.parent and isinstance(pool, FolderPool):
        try:
            with _lock:
                access.waiting_since = access.began
            while True:
                with _lock:
                    ready = pool.admit(access)
                    if ready is None:
                        break
                await _wait(ready, None)
        except BaseException:
            access.release()
            raise
    job = access.start(operation, None if access.parent else pool)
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


def side_by_side(look: Callable[[_K], _T], roots: Iterable[_K]) -> list[_T]:
    """Bounded looks at many folders, eight at a time: once four of a drive hang, the rest there are refused unasked
    (``_silent_area``), so the wait is two time limits at most and not one for each. For synchronous callers."""
    roots = list(roots)
    if not roots:
        return []
    with ThreadPoolExecutor(min(8, len(roots)), thread_name_prefix="folder-look") as pool:
        return list(pool.map(look, roots))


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
