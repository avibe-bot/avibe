"""Process-local health of user folders. Never resolve a path to ask about it."""

from __future__ import annotations

import asyncio
import contextvars
import logging
import os
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import dataclass
from pathlib import Path
from typing import TypeVar


@dataclass(frozen=True)
class FolderSilence:
    since: float
    reason: str


class FolderTimeout(TimeoutError):
    def __init__(self, root: str, *, started: bool):
        super().__init__(root)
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


async def read_folder(root: str | Path, operation: Callable[[], _T], *, timeout: float = 3.0) -> _T:
    """Run only abandonable reads here. Neither cancellation nor timeout frees the slot.

    The syscall may never return, even on shutdown. ThreadPoolExecutor workers
    (including those of a private executor) would be joined at interpreter exit.
    """
    key = os.path.abspath(root)
    result: Future[_T] = Future()
    slot: Future[None] = Future()
    deadline = time.monotonic() + timeout
    context = contextvars.copy_context()

    def run() -> None:
        error = None
        try:
            value = context.run(operation)
        except BaseException as exc:
            error = exc
        with _lock:
            del _reading[key]
            if error is None:
                report_folder(key, None)
            elif isinstance(error, InterruptedError):
                report_folder(key, "eintr")
            if not slot.done():
                slot.set_result(None)
        if error is None:
            result.set_result(value)
        else:
            result.set_exception(error)

    # Serialize ordinary overlaps without tying up a worker. Once the owner
    # times out, wake every waiter but keep the slot until the syscall returns.
    while True:
        with _lock:
            previous = _reading.get(key)
            remaining = deadline - time.monotonic()
            if remaining <= 0 or (previous and previous.done()):
                raise FolderTimeout(key, started=False)
            if previous is None:
                _reading[key] = slot
                break
        try:
            await asyncio.wait_for(asyncio.shield(asyncio.wrap_future(previous)), remaining)
        except asyncio.TimeoutError:
            raise FolderTimeout(key, started=False) from None
    try:
        threading.Thread(target=run, daemon=True, name="folder-read").start()
    except BaseException:
        with _lock:
            del _reading[key]
            slot.set_result(None)
        raise
    future = asyncio.wrap_future(result)
    try:
        done, _ = await asyncio.wait([future], timeout=deadline - time.monotonic())
    finally:
        if not future.done():
            future.add_done_callback(lambda f: f.exception() if not f.cancelled() else None)
    if not done:
        with _lock:
            if _reading.get(key) is slot:
                report_folder(key, "hang")
                slot.set_result(None)
        raise FolderTimeout(key, started=True)
    return future.result()
