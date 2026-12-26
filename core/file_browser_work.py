"""File browser requests. Keep ownership with the worker until the last syscall returns."""
from __future__ import annotations

import os
import threading
from contextvars import ContextVar
from pathlib import Path

from core.daemon_pool import DaemonPool
from core.folder_health import FolderTimeout, folder_step, read_folder

# Only short, independent reads can borrow another worker's folder slot.
_READS = DaemonPool(4, thread_name_prefix='file-read')
_JOBS = DaemonPool(8, thread_name_prefix='file-job')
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

    def expire(self):
        with self.lock:
            self.expired = True
            code = 'folder_silent'
            if self.write:
                code = 'outcome_unknown' if self.started else 'folder_silent_unchanged'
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


def _key(raw, directory=False):
    raw = raw if isinstance(raw, str) else ''
    if raw == '~' or raw.startswith('~' + os.sep):
        raw = os.path.expanduser(raw)
    return Path(raw) if directory else Path(raw).parent


async def file_work(fn, *args, write=False, directory=False, quick=False, root=None,
                    pair=False, abandon=None, **kwargs):
    """Use the lexical directory, never stat or resolve on the ASGI loop."""
    if root is None:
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
        return await read_folder(root, run, timeout=_STEP_SECONDS, pool=_READS if quick else _JOBS,
                                 quick=quick, cooperative=not quick, abandon=abandon, destination=destination)
    except FolderTimeout as exc:
        raise request.expire() from exc
