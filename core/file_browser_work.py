"""File browser requests. Keep ownership with the worker until the last syscall returns."""
from __future__ import annotations

import os
import threading
import time
from concurrent.futures import Future
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from core.daemon_pool import DaemonPool
from core.folder_health import FolderTimeout, allow_processing_time, folder_step, read_folder

# Reuse threads for streaming. Once all are busy, rely on the same per-root
# daemon admission as Turn reads: a project with several silent subfolders
# must not close the editor for every other project.
class _Workers(DaemonPool):
    def __init__(self):
        super().__init__(8, thread_name_prefix='file-job')
        self.available = threading.BoundedSemaphore(8)

    def submit(self, fn):
        if not self.available.acquire(blocking=False):
            job = Future()
            threading.Thread(target=self._run, args=(job, fn), daemon=True, name='file-job').start()
            return job
        try:
            job = super().submit(fn)
        except BaseException:
            self.available.release()
            raise
        job.add_done_callback(lambda _: self.available.release())
        return job


_JOBS = _Workers()
_STEP_SECONDS = 3.0


class BrowserTimeout(Exception):
    """Not an OSError: a best-effort filesystem fallback must not swallow a deadline."""

    def __init__(self, code, partial):
        super().__init__(code)
        self.code = code
        self.partial = partial


class _Request:
    def __init__(self, write):
        self.write = write
        self.lock = threading.Lock()
        self.started = self.expired = False
        self.items = {}

    def expire(self, *, pending_write=False):
        with self.lock:
            self.expired = True
            code = 'folder_silent'
            if self.write:
                code = 'outcome_unknown' if self.started or pending_write else 'folder_silent_unchanged'
            return BrowserTimeout(code, {k: list(v) for k, v in self.items.items()})


_current: ContextVar[_Request | None] = ContextVar('file_request', default=None)


def batch_items(**items) -> None:
    """Only append completed items. The timeout response takes its own snapshot."""
    if request := _current.get():
        with request.lock:
            request.items = items


def step(*, publish=False) -> None:
    request = _current.get()
    if request is None:
        return
    try:
        folder_step(publish=publish)
    except FolderTimeout as exc:
        raise request.expire() from exc
    with request.lock:
        if not request.expired:
            if publish:
                request.started = True
            return
    raise request.expire()


@contextmanager
def finishing():
    """A flush or removal may have a disk's whole writeback queue ahead of it."""
    if _current.get() is None:
        yield
        return
    allow_processing_time(30)
    yield
    step()


@contextmanager
def browser_lock(lock):
    """Don't attribute another folder's lock wait to the local disk."""
    request = _current.get()
    if request is None:
        with lock:
            yield
        return
    until = time.monotonic() + 30
    while not lock.acquire(timeout=min(.05, _STEP_SECONDS / 4)):
        step()
        if time.monotonic() >= until:
            raise request.expire()
    try:
        yield
    finally:
        lock.release()


def _key(raw, directory=False):
    raw = raw if isinstance(raw, str) else ''
    if raw == '~' or raw.startswith('~' + os.sep):
        raw = os.path.expanduser(raw)
    return Path(raw) if directory else Path(raw).parent


async def file_work(fn, *args, write=False, directory=False, quick=False, root=None,
                    pair=False, undo=False, abandon=None, **kwargs):
    """Use the lexical directory, never stat or resolve on the ASGI loop."""
    if root is None and not undo:
        root = _key(args[0], directory)
    destination = _key(args[1]) if pair else None
    request = _Request(write)

    def run():
        token = _current.set(request)
        try:
            return fn(*args, **kwargs)
        finally:
            _current.reset(token)

    try:
        return await read_folder(root, run, timeout=_STEP_SECONDS, pool=_JOBS,
                                 quick=quick, cooperative=directory or not quick, abandon=abandon,
                                 destination=destination)
    except FolderTimeout as exc:
        raise request.expire(pending_write=exc.pending_write) from exc
