"""Keeps the offered program layer installed and ready, and leaves one that was withdrawn.

Runs in the controller of an installed desktop Runtime whose app takes
pre-releases. Once a minute it reads the signed index; when that cannot be
read or proved, nothing new comes and what runs stays. It never changes the
program because something newer is there: that is the person's press
(`POST /api/update/program`). What it does itself is to go back: from a layer
that was withdrawn or whose key was thrown out, and from a program on trial
whose restart job was cut off before it could accept it.
"""

from __future__ import annotations

import asyncio
import logging
import time
from contextlib import suppress
from datetime import date
from typing import Any, Callable

from core.daemon_pool import DaemonPool
from core.dependency_network import DependencyNetworkError
from core.program_layer import LayerError, ProgramLayers, takes_prereleases

logger = logging.getLogger(__name__)

_INTERVAL_SECONDS = 60.0
#: After a layer could not be installed or the day's copy not be made: neither is asked for again every minute.
_RETRY_SECONDS = 15 * 60.0
#: After a restart that leaves a withdrawn layer was asked for, and after it was refused.
_LEAVING_SECONDS = 10 * 60.0
_LEAVE_AGAIN_SECONDS = 2 * 60.0


class ProgramLayerService:
    def __init__(
        self,
        layers: ProgramLayers | None = None,
        *,
        wanted: Callable[[], bool] = takes_prereleases,
        change: Callable[[str | None, str], Any] | None = None,
        under_way: Callable[[], bool] | None = None,
    ) -> None:
        self.layers = ProgramLayers() if layers is None else layers
        self._wanted = wanted
        self._change = _request_change if change is None else change
        self._under_way = _restart_under_way if under_way is None else under_way
        self._unaccepted = False
        self._task: asyncio.Task | None = None
        # A slow download must not hold up a stop: nobody waits for this thread, and what it leaves
        # half done is thrown away by the next one that does the same.
        self._worker: DaemonPool = DaemonPool(1, thread_name_prefix="program-layers")
        self._retry_at = 0.0
        self._copy_at = 0.0
        self._no_copy: str | None = None
        self._leave_at = 0.0

    def start(self) -> None:
        """Called once this service is ready, which is what the loader's count of failed starts waits for."""

        if self.layers.loader is None or self._task is not None:
            return
        self._task = asyncio.create_task(self._run(), name="program-layers")

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    async def _run(self) -> None:
        try:
            await asyncio.wrap_future(self._worker.submit(self._arrived))
        except Exception:  # noqa: BLE001 - layers never keep a ready service from working
            logger.exception("Program layers could not be settled at the start")
        while self.layers.available:
            try:
                await asyncio.wrap_future(self._worker.submit(self.look))
            except Exception:  # noqa: BLE001
                logger.exception("Looking for a program layer failed")
            await asyncio.sleep(_INTERVAL_SECONDS)

    def _arrived(self) -> None:
        self.layers.settle()
        self.layers.started()

    def look(self) -> None:
        """One round: read the index, leave what may not stay, keep the offered layer installed."""

        if self._change_was_cut_off():
            self._leave(None, "program-layer-cut-off", "its restart job ended before it was accepted")
            return
        if not self._wanted() and self.layers.active is None:
            return
        try:
            self.layers.refresh()
        except (LayerError, DependencyNetworkError, OSError, ValueError) as exc:
            logger.debug("The program layer index was not used: %s", exc)
        if (why := self.layers.must_leave()) is not None:
            self._leave(self.layers.way_back(), "withdrawn", why)
            return
        self._copy_the_database()
        if not self._wanted() or time.monotonic() < self._retry_at:
            return
        try:
            self.layers.index()
        except LayerError as exc:
            # As after a change of keys, until the next index: nothing is offered, and nothing has failed.
            logger.debug("No program layer is offered: %s", exc)
            return
        try:
            if name := self.layers.install_offered():
                logger.info("Program layer %s is installed and ready", name)
        except (LayerError, DependencyNetworkError, OSError) as exc:
            self._retry_at = time.monotonic() + _RETRY_SECONDS
            logger.warning("The offered program layer was not installed: %s", exc)

    def _change_was_cut_off(self) -> bool:
        """Whether this service was started on trial and nobody is left to accept it.

        Two rounds have to see it: a job that goes back says for a moment that
        it is over. The job is asked for first, since it accepts before it ends.
        """

        seen, self._unaccepted = self._unaccepted, not self._under_way() and self.layers.unaccepted()
        return seen and self._unaccepted

    def _leave(self, program: str | None, trigger: str, why: str) -> None:
        """Restart into `program`, or with None into the one every later start runs."""

        if time.monotonic() < self._leave_at:
            return
        logger.warning("Leaving program %s: %s", self.layers.active or "sealed", why)
        self._leave_at = time.monotonic() + _LEAVE_AGAIN_SECONDS
        result = self._change(program, trigger)
        if result.get("ok") is False:
            logger.warning("The program could not be left yet: %s", result.get("error") or result.get("message"))
        else:
            self._leave_at = time.monotonic() + _LEAVING_SECONDS

    def _copy_the_database(self) -> None:
        """The day's copy, which a layer needs before it may start."""

        from storage import daily_backup

        if daily_backup.has_copy_of(date.today()):
            daily_backup.keep_room()
            return
        if time.monotonic() < self._copy_at:
            return
        try:
            daily_backup.make_copy()
            self._no_copy = None
        except (daily_backup.DailyBackupError, OSError) as exc:
            self._copy_at = time.monotonic() + _RETRY_SECONDS
            # A disk that cannot clone says the same each time, and once is enough.
            logger.log(logging.DEBUG if str(exc) == self._no_copy else logging.WARNING, "No copy of the database today: %s", exc)
            self._no_copy = str(exc)


def _restart_under_way() -> bool:
    from vibe.restart_supervisor import restart_under_way

    return restart_under_way() is not None


def _request_change(program: str | None, why: str) -> dict[str, Any]:
    from vibe.program_layer_switch import request_change

    return request_change(program, why=why)
