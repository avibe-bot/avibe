"""Independent bounded worker pools for filesystem operations that can stall indefinitely."""
from __future__ import annotations

import queue
import threading
from collections.abc import Callable
from concurrent.futures import Future
from typing import Generic, TypeVar

T = TypeVar('T')


class DaemonPool(Generic[T]):
    """Bounded pool of daemon worker threads returning standard ``Future`` objects.

    Unlike ``ThreadPoolExecutor``, daemon workers are never joined by CPython's
    ``threading._shutdown()`` hook before ``atexit``, so service stop/restart
    never blocks draining stalled filesystem operations.
    """

    def __init__(self, max_workers: int, *, thread_name_prefix: str) -> None:
        self._max_workers = max(1, int(max_workers))
        self._thread_name_prefix = thread_name_prefix
        self._lock = threading.Lock()
        self._queue: queue.SimpleQueue[
            tuple[Future[T], Callable[[], T]] | None
        ] = queue.SimpleQueue()
        self._threads: list[threading.Thread] = []
        self._outstanding = 0
        self._shutdown = False

    def submit(self, fn: Callable[[], T]) -> Future[T]:
        future: Future[T] = Future()
        with self._lock:
            if self._shutdown:
                raise RuntimeError("cannot schedule new futures after shutdown")
            # Grow with concurrent demand, not every chunk of a single download.
            if len(self._threads) < min(self._max_workers, self._outstanding + 1):
                idx = len(self._threads)
                worker = threading.Thread(
                    target=self._run_worker,
                    name=f"{self._thread_name_prefix}_{idx}",
                    daemon=True,
                )
                worker.start()
                self._threads.append(worker)
            self._outstanding += 1
            self._queue.put((future, fn))
        return future

    def _run_worker(self) -> None:
        while True:
            item = self._queue.get()
            if item is None:
                return
            self._run(*item)
            with self._lock:
                self._outstanding -= 1
            del item  # Do not retain a request or file until another job arrives.

    @staticmethod
    def _run(future: Future[T], fn: Callable[[], T]) -> None:
        if not future.set_running_or_notify_cancel():
            return
        try:
            result = fn()
        except BaseException as exc:
            future.set_exception(exc)
        else:
            future.set_result(result)

    def shutdown(self, *, wait: bool = True, cancel_futures: bool = False) -> None:
        cancelled: list[Future[T]] = []
        with self._lock:
            self._shutdown = True
            if cancel_futures:
                while True:
                    try:
                        item = self._queue.get_nowait()
                    except queue.Empty:
                        break
                    if item is not None:
                        cancelled.append(item[0])
            threads = list(self._threads)
            for _ in threads:
                self._queue.put(None)
        # Cancel outside all locks so Future done callbacks cannot re-enter locks.
        for fut in cancelled:
            fut.cancel()
        if wait:
            current = threading.current_thread()
            for worker in threads:
                if worker is not current:
                    worker.join()
