"""File browser requests. Keep ownership with the worker until the last syscall returns."""
from __future__ import annotations

import asyncio
import os
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from core.folder_health import FolderPool, FolderTimeout, allow_processing_time, folder_step, read_folder

_JOBS = FolderPool(32, thread_name_prefix='file-job')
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
        self.batch = None

    def expire(self, *, pending_write=False):
        with self.lock:
            self.expired = True
            code = 'folder_silent'
            if self.write:
                code = 'outcome_unknown' if self.started or pending_write else 'folder_silent_unchanged'
            return BrowserTimeout(code, {})


_current: ContextVar[_Request | None] = ContextVar('file_request', default=None)


@contextmanager
def batch_update(batch):
    """Serialize only in-memory batch bookkeeping with the timeout decision.

    No disk, hashing or snapshot storage here. Once expired the caller owns
    the progress record, even if the current rename returns much later.
    """
    request = _current.get()
    if request is None:
        yield
        return
    with request.lock:
        if not request.expired:
            request.batch = batch
            yield
            return
    raise request.expire()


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


def finishing_cleanup() -> None:
    # Never raise or lend midway through rollback (or after deleting the
    # source of a cross-device move). A caller timeout cannot cancel cleanup.
    if _current.get() is not None:
        allow_processing_time(30)


@contextmanager
def finishing():
    """A flush or removal may have a disk's whole writeback queue ahead of it."""
    if _current.get() is None:
        yield
        return
    allow_processing_time(30, flushing=True)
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
    # Only a repeat of this exact Undo can inherit its uncertain outcome.
    opaque_key = (fn, args[0] if isinstance(args[0], str) else '') if undo else None
    destination = _key(args[1]) if pair else None
    request = _Request(write)

    def run():
        token = _current.set(request)
        try:
            return fn(*args, **kwargs)
        finally:
            _current.reset(token)

    try:
        try:
            return await read_folder(root, run, timeout=_STEP_SECONDS, pool=_JOBS,
                                     quick=quick, cooperative=directory or not quick, abandon=abandon,
                                     destination=destination, opaque_key=opaque_key)
        except FolderTimeout as exc:
            raise request.expire(pending_write=exc.pending_write) from exc
    except BrowserTimeout as exc:
        if request.batch is not None:
            exc.partial = await asyncio.to_thread(request.batch.finish)
        raise
