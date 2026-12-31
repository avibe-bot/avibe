"""Scheduled task definition store (SQLite-backed with legacy JSON mirror support)."""

from __future__ import annotations

import json
import logging
import threading
from functools import wraps
from pathlib import Path
from typing import Any, Callable, Dict, Optional, TypeVar
from uuid import uuid4

from config import paths
from config.atomic_io import write_atomic
from core.read_attribution import track_read_op
from core.scheduled_tasks_models import (
    BINDING_FOLLOWS_SESSION_METADATA_KEY,
    BINDING_RECOVERY_METADATA_KEY,
    ORPHANED_RESERVATIONS_METADATA_KEY,
    ScheduledTask,
    TERMINAL_RUN_STATUSES,
    _PathSignature,
    _path_signature,
    _publish_task_definitions_updated,
    _utc_now_iso,
)
from storage.background_definitions import DefinitionReceipt, ResidentRows
from storage.background import (
    BOT_PAUSE,
    COMMAND_TIMED_OUT_METADATA_KEY,
    DefinitionWriteConflict,
    DefinitionWriteExpectation,
    SQLiteBackgroundTaskStore,
    TASK_LAST_RESULT_STATUS_METADATA_KEY,
    TASK_PAUSED_AFTER_CONSUMPTION,
    TASK_RETIREMENT_SCHEDULE_CONSUMED,
    TASK_RETIREMENT_SCHEDULE_MISSED,
    TaskScheduleRetired,
    compute_next_run_at,
    require_task_resumable,
    resolve_run_at,
    task_resume_block,
)

logger = logging.getLogger(__name__)

_TaskStoreResult = TypeVar("_TaskStoreResult")


def _serialize_task_mirror(
    method: Callable[..., _TaskStoreResult],
) -> Callable[..., _TaskStoreResult]:
    """Hold one mirror generation across each read-modify-write operation."""

    @wraps(method)
    def _locked(
        self: "ScheduledTaskStore",
        *args: Any,
        **kwargs: Any,
    ) -> _TaskStoreResult:
        with self._reload_lock:
            return method(self, *args, **kwargs)

    return _locked



class ScheduledTaskStore:
    def __init__(self, path: Optional[Path] = None):
        self.path = path or (paths.get_state_dir() / "scheduled_tasks.json")
        self._sqlite = SQLiteBackgroundTaskStore() if path is None else None
        self._signature: Optional[_PathSignature] = None
        # The published mirror and its generation, one tuple so a reader takes both at once.
        self._published: tuple[int, Dict[str, ScheduledTask]] = (0, {})
        #: Set when a failed write left this mirror INCOMPLETE, cleared by the reload
        #: that repairs it. See ``maybe_reload`` and ``_reload_after_lost_write``.
        self._reload_required = False
        self._resident_rows: list[tuple] | None = None
        self._reload_lock = threading.RLock()
        if self._sqlite is not None:
            self._sqlite.track_definition_changes()
        self.load()

    def load(self) -> None:
        with self._reload_lock:
            self._load_unlocked()

    def _load_unlocked(self) -> None:
        if self._sqlite is not None:
            with track_read_op("task_store_reload"):
                baseline = ResidentRows()
                self._tasks = {
                    item["id"]: ScheduledTask.from_dict(item)
                    # Consumed tasks (Run-derived outcome) are retired, not resident.
                    for item in self._sqlite.list_scheduled_tasks(include_retired=False, enrich=False, resident_rows=baseline)
                }
                self._resident_rows = baseline
            self._reload_required = False
            return
        if not self.path.exists():
            self._tasks = {}
            self._signature = None
            self._reload_required = False
            return
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.error("Failed to load scheduled tasks: %s", exc)
            self._tasks = {}
            self._signature = None
            return

        raw_tasks = payload.get("tasks", []) if isinstance(payload, dict) else []
        tasks: Dict[str, ScheduledTask] = {}
        for item in raw_tasks:
            if not isinstance(item, dict):
                continue
            task = ScheduledTask.from_dict(item)
            tasks[task.id] = task
        self._tasks = tasks
        self._signature = _path_signature(self.path)
        self._reload_required = False

    def maybe_reload(self) -> bool:
        """Refresh the mirror when the database changed -- or when WE know it is stale.

        HFR-277, the watch store's twin. ``PRAGMA data_version`` (the probe behind
        ``self._sqlite.maybe_reload``) only reports a COMMITTED write by another
        connection, and the write that drops an entry in ``_reload_after_lost_write``
        ROLLED BACK: data_version is unchanged, so every later call here saw "nothing
        changed" and the dropped definition stayed invisible in-process while its row sat
        enabled in SQLite. That is durable until a restart or an unrelated commit happens
        to bump the counter -- and ``reconcile_jobs`` schedules out of exactly this dict,
        so the task simply never fires again.

        ``_reload_required`` is the fix: an in-process flag, not a database column,
        because the state it records is a property of THIS mirror, not of the data. A
        restart reloads from SQLite anyway, so there is nothing for it to survive; making
        it durable would mean writing to the very database that was just proven
        unwritable. It is cleared only by the reload that repairs the mirror (``load``),
        so a reload that fails again keeps retrying on every later tick.

        A reload that fails after the probe reported a commit sets the same flag: the
        probe has consumed that commit, and without the flag a task created during a
        store outage stays invisible until some unrelated commit.
        """

        with self._reload_lock:
            return self._maybe_reload_unlocked()

    def _maybe_reload_unlocked(self) -> bool:
        if self._sqlite is not None:
            changed = self._sqlite.resident_changed("scheduled", self._resident_rows)
            if self._reload_required:
                try:
                    self.load()
                except Exception:
                    # Still unreachable. Keep the flag and the incomplete mirror, and
                    # report "nothing changed" -- the retry is the next tick's.
                    logger.exception(
                        "Could not reload scheduled tasks after a lost write; the live "
                        "store stays incomplete until a later attempt succeeds"
                    )
                    return False
                return True
            if changed:
                try:
                    self.load()
                except Exception:
                    self._reload_required = True
                    raise
            return changed
        signature = _path_signature(self.path)
        if signature == self._signature and not self._reload_required:
            return False
        self.load()
        return True

    def _save(self, tasks: Optional[Dict[str, ScheduledTask]] = None) -> None:
        """Write the file backend's mirror: ``tasks`` when a writer is about to publish
        them, else the published one."""

        if self._sqlite is not None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        ordered = sorted(
            (tasks if tasks is not None else self._tasks).values(),
            key=lambda item: (item.created_at, item.id),
        )
        payload = {"tasks": [task.to_dict() for task in ordered]}
        write_atomic(self.path, json.dumps(payload, indent=2))
        self._signature = _path_signature(self.path)

    # The mirror is PUBLISHED, never edited in place: a writer changes a private copy
    # (``_working_copy``), writes it, and only then swaps in a new dict
    # (``_publish``/``_unpublish``); a reload builds a new dict too. A reader therefore
    # takes no lock -- one dict reference is one consistent mirror -- so the controller
    # loop never waits behind a writer that holds ``_reload_lock`` across SQLite I/O
    # on a worker thread, and never sees an edit the database has not accepted.

    @property
    def _tasks(self) -> Dict[str, ScheduledTask]:
        return self._published[1]

    @_tasks.setter
    def _tasks(self, tasks: Dict[str, ScheduledTask]) -> None:
        # Every publication is a new generation, so a reader can tell which of two
        # mirrors it captured is newer, whatever order the captures complete in.
        self._resident_rows = None
        self._published = (self._published[0] + 1, tasks)

    def list_tasks(self) -> list[ScheduledTask]:
        return self.list_tasks_with_generation()[1]

    def list_tasks_with_generation(self) -> tuple[int, list[ScheduledTask]]:
        """The published mirror, sorted, with the generation it was published as."""

        generation, tasks = self._published
        return generation, sorted(tasks.values(), key=lambda item: (item.created_at, item.id))

    def get_task(self, task_id: str) -> Optional[ScheduledTask]:
        task = self._tasks.get(task_id)
        if task is None and self._sqlite is not None and not self._reload_required:
            # Retired definitions still own results, notices and user mutations.
            # Read them by primary key without growing the scheduling mirror.
            row = self._sqlite.get_definition_record("scheduled", task_id)
            if row is not None and row.get("retired_at") is not None:
                return ScheduledTask.from_dict(row)
        return task

    def _working_copy(self, task_id: str) -> Optional[ScheduledTask]:
        """A private copy of a published definition, for a writer to change."""

        task = self.get_task(task_id)
        return ScheduledTask.from_dict(task.to_dict()) if task is not None else None

    def _required_working_copy(self, task_id: str) -> ScheduledTask:
        task = self._working_copy(task_id)
        if task is None:
            raise KeyError(task_id)
        return task

    def _publish(self, task: ScheduledTask) -> None:
        if self._sqlite is not None and task.retired_at is not None:
            self._unpublish(task.id)
        else:
            self._tasks = {**self._tasks, task.id: task}

    def _unpublish(self, task_id: str) -> None:
        if task_id in self._tasks:
            self._tasks = {key: value for key, value in self._tasks.items() if key != task_id}

    def refresh_task(self, task_id: str) -> Optional[ScheduledTask]:
        """Reload and read one scheduler definition under the same mirror lock."""

        with self._reload_lock:
            self._maybe_reload_unlocked()
            return self._working_copy(task_id)

    def get_watch_definition(self, definition_id: str) -> Optional[Dict[str, Any]]:
        """The watch row for *definition_id*, or ``None`` when it is not a watch.

        ``get_task`` mirrors ``scheduled_task`` rows only, so a WATCH looked up
        through it reads as "no definition at all": no name, and no signal that
        ``vibe task …`` is the wrong vocabulary for it. Watches and tasks are both
        ``run_definitions`` rows and this store already holds the backend that reads
        them, so a caller that must describe whichever definition a run belongs to
        (the owed-failure-notice copy) can resolve either one without a second store.

        ``None`` on the file backend, which has no definition table to read.
        """

        identifier = str(definition_id or "").strip()
        if not identifier or self._sqlite is None:
            return None
        return self._sqlite.get_watch(identifier)

    @staticmethod
    def _read_state(task: ScheduledTask) -> DefinitionWriteExpectation:
        """The guarded state a full-row payload for ``task`` is derived from.

        Called BEFORE the mutation, because the in-memory task IS the read: every
        caller here loaded it from SQLite (``load`` / ``maybe_reload``), edits a few
        fields, and then writes every column back. ``deleted_at`` is not a field of
        ``ScheduledTask`` at all -- the store only ever lists live rows -- which is
        why the full-row write would otherwise resurrect a removed task.
        """

        return DefinitionWriteExpectation.from_read(
            session_id=task.session_id,
            enabled=task.enabled,
            deleted_at=None,
            metadata=task.metadata,
        )

    @property
    def sqlite_backend(self) -> Optional[SQLiteBackgroundTaskStore]:
        """The SQLite backend behind this store, or ``None`` for the file backend.

        The guard ``_write_task`` applies lives in SQLite; the file backend has no
        compare-and-set at all. Exposed so a caller can ask whether a guarded stamp and
        an outbox row can be committed together (HFR-269).
        """

        return self._sqlite

    @_serialize_task_mirror
    def _write_task(
        self,
        task: ScheduledTask,
        expect: DefinitionWriteExpectation,
        *,
        queued_run: Optional[dict[str, Any]] = None,
        repeat_failure_key: Optional[str] = None,
        expected_uncanceled_run_id: Optional[str] = None,
        expected_enabled_agent_id: Optional[str] = None,
        expected_reference_agent_id: Optional[str] = None,
        expected_schedule_generation: Optional[dict[str, str]] = None,
        expected_terminal_run_id: Optional[str] = None,
        retry_busy: bool = False,
        reset_clock: bool = False,
    ) -> bool:
        """Persist a whole task row; ``False`` means the guard refused the write.

        ``queued_run`` is an ``agent_runs`` outbox payload this write AUTHORISES; it is
        committed in the SAME transaction as the row (HFR-269), so a refusal or a
        failure leaves neither behind. Only the SQLite backend can do that, and passing
        one to the file backend is a caller bug -- see ``sqlite_backend``.

        On refusal the in-memory mirror is reloaded, so the store never keeps serving
        the mutated task that the database rejected -- and on a RAISED write too
        (HFR-272, the watch store's twin). A rolled-back transaction and a refused one
        leave the database in exactly the same place; only the ``False`` return was ever
        being handled, so a disk error or a locked database left every in-process reader
        (``reconcile_jobs`` schedules from this dict, ``_read_state`` derives the next
        compare-and-set's expectation from it) serving an edit that does not exist.
        """

        try:
            if self._sqlite is None:
                # The watch store's answer, replicated verbatim: REFUSE rather than
                # save-then-enqueue. A file-backed store cannot make the two writes one
                # decision at all, and a best-effort second write is exactly the
                # two-commits bug HFR-269 removed.
                if queued_run is not None:
                    raise ValueError(
                        "a file-backed scheduled task store cannot commit a queued run "
                        "with the task row"
                    )
                self._save({**self._tasks, task.id: task})
                self._publish(task)
                _publish_task_definitions_updated()
                return True
            receipt = DefinitionReceipt(task.id, "scheduled")
            baseline, self._resident_rows = self._resident_rows, None
            if queued_run is None and repeat_failure_key is None:
                landed = self._sqlite.upsert_scheduled_task(
                    task.to_dict(),
                    receipt=receipt,
                    expect=expect,
                    expected_enabled_agent_id=expected_enabled_agent_id,
                    expected_reference_agent_id=expected_reference_agent_id,
                    expected_schedule_generation=expected_schedule_generation,
                    expected_terminal_run_id=expected_terminal_run_id,
                    retry_busy=retry_busy,
                    reset_clock=reset_clock or (expect.enabled and not task.enabled and task.schedule_type == "cron"),
                )
            else:
                # No agent-guard kwargs: the only caller that passes a queued run is
                # ``mark_task_result``, which never passes them either.
                landed = self._sqlite.upsert_scheduled_task_with_queued_run(
                    task.to_dict(),
                    receipt=receipt,
                    expect=expect,
                    run_payload=queued_run,
                    **({"repeat_failure_key": repeat_failure_key} if repeat_failure_key is not None else {}),
                    expected_uncanceled_run_id=expected_uncanceled_run_id,
                    expected_schedule_generation=expected_schedule_generation,
                    expected_terminal_run_id=expected_terminal_run_id,
                )
        except Exception:
            self._reload_after_lost_write(task.id)
            raise
        if not landed:
            self._reload_after_lost_write(task.id)
            return False
        try:
            if not receipt.captured:
                self._publish(task)
            elif receipt.row is None:
                self._unpublish(task.id)
            else:
                item = self._sqlite.resident_definition(receipt.row, self._sqlite._scheduled_task_from_row)
                self._publish(ScheduledTask.from_dict(item))
            # Publish the generation/dict pair first: its setter invalidates the old baseline.
            if not self._reload_required:
                self._resident_rows = receipt.patch(baseline)
        except Exception:
            # A committed outbox row must not be replayed on conversion failure.
            self._reload_after_lost_write(task.id)
        _publish_task_definitions_updated()
        return True

    def _reload_after_lost_write(self, task_id: str) -> None:
        """Drop a mirror entry the database did not accept, reloading if it can.

        The watch store's twin, and for the same reason: the reload can fail too, and a
        missing definition is a safer thing for the scheduler to act on than a mutated
        one that was never stored. ``maybe_reload`` restores it once the database is
        reachable again -- which it can only do because dropping the entry also marks
        the mirror as needing an UNCONDITIONAL reload (HFR-277). The failed write rolled
        back, so ``PRAGMA data_version`` never moved and the probe alone would report
        "nothing changed" forever.
        """

        try:
            self.load()
        except Exception:
            logger.exception(
                "Could not reload scheduled tasks after a failed write; dropping the "
                "stale mirror entry for %s",
                task_id,
            )
            self._unpublish(task_id)
            self._signature = None
            self._reload_required = True

    @_serialize_task_mirror
    def upsert_task(
        self,
        task: ScheduledTask,
        *,
        expected_enabled_agent_id: Optional[str] = None,
        expected_reference_agent_id: Optional[str] = None,
    ) -> ScheduledTask:
        """Create or adopt a whole task row (unguarded: the payload is not a re-read).

        The mirror rolls back with the write here too (HFR-275, the watch store's twin).
        This is the one entry point that can add an id the database has never seen, and a
        phantom is worse than a stale edit: ``reconcile_jobs`` would SCHEDULE a task whose
        creation the caller was told had FAILED and fire its prompt into a channel, with
        no durable row to stop it and nothing to reload it away.
        """

        task.updated_at = _utc_now_iso()
        try:
            if self._sqlite is not None:
                # No ``expect``: this is the create/adopt entry point (``add_task``),
                # where the payload is not derived from a stored row.
                self._sqlite.upsert_scheduled_task(
                    task.to_dict(),
                    expected_enabled_agent_id=expected_enabled_agent_id,
                    expected_reference_agent_id=expected_reference_agent_id,
                )
                if expected_reference_agent_id is not None:
                    self.load()
                    _publish_task_definitions_updated()
                    return self._required_working_copy(task.id)
                self._publish(task)
                _publish_task_definitions_updated()
                return task
            self._save({**self._tasks, task.id: task})
        except Exception:
            self._reload_after_lost_write(task.id)
            raise
        self._publish(task)
        _publish_task_definitions_updated()
        return task

    def add_task(
        self,
        *,
        name: Optional[str] = None,
        session_key: str,
        session_id: Optional[str] = None,
        prompt: str,
        schedule_type: str,
        agent_name: Optional[str] = None,
        session_policy: Optional[str] = None,
        post_to: Optional[str] = None,
        deliver_key: Optional[str] = None,
        cwd: Optional[str] = None,
        cron: Optional[str] = None,
        run_at: Optional[str] = None,
        timezone_name: str,
        shell_command: Optional[str] = None,
        command: Optional[list[str]] = None,
        timeout_seconds: Optional[float] = None,
        metadata: Optional[dict[str, Any]] = None,
        expected_enabled_agent_id: Optional[str] = None,
        expected_reference_agent_id: Optional[str] = None,
        user_context: Any = None,
    ) -> ScheduledTask:
        from core.vibe_agents import ensure_agent_name_access
        from storage.resource_access_service import (
            ensure_harness_definition_write,
            metadata_with_resource_user_context,
        )

        ensure_harness_definition_write(user_context)
        ensure_agent_name_access(agent_name, user_context=user_context)
        metadata = metadata_with_resource_user_context(metadata, user_context)
        DefinitionWriteExpectation().preserve_bot_state(metadata)
        task = ScheduledTask(
            id=uuid4().hex[:12],
            name=name,
            session_key=session_key,
            session_id=session_id,
            prompt=prompt,
            schedule_type=schedule_type,
            agent_name=agent_name,
            session_policy=session_policy or ("existing" if session_id or session_key else None),
            post_to=post_to,
            deliver_key=deliver_key,
            cwd=cwd,
            cron=cron,
            run_at=run_at,
            timezone=timezone_name,
            metadata=metadata,
            shell_command=shell_command,
            command=command,
            timeout_seconds=timeout_seconds,
        )
        return self.upsert_task(
            task,
            expected_enabled_agent_id=expected_enabled_agent_id,
            expected_reference_agent_id=expected_reference_agent_id,
        )

    @_serialize_task_mirror
    def remove_task(self, task_id: str) -> bool:
        """Delete a task; the mirror rolls back with the delete (HFR-275).

        The safer direction of the same class -- an entry dropped here reads as "gone"
        and stops the schedule -- but silently, and NOT self-healing: with the row still
        there and unchanged, ``maybe_reload`` sees no external write, so the task the user
        was told could not be deleted just stops firing until the process restarts.
        """

        if self.get_task(task_id) is None:
            return False
        try:
            if self._sqlite is not None:
                self._sqlite.remove_task(task_id)
                self._unpublish(task_id)
                _publish_task_definitions_updated()
                return True
            self._save({key: value for key, value in self._tasks.items() if key != task_id})
        except Exception:
            self._reload_after_lost_write(task_id)
            raise
        self._unpublish(task_id)
        _publish_task_definitions_updated()
        return True

    @_serialize_task_mirror
    def set_enabled(self, task_id: str, enabled: bool) -> ScheduledTask:
        task = self._required_working_copy(task_id)
        if enabled and not task.enabled:
            require_task_resumable(
                task_id,
                metadata=task.metadata,
                session_id=task.session_id,
                schedule_type=task.schedule_type,
                retired_at=task.retired_at,
            )
        expect = self._read_state(task)
        task.enabled = enabled
        task.metadata = dict(task.metadata or {})
        task.metadata.pop(BOT_PAUSE, None)
        if not enabled and task.retirement_reason == TASK_RETIREMENT_SCHEDULE_CONSUMED:
            task.metadata[TASK_PAUSED_AFTER_CONSUMPTION] = "paused"
        task.updated_at = _utc_now_iso()
        if not self._write_task(task, expect, reset_clock=enabled and not expect.enabled):
            # A pause/resume that lost to a teardown must not be reported as applied:
            # this write also restores ``last_error`` and ``session_id`` from the stale
            # mirror, so letting it "succeed" would erase the reclaim's pause reason.
            raise DefinitionWriteConflict(task_id, definition_type="scheduled task")
        return task

    @_serialize_task_mirror
    def rebind_session(self, task_id: str, session_id: str, *, follows_session: bool = False) -> None:
        """Host recovery changes the binding, retaining authenticated metadata.

        ``follows_session`` is a reset rebind's recorded choice: the definition follows
        its rebound session's Agent from now on, so its own Agent pin is dropped and the
        marker that keeps an unrelated edit from re-pinning it is set. Applied to the
        store's copy in the same write as the binding, so neither lands without the other.
        """

        task = self._required_working_copy(task_id)
        expect = self._read_state(task)
        task.session_id = session_id
        if follows_session:
            task.metadata = {
                **(task.metadata if isinstance(task.metadata, dict) else {}),
                BINDING_FOLLOWS_SESSION_METADATA_KEY: True,
            }
            task.agent_name = None
        task.updated_at = _utc_now_iso()
        if not self._write_task(task, expect):
            raise DefinitionWriteConflict(task_id, definition_type="scheduled task")

    @_serialize_task_mirror
    def update_task(
        self,
        task_id: str,
        *,
        name: Optional[str],
        session_key: str,
        prompt: str,
        schedule_type: str,
        post_to: Optional[str],
        deliver_key: Optional[str],
        cron: Optional[str],
        run_at: Optional[str],
        timezone_name: str,
        session_id: Optional[str] = None,
        agent_name: Optional[str] = None,
        session_policy: Optional[str] = None,
        cwd: Optional[str] = None,
        update_cwd: bool = False,
        shell_command: Optional[str] = None,
        command: Optional[list[str]] = None,
        timeout_seconds: Optional[float] = None,
        update_command_fields: bool = False,
        metadata: Optional[dict[str, Any]] = None,
        expected_state: DefinitionWriteExpectation | None = None,
        expected_enabled_agent_id: Optional[str] = None,
        expected_reference_agent_id: Optional[str] = None,
        user_context: Any = None,
    ) -> ScheduledTask:
        from core.vibe_agents import ensure_agent_name_access
        from storage.resource_access_service import (
            ensure_harness_definition_write,
            metadata_with_resource_user_context,
        )

        ensure_harness_definition_write(user_context)
        ensure_agent_name_access(agent_name, user_context=user_context)
        task = self._required_working_copy(task_id)
        # A retired definition is reread instead of cached. The resolved update
        # payload still belongs to the caller's original read, not this newer row.
        expect = expected_state or self._read_state(task)
        previous_schedule = (task.schedule_type, task.run_at, task.timezone)
        consumed_only = (
            task.schedule_type == "at" and not task.enabled and task.retired_at
            and task.retirement_reason == TASK_RETIREMENT_SCHEDULE_CONSUMED
            and not task.metadata.get(TASK_PAUSED_AFTER_CONSUMPTION)
            and not task_resume_block(task.metadata, task.session_id)
        )
        task.name = name
        task.session_key = session_key
        task.session_id = session_id
        task.prompt = prompt
        task.schedule_type = schedule_type
        task.agent_name = agent_name
        if session_policy is None:
            session_policy = task.session_policy or ("existing" if session_id or session_key else None)
        task.session_policy = session_policy
        task.post_to = post_to
        task.deliver_key = deliver_key
        if update_cwd:
            task.cwd = cwd
        task.cron = cron
        task.run_at = run_at
        task.timezone = timezone_name
        # Changing a one-shot schedule creates a new lifecycle. The previous
        # terminal fact remains in Run history but cannot own the new instant.
        schedule_changed = (schedule_type, run_at, timezone_name) != previous_schedule
        if schedule_changed and previous_schedule[0] == schedule_type == "at" and task.retired_at:
            # A different display zone (or ISO spelling) is not a new fire.
            try:
                same_instant = (
                    resolve_run_at(previous_schedule[1], previous_schedule[2]).timestamp()
                    == resolve_run_at(run_at, timezone_name).timestamp()
                )
            except (ValueError, TypeError, KeyError):
                pass  # Permit replacement of an invalid legacy schedule.
            else:
                if same_instant:
                    # The consuming Run owns the original strings as well as the instant.
                    # Do not invalidate its queued execution, terminal stamp, or history.
                    raise TaskScheduleRetired(task.id)
        if schedule_changed:
            if consumed_only and (schedule_type, run_at) != previous_schedule[:2] and compute_next_run_at(
                enabled=True, schedule_type=schedule_type, cron=cron, run_at=run_at, timezone_name=timezone_name,
            ):
                task.enabled = True
            task.retired_at = None
            task.retirement_reason = None
            task.last_run_id = None
        if update_command_fields:
            # Gated like ``cwd``: an edit that says nothing about the command must not
            # clear it, and ``last_exit_code`` is runtime state no edit ever rewrites.
            task.shell_command = shell_command
            task.command = command
            task.timeout_seconds = timeout_seconds
        task.metadata = metadata_with_resource_user_context(
            metadata if metadata is not None else task.metadata,
            user_context,
        )
        expect.preserve_bot_state(task.metadata)
        if schedule_changed:
            task.metadata.pop(TASK_PAUSED_AFTER_CONSUMPTION, None)
        task.updated_at = _utc_now_iso()
        if not self._write_task(
            task,
            expect,
            expected_enabled_agent_id=expected_enabled_agent_id,
            expected_reference_agent_id=expected_reference_agent_id,
            reset_clock=True,
        ):
            # The edit did NOT land, and its payload would have restored the Session
            # binding, enabled state and reclaim snapshot the teardown just changed.
            # Raising is the contract: ``cmd_task_update`` prints an error and exits
            # non-zero instead of echoing a task the database never accepted.
            raise DefinitionWriteConflict(task_id, definition_type="scheduled task")
        if expected_reference_agent_id is not None:
            self.load()
            return self._required_working_copy(task_id)
        return task

    @_serialize_task_mirror
    def retire_missed_one_shot(
        self,
        task_id: str,
        *,
        expected_run_at: str,
        expected_timezone: str,
        expected_updated_at: str,
    ) -> bool:
        """Retire the exact one-shot schedule APScheduler reported missed."""

        task = self._working_copy(task_id)
        if (
            task is None
            or not task.enabled
            or task.schedule_type != "at"
            or task.retired_at is not None
            or task.run_at != expected_run_at
            or task.timezone != expected_timezone
            or task.updated_at != expected_updated_at
        ):
            return False
        if self._sqlite is not None:
            landed = self._sqlite.retire_missed_one_shot(
                task_id,
                expected_run_at=expected_run_at,
                expected_timezone=expected_timezone,
                expected_updated_at=expected_updated_at,
            )
            if landed:
                self.load()
            return landed
        task.enabled = False
        task.retired_at = _utc_now_iso()
        task.retirement_reason = TASK_RETIREMENT_SCHEDULE_MISSED
        task.last_run_at = None
        task.last_run_id = None
        task.last_error = None
        task.last_exit_code = None
        task.metadata.pop(COMMAND_TIMED_OUT_METADATA_KEY, None)
        task.metadata.pop(TASK_LAST_RESULT_STATUS_METADATA_KEY, None)
        task.updated_at = task.retired_at
        self._save({**self._tasks, task.id: task})
        self._publish(task)
        return True

    @_serialize_task_mirror
    def record_binding_recovery(
        self,
        task_id: str,
        payload: dict[str, Any],
        *,
        binding_notice: Optional[dict[str, Any]] = None,
    ) -> bool:
        """Durably stamp what was done about a broken session binding.

        Written through the store (not by mutating a task the next
        ``maybe_reload`` may replace) because it is what makes the notification
        once-per-transition instead of once-per-fire. When a successful rebind
        needs its own notice, both rows commit in one SQLite transaction: a failed
        notice write therefore cannot leave a marker that suppresses every retry.
        """

        self.maybe_reload()
        task = self._working_copy(task_id)
        if task is None:
            return False
        expect = self._read_state(task)
        metadata = dict(task.metadata or {})
        metadata[BINDING_RECOVERY_METADATA_KEY] = dict(payload)
        task.metadata = metadata
        task.updated_at = _utc_now_iso()
        # A runtime stamp, not a user action: a lost write is reported by the return
        # value (the caller already treats ``False`` as "nothing recorded") rather than
        # by an exception through the fire path.
        if self._sqlite is not None and binding_notice is not None:
            try:
                landed = self._sqlite.upsert_scheduled_task_with_binding_notice(
                    task.to_dict(),
                    expect=expect,
                    notice=binding_notice,
                )
            except Exception:
                self._reload_after_lost_write(task.id)
                raise
            if landed:
                self._publish(task)
                return True
            self.load()
            return False
        return self._write_task(task, expect)

    @_serialize_task_mirror
    def list_orphaned_reservations(self, task_id: str) -> list[dict[str, Any]]:
        """The reserved sessions recorded against ``task_id`` that were never given back."""

        task = self.get_task(task_id)
        if task is None or not isinstance(task.metadata, dict):
            return []
        entries = task.metadata.get(ORPHANED_RESERVATIONS_METADATA_KEY)
        if not isinstance(entries, list):
            return []
        return [dict(entry) for entry in entries if isinstance(entry, dict)]

    @_serialize_task_mirror
    def record_orphaned_reservations(self, task_id: str, entries: list[dict[str, Any]]) -> bool:
        """Durably record (or clear) the reservations this definition could not release.

        HFR-276. Written through the store, from a FRESH read, for the same reason
        ``record_binding_recovery`` is: the caller reaches here on a path where the
        previous full-row write was already refused, so the mirror it holds is stale
        and ``_write_task`` has since reloaded the cache. Deriving the expectation from
        the reloaded row is what makes this write land in the very race that produced
        the orphan, instead of being refused by the same teardown twice.

        ``False`` means nothing was recorded -- the definition was removed, or a second
        teardown refused this write too -- and the caller MUST consume it: the whole
        point of the record is that the id is otherwise unrecoverable, so silently
        losing it is the same defect one layer further in.
        """

        self.maybe_reload()
        task = self._working_copy(task_id)
        if task is None:
            return False
        expect = self._read_state(task)
        metadata = dict(task.metadata or {})
        if entries:
            metadata[ORPHANED_RESERVATIONS_METADATA_KEY] = [dict(entry) for entry in entries]
        else:
            metadata.pop(ORPHANED_RESERVATIONS_METADATA_KEY, None)
        task.metadata = metadata
        task.updated_at = _utc_now_iso()
        return self._write_task(task, expect)

    @_serialize_task_mirror
    def mark_task_result(
        self,
        task_id: str,
        *,
        error: Optional[str],
        disable_one_shot: bool = True,
        expected_binding: Optional[tuple[Optional[str], str, str]] = None,
        exit_code: Optional[int] = None,
        records_command_outcome: bool = False,
        timed_out: bool = False,
        repeat_failure_key: Optional[str] = None,
        result_status: Optional[str] = None,
        queued_run: Optional[dict[str, Any]] = None,
        expected_uncanceled_run_id: Optional[str] = None,
        expected_schedule_generation: Optional[dict[str, str]] = None,
        expected_terminal_run_id: Optional[str] = None,
        expected_non_owner_retired_one_shot: Optional[
            DefinitionWriteExpectation
        ] = None,
        retry_busy: bool = False,
    ) -> bool:
        """Stamp a fire's outcome; ``False`` means the store refused the write.

        ``queued_run`` is the outbox row this stamp AUTHORISES -- today the
        ``--on-failure agent`` escalation turn. Passing it makes the stamp and the turn
        ONE transaction (HFR-269): both land or neither does, so no teardown can commit
        between them and a failed one-shot ``at`` task cannot be disabled while losing
        the report that explains why.

        ``records_command_outcome`` marks the ONE stamp that is a command fire's own
        result, and it is what makes ``exit_code`` authoritative in both directions --
        see the write below.

        ``result_status`` is the existing terminal Run verdict when this stamp is a
        projection from that ledger. It is stored in definition metadata so read
        surfaces never have to recover cancellation from localized ``error`` text.

        ``expected_uncanceled_run_id`` re-asserts, inside that same transaction, that
        the fire being stamped has not been stopped -- see
        ``upsert_scheduled_task_with_queued_run``. Only meaningful alongside
        ``queued_run``, because it exists to stop a stopped run queuing an Agent turn.

        ``expected_non_owner_retired_one_shot`` is the binding authority captured
        before a marker-less manual or legacy Run started. Its presence means the Run
        owns only its history and optional escalation outbox row, even if the user has
        replaced the retired schedule before this result arrives.
        """

        self.maybe_reload()
        task = self._working_copy(task_id)
        if task is None:
            return False
        non_owner_expectation = expected_non_owner_retired_one_shot
        if non_owner_expectation is None and (
            expected_schedule_generation is None
            and task.schedule_type == "at"
            and task.retired_at is not None
        ):
            non_owner_expectation = self._read_state(task)
        if non_owner_expectation is not None:
            # A manual or legacy Run can still settle after a one-shot retires, but
            # without the immutable consumed-generation marker it owns only its Run
            # history. Keep every terminal definition fact byte-for-byte unchanged.
            if queued_run is None:
                return True
            if self._sqlite is None:
                raise ValueError(
                    "a file-backed scheduled task store cannot atomically enqueue "
                    "a task escalation"
                )
            try:
                landed = self._sqlite.enqueue_task_escalation_without_definition_write(
                    task.id,
                    expect=non_owner_expectation,
                    expected_session_key=(
                        expected_binding[1]
                        if expected_binding is not None
                        else task.session_key
                    ),
                    run_payload=queued_run,
                    expected_uncanceled_run_id=str(expected_uncanceled_run_id or ""),
                )
            finally:
                # A replacement may have committed after maybe_reload() above. The
                # caller reconciles physical jobs immediately after this result.
                try:
                    self.load()
                except Exception:
                    # The outbox may already be committed. A mirror refresh is
                    # not transaction failure and must never authorize replay.
                    self._unpublish(task.id)
                    self._signature = None
                    self._reload_required = True
                    logger.exception("Failed to reload task %s after escalation stamp", task.id)
            return landed
        if expected_binding is not None and (
            task.session_id,
            task.session_key,
            task.schedule_type,
        ) != expected_binding:
            return False
        if expected_schedule_generation is not None:
            if (
                expected_terminal_run_id is None
                or task.schedule_type != "at"
                or task.enabled
                or task.run_at != expected_schedule_generation["run_at"]
                or task.timezone != expected_schedule_generation["timezone"]
                or task.retired_at != expected_schedule_generation["retired_at"]
                or task.retirement_reason != TASK_RETIREMENT_SCHEDULE_CONSUMED
                or task.last_run_id != expected_terminal_run_id
            ):
                return False
        expect = self._read_state(task)
        task.last_run_at = _utc_now_iso()
        task.last_error = error
        normalized_result_status = str(result_status or "").strip()
        if normalized_result_status in TERMINAL_RUN_STATUSES:
            task.metadata = {
                **(task.metadata if isinstance(task.metadata, dict) else {}),
                TASK_LAST_RESULT_STATUS_METADATA_KEY: normalized_result_status,
            }
        elif (
            isinstance(task.metadata, dict)
            and TASK_LAST_RESULT_STATUS_METADATA_KEY in task.metadata
        ):
            task.metadata = dict(task.metadata)
            task.metadata.pop(TASK_LAST_RESULT_STATUS_METADATA_KEY, None)
        if records_command_outcome:
            # A COMMAND FIRE'S OWN STAMP OWNS THIS COLUMN, ``None`` included. A fire
            # that never reached a process -- a working directory that vanished, a
            # supervisor that died during startup -- has no status of its own, and
            # leaving the previous fire's code on the row made every surface report
            # "exited 7" beside a failure that ran no command. The notice already
            # refuses to print an exit code it does not have; the row must refuse to
            # keep one it no longer has.
            task.last_exit_code = int(exit_code) if exit_code is not None else None
            # AND WHETHER THE SCHEDULER IS WHY IT STOPPED, which the code cannot say on
            # its own: the runner reports its own timeout as 124, and a command that
            # wraps itself in ``timeout`` reports a real one as 124 too. Written on
            # every command stamp, both values, so a fire that did NOT time out
            # positively clears the previous fire's claim that one did.
            task.metadata = {
                **(task.metadata if isinstance(task.metadata, dict) else {}),
                COMMAND_TIMED_OUT_METADATA_KEY: bool(timed_out),
            }
        elif exit_code is not None:
            # A stamp from any other lane reports the code only when it has one: a
            # message task has none and must never blank what a command fire of the
            # same definition recorded.
            task.last_exit_code = int(exit_code)
        # SQLite one-shots retire in the scheduler enqueue transaction, tied to
        # the exact run_at/timezone that was consumed. A result arriving after
        # the user replaces and resumes that schedule must not disable the new
        # lifecycle. The legacy file backend has no atomic enqueue boundary, so
        # it retains its result-time transition for compatibility.
        if disable_one_shot and task.enabled and task.schedule_type == "at" and self._sqlite is None:
            task.enabled = False
            if task.retired_at is None:
                task.retired_at = _utc_now_iso()
                task.retirement_reason = TASK_RETIREMENT_SCHEDULE_CONSUMED
        task.updated_at = _utc_now_iso()
        # Same reasoning as ``record_binding_recovery``, and the same reason it must be
        # guarded: this payload carries the mirror's ``session_id`` and ``enabled``, so
        # a run result landing after a ``/new`` reclaim would re-enable the definition
        # and re-point it at the session the reclaim just tore down.
        return self._write_task(
            task,
            expect,
            queued_run=queued_run,
            repeat_failure_key=repeat_failure_key,
            expected_uncanceled_run_id=expected_uncanceled_run_id,
            expected_schedule_generation=expected_schedule_generation,
            expected_terminal_run_id=expected_terminal_run_id,
            retry_busy=retry_busy,
        )

    @_serialize_task_mirror
    def suspend_task(self, task_id: str, *, error: str) -> bool:
        """Atomically disable a definition before an unsafe execution boundary."""

        self.maybe_reload()
        task = self._working_copy(task_id)
        if task is None:
            return False
        expect = self._read_state(task)
        task.enabled = False
        if task.retirement_reason == TASK_RETIREMENT_SCHEDULE_CONSUMED:
            task.metadata[TASK_PAUSED_AFTER_CONSUMPTION] = "paused"
        task.last_run_at = _utc_now_iso()
        task.last_error = error
        task.updated_at = _utc_now_iso()
        return self._write_task(task, expect)

