"""Task execution request and run ledger store (SQLite and file-backed compatibility)."""

from __future__ import annotations

import json
import logging
import os
import threading
from pathlib import Path
from typing import Any, Callable, Collection, Optional, Sequence
from uuid import uuid4

from config import paths
from config.atomic_io import write_atomic
from core.run_settlement import (
    RUN_INTERRUPTION_REASONS,
    SETTLED_BY_RESTARTED,
    SETTLED_BY_STOPPED,
    SETTLEMENT_I18N_KEYS,
    SETTLEMENT_TERMINAL_STATUS,
)
from core.scheduled_tasks_models import (
    AGENT_RUN_DELIVERY_INTENT_METADATA_KEY,
    AGENT_RUN_DELIVERY_STEER,
    ScheduledTask,
    TERMINAL_RUN_STATUSES,
    TaskExecutionRequest,
    _DirectoryEntrySignature,
    _directory_entry_signature,
    _normalize_file_run_status,
    _normalize_requested_run_status,
    _run_file_state_for_status,
    _utc_now_iso,
    command_snapshot,
    normalize_agent_run_delivery_intent,
)
from storage.background import (
    CALLBACK_TERMINAL_TURN_ID_METADATA_KEY,
    COMMAND_SNAPSHOT_METADATA_KEY,
    COMMAND_TIMED_OUT_METADATA_KEY,
    COMMAND_WORKER_METADATA_KEY,
    EXECUTION_RUN_TYPES,
    SQLiteBackgroundTaskStore,
    SweptRun,
    TASK_FAILURE_OWNER_KEY,
    WATCH_HOOK_OUTCOME_METADATA_KEY,
    WATCH_INFORMATIONAL_HOOKS,
    snapshot_task_failure_owner,
)
from storage.pagination import PageRequest, PageResult, page_sequence
from storage.task_recovery import CronFire, run_id as cron_run_id
from vibe.i18n import t as i18n_t

logger = logging.getLogger(__name__)


class TaskExecutionStore:
    def __init__(self, root: Optional[Path] = None, *, read_only: bool = False):
        if read_only and root is not None:
            raise ValueError("read_only requires the SQLite backend")
        self.root = root or (paths.get_state_dir() / "task_requests")
        self._sqlite = (
            SQLiteBackgroundTaskStore(read_only=True)
            if read_only else SQLiteBackgroundTaskStore() if root is None else None
        )
        self.pending_dir = self.root / "pending"
        self.processing_dir = self.root / "processing"
        self.completed_dir = self.root / "completed"
        self._file_enqueue_lock = threading.Lock()
        #: Sessions whose running Turn only waits for its engine: a Task that waits there leaves out its next ticks.
        self.resting_sessions: Callable[[], Collection[str]] = tuple
        self._ensure_dirs()
        self._signature = self._state_signature()

    @property
    def sqlite_backend(self) -> Optional[SQLiteBackgroundTaskStore]:
        """The SQLite backend behind this store, or ``None`` for the file backend.

        Exposed so a caller that must commit an outbox row TOGETHER with another
        write can find out whether the two live in one database (HFR-269). The file
        backend keeps runs in a directory of JSON files and can share a transaction
        with nothing.
        """

        return self._sqlite

    def _ensure_dirs(self) -> None:
        if self._sqlite is not None:
            return
        self.pending_dir.mkdir(parents=True, exist_ok=True)
        self.processing_dir.mkdir(parents=True, exist_ok=True)
        self.completed_dir.mkdir(parents=True, exist_ok=True)

    def _state_signature(self) -> tuple[_DirectoryEntrySignature, ...] | None:
        if self._sqlite is not None:
            return None
        return (
            _directory_entry_signature(self.pending_dir),
            _directory_entry_signature(self.processing_dir),
            _directory_entry_signature(self.completed_dir),
        )

    def maybe_reload(self) -> bool:
        if self._sqlite is not None:
            return self._sqlite.maybe_reload()
        signature = self._state_signature()
        if signature == self._signature:
            return False
        self._signature = signature
        return True

    def _request_path(self, request_id: str, *, state: str) -> Path:
        directory = {
            "pending": self.pending_dir,
            "processing": self.processing_dir,
            "completed": self.completed_dir,
        }[state]
        return directory / f"{request_id}.json"

    def recover_processing(
        self,
        *,
        interruption_error: Optional[str] = None,
        interrupt_reason: str = SETTLED_BY_RESTARTED,
        cancellation_error: Optional[str] = None,
    ) -> None:
        """Settle the fires a dead service left ``running``.

        A fire that still carries a ``command_worker`` record is left ``running``:
        that record is the last name anyone has for a process this start could not
        prove dead, and it is readable only while the row is ``running``. Settling it
        would leave a backup or deployment running with nothing able to find it, so
        the row waits for the next start to retry -- bounded by
        ``_retain_unreaped_command_worker``, which stops re-stamping after
        ``_MAX_COMMAND_WORKER_REAP_ATTEMPTS``.
        """

        interruption_error = interruption_error or i18n_t(
            SETTLEMENT_I18N_KEYS[interrupt_reason],
            "en",
        )
        cancellation_error = cancellation_error or i18n_t(
            SETTLEMENT_I18N_KEYS[SETTLED_BY_STOPPED],
            "en",
        )
        if self._sqlite is not None:
            self._sqlite.recover_processing_runs(
                interruption_error=interruption_error,
                interrupt_reason=interrupt_reason,
                cancellation_error=cancellation_error,
            )
            return
        self._ensure_dirs()
        for path in self.processing_dir.glob("*.json"):
            pending_path = self.pending_dir / path.name
            completed_path = self.completed_dir / path.name
            if pending_path.exists():
                path.unlink(missing_ok=True)
                continue
            if completed_path.exists():
                path.unlink(missing_ok=True)
                continue
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                payload = {}
            stored_metadata = payload.get("metadata") if isinstance(payload, dict) else None
            if isinstance(stored_metadata, dict) and stored_metadata.get(
                COMMAND_WORKER_METADATA_KEY
            ):
                # Same rule as the SQLite pass: a surviving worker record means a
                # process this start could not prove dead, and this file is the only
                # place its identity is written. Requeuing is no safer than settling --
                # it would run the command again alongside the one still running.
                continue
            if not isinstance(payload, dict) or not payload.get("pid"):
                path.replace(pending_path)
                continue
            self._settle_processing_file(
                path,
                payload,
                interruption_error=interruption_error,
                cancellation_error=cancellation_error,
                interrupt_reason=interrupt_reason,
            )

    def _settle_processing_file(
        self,
        path: Path,
        payload: dict[str, Any],
        *,
        interruption_error: str,
        cancellation_error: str,
        interrupt_reason: str,
    ) -> str:
        """Write one processing file out to ``completed`` as a result-less terminal.

        The file store's only settlement primitive, shared by the startup pass above and
        the per-run settle below so that both write the same row. A cancel the user
        already requested wins the status and the reason: they asked before the service
        could answer, and the answer never came.
        """

        now = _utc_now_iso()
        metadata = payload.get("metadata")
        canceled = bool(payload.get("cancel_requested"))
        status = "canceled" if canceled else "failed"
        payload.update(
            {
                "status": status,
                "ok": False,
                "error": cancellation_error if canceled else interruption_error,
                "completed_at": now,
                "updated_at": now,
                "metadata": {
                    **(metadata if isinstance(metadata, dict) else {}),
                    "interrupt_reason": SETTLED_BY_STOPPED if canceled else interrupt_reason,
                },
            }
        )
        write_atomic(self.completed_dir / path.name, json.dumps(payload, indent=2))
        path.unlink(missing_ok=True)
        return status

    def settle_recovered_run(
        self,
        run_id: str,
        *,
        interruption_error: str,
        cancellation_error: str,
        interrupt_reason: str = SETTLED_BY_RESTARTED,
    ) -> Optional[str]:
        """Terminalize the ONE run whose retained worker has just been proven dead.

        ``recover_processing`` settles a whole start's worth of rows and deliberately
        steps over any row that still names a worker; this settles the single row whose
        worker was proven dead later, mid-life, once closing it can no longer orphan
        anything. Both backends answer, because the leak is the same on both: a run left
        ``running`` for a command that is long over, until some later start notices.

        Returns the status written, or ``None`` when nothing was: the SQLite write is
        status-scoped, and on the file store the processing file may already be gone.
        """

        if self._sqlite is not None:
            return self.settle_without_result(
                run_id,
                terminal_status=SETTLEMENT_TERMINAL_STATUS.get(interrupt_reason, "failed"),
                error=interruption_error,
                metadata={"interrupt_reason": interrupt_reason},
            )
        processing_path = self._request_path(run_id, state="processing")
        try:
            payload = json.loads(processing_path.read_text(encoding="utf-8"))
        except Exception:
            return None
        if not isinstance(payload, dict):
            return None
        return self._settle_processing_file(
            processing_path,
            payload,
            interruption_error=interruption_error,
            cancellation_error=cancellation_error,
            interrupt_reason=interrupt_reason,
        )

    def mark_execution_started(self, request_id: str, *, awaiting_delivery: bool = False) -> bool:
        """Persist the boundary between a bare claim and executing its coroutine."""

        now = _utc_now_iso()
        if self._sqlite is not None:
            return self._sqlite.mark_run_execution_started(
                request_id,
                pid=os.getpid(),
                updated_at=now,
                awaiting_delivery=awaiting_delivery,
            )
        processing_path = self._request_path(request_id, state="processing")
        if not processing_path.exists():
            return False
        try:
            payload = json.loads(processing_path.read_text(encoding="utf-8"))
        except Exception:
            return False
        if not isinstance(payload, dict):
            return False
        payload.update({"pid": os.getpid(), "started_at": now, "updated_at": now})
        write_atomic(processing_path, json.dumps(payload, indent=2))
        return True

    def record_command_worker(
        self,
        request_id: str,
        identity: Optional[dict[str, Any]],
    ) -> bool:
        """Remember (or forget) the isolated supervisor this in-flight fire spawned.

        See ``SQLiteBackgroundTaskStore.record_command_worker``.
        """

        return self._merge_inflight_metadata(
            request_id, COMMAND_WORKER_METADATA_KEY, identity
        )

    def forget_copied_command_worker(self, request_id: str) -> bool:
        """Keep restart settlement, but never report another home's command as a failure."""
        return self._merge_inflight_metadata(
            request_id, COMMAND_WORKER_METADATA_KEY, None, also_set={"quiet_command_run_id": request_id}
        )

    def record_task_execution_snapshot(
        self, request: TaskExecutionRequest, task: ScheduledTask, *, delivery_gate: bool = False,
    ) -> bool:
        """Pin the owner, authority and command policy of the definition actually dispatched.

        Task execution reloads the definition; enqueue may have seen an older version
        or, for a raw manual request, only its id. Write before any command or Turn
        can run (and settle elsewhere). Watch requests never reload their definition.
        """
        metadata = task.metadata or {}
        owner = snapshot_task_failure_owner(metadata, task.session_id, task.session_policy, request.id)
        facts = {
            COMMAND_SNAPSHOT_METADATA_KEY: command_snapshot(task),
            "on_failure": task.on_failure if task.has_command else None,
            "created_by": metadata.get("created_by"),
            "words": metadata.get("words"),
        }
        prior = request.metadata or {}
        changes = {key: value for key, value in facts.items() if prior.get(key) != value}
        # A legacy direct call has no durable Delivery. Revoke the proof before dispatch.
        if request.source_kind == 'scheduler' and not task.has_command and (
            not delivery_gate or not (task.session_id or task.session_policy == 'create_per_run')
        ):
            changes['task_delivery_claim'] = None
        if prior.get(TASK_FAILURE_OWNER_KEY) == owner and not changes:
            return True
        return self._merge_inflight_metadata(request.id, TASK_FAILURE_OWNER_KEY, owner, also_set=changes)

    def _merge_inflight_metadata(
        self,
        request_id: str,
        key: str,
        value: Optional[dict[str, Any]],
        *,
        also_set: Optional[dict[str, Any]] = None,
    ) -> bool:
        """Set (or drop) a metadata key and its associated facts on an in-flight fire.

        The file backend keeps the same keys in the processing payload's ``metadata``
        so a store swapped in by a test observes the same contract as SQLite.
        """

        if self._sqlite is not None:
            return self._sqlite.merge_running_run_metadata(request_id, key, value, also_set=also_set)
        processing_path = self._request_path(request_id, state="processing")
        try:
            payload = json.loads(processing_path.read_text(encoding="utf-8"))
        except Exception:
            return False
        if not isinstance(payload, dict):
            return False
        metadata = payload.get("metadata")
        metadata = dict(metadata) if isinstance(metadata, dict) else {}
        if value is None:
            if key not in metadata:
                return False
            metadata.pop(key, None)
        else:
            metadata[key] = dict(value)
        metadata.update(also_set or {})
        payload["metadata"] = metadata
        payload["updated_at"] = _utc_now_iso()
        write_atomic(processing_path, json.dumps(payload, indent=2))
        return True

    def list_running_command_workers(self) -> list[dict[str, Any]]:
        """Every in-flight fire that still names a command worker.

        ``definition_id`` is part of the contract, not decoration: a caller asking
        whether ITS definition still has a worker running filters on it, so a backend
        that omits the field does not report "no worker" -- it reports it about every
        definition at once, and single flight silently stops holding here. The file
        payload spells the same association ``task_id`` (SQLite renamed that column),
        so the field is normalized at this boundary rather than at each reader.
        """

        if self._sqlite is not None:
            return self._sqlite.list_running_command_workers()
        self._ensure_dirs()
        workers: list[dict[str, Any]] = []
        for path in sorted(self.processing_dir.glob("*.json")):
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                continue
            if not isinstance(payload, dict):
                continue
            metadata = payload.get("metadata")
            identity = (
                metadata.get(COMMAND_WORKER_METADATA_KEY)
                if isinstance(metadata, dict)
                else None
            )
            if isinstance(identity, dict):
                definition_id = payload.get("task_id")
                workers.append(
                    {
                        "run_id": path.stem,
                        "definition_id": str(definition_id) if definition_id else None,
                        "identity": identity,
                    }
                )
        return workers

    @staticmethod
    def queued_run_payload(request: TaskExecutionRequest) -> dict[str, Any]:
        """The ``agent_runs`` payload ``enqueue`` would write for *request*.

        Exposed so a caller that commits the outbox row inside ANOTHER transaction
        (HFR-269) writes exactly the row this store would have written, rather than a
        second, drifting copy of the same mapping.
        """

        payload = request.to_dict()
        # Only drop the legacy value when it is byte-for-byte the same text. A
        # definition can legally carry distinct prompt/message values; preserving
        # that pair is required for readers that display ``message`` while execution
        # consumes ``prompt``.
        if payload.get("message") == payload.get("prompt"):
            payload["message"] = None
        payload["status"] = "queued"
        payload["updated_at"] = request.created_at
        return payload

    def enqueue(
        self,
        request: TaskExecutionRequest,
        *,
        expected_enabled_agent_id: Optional[str] = None,
        expected_reference_agent_id: Optional[str] = None,
    ) -> TaskExecutionRequest:
        if self._sqlite is not None:
            number = self._sqlite.enqueue_run(
                self.queued_run_payload(request),
                expected_enabled_agent_id=expected_enabled_agent_id,
                expected_reference_agent_id=expected_reference_agent_id,
            )
            if number is not None:
                request.metadata = {**(request.metadata or {}), "message_number": number}
            if expected_reference_agent_id is not None:
                stored = self._sqlite.get_run(request.id)
                if stored is not None:
                    request.agent_id = stored.get("agent_id")
                    request.agent_name = stored.get("agent_name")
            return request
        self._ensure_dirs()
        path = self._request_path(request.id, state="pending")
        payload = self.queued_run_payload(request)
        # The file backend derives queued/running from the directory containing the
        # request. An explicit queued status would survive the pending-to-processing
        # rename and hide the claimed run from readers as still queued.
        payload.pop("status", None)
        payload.pop("updated_at", None)
        write_atomic(path, json.dumps(payload, indent=2))
        return request

    def _enqueue_identified_run(
        self,
        request: TaskExecutionRequest,
        *,
        expected_enabled_agent_id: Optional[str],
    ) -> TaskExecutionRequest:
        """Insert a caller-owned identity without ever resetting an existing Run."""

        if self._sqlite is not None:
            self._sqlite.enqueue_run(
                self.queued_run_payload(request),
                expected_enabled_agent_id=expected_enabled_agent_id,
                if_absent=True,
            )
            stored = self._sqlite.get_run(request.id)
        else:
            from storage.lock import MigrationFileLock

            # File-backed producers also serialize their final check and write. Keep
            # this inode: another store/process may already be waiting on it.
            with MigrationFileLock(self.root / "identified-enqueue.lock", timeout_seconds=None):
                stored = self.get_run(request.id)
                if stored is None:
                    return self.enqueue(request, expected_enabled_agent_id=expected_enabled_agent_id)
        if stored is None:
            raise RuntimeError(f"Identified Run {request.id} was not persisted")
        queued = TaskExecutionRequest.from_dict(stored)
        return queued

    def enqueue_task_run(
        self,
        task_id: str,
        *,
        source_kind: str = "cli",
        task: Optional[ScheduledTask] = None,
        cron_due_at: Optional[str] = None,
        cron_fire: CronFire | None = None,
        paced: bool = False,
        command_miss: dict[str, Any] | None = None,
        suppress_scheduler_successor: bool = False,
        expected_run_at: Optional[str] = None,
        expected_timezone: Optional[str] = None,
        expected_updated_at: Optional[str] = None,
        expected_job_id: Optional[str] = None,
        terminal_error: Optional[str] = None,
        schedule_missed: bool = False,
    ) -> Optional[TaskExecutionRequest]:
        if task is None:
            request = TaskExecutionRequest(
                id=uuid4().hex[:12],
                request_type="scheduled",
                task_id=task_id,
                source_kind=source_kind,
            )
            if self._sqlite is not None:
                if suppress_scheduler_successor and any(
                    pending.task_id == task_id
                    and pending.source_kind == "scheduler"
                    for pending in self.list_pending()
                ):
                    return None
                return self.enqueue(request)
            with self._file_enqueue_lock:
                if (
                    suppress_scheduler_successor
                    and self._file_has_unstarted_scheduler_run(task_id)
                ):
                    return None
                return self.enqueue(request)
        metadata = dict(task.metadata or {})
        metadata.pop("held_for_restart", None)
        if source_kind == "scheduler" and not terminal_error:
            from core.scheduled_restart import scheduled_restart_pending

            # Record the hold in the enqueue transaction, including one-shot
            # consumption. The old controller may never scan this Run again.
            if scheduled_restart_pending():
                if paced:
                    return None
                metadata["held_for_restart"] = True
        snapshot = command_snapshot(task)
        if snapshot is not None:
            # Taken HERE, where the run row is created, because this is the last moment
            # at which the definition and the work about to run are the same thing. The
            # definition is editable and deletable from this instant on; the run is not.
            metadata[COMMAND_SNAPSHOT_METADATA_KEY] = snapshot
        return self.enqueue_definition_run(
            definition_id=task.id,
            run_type="scheduled",
            source_kind=source_kind,
            session_key=task.session_key,
            session_id=task.session_id,
            post_to=task.post_to,
            deliver_key=task.deliver_key,
            prompt=task.prompt,
            agent_name=task.agent_name,
            session_policy=task.session_policy,
            metadata=metadata,
            drop_definition_resource_context=True,
            cron_due_at=cron_due_at,
            cron_fire=cron_fire,
            paced=paced,
            command_miss=command_miss,
            suppress_scheduler_successor=suppress_scheduler_successor,
            expected_run_at=expected_run_at,
            expected_timezone=expected_timezone,
            expected_updated_at=(
                expected_updated_at
                if expected_updated_at is not None
                else task.updated_at if expected_run_at is not None else None
            ),
            expected_job_id=expected_job_id,
            terminal_error=terminal_error,
            schedule_missed=schedule_missed,
        )

    def enqueue_definition_run(
        self,
        *,
        definition_id: str,
        run_type: str,
        source_kind: str,
        session_key: str,
        session_id: Optional[str],
        post_to: Optional[str],
        deliver_key: Optional[str],
        prompt: str,
        agent_name: Optional[str],
        session_policy: Optional[str],
        source_actor: Optional[str] = None,
        parent_run_id: Optional[str] = None,
        metadata: Optional[dict[str, Any]] = None,
        drop_definition_resource_context: bool = False,
        cron_due_at: Optional[str] = None,
        cron_fire: CronFire | None = None,
        paced: bool = False,
        command_miss: dict[str, Any] | None = None,
        suppress_scheduler_successor: bool = False,
        expected_run_at: Optional[str] = None,
        expected_timezone: Optional[str] = None,
        expected_updated_at: Optional[str] = None,
        expected_job_id: Optional[str] = None,
        terminal_error: Optional[str] = None,
        schedule_missed: bool = False,
    ) -> Optional[TaskExecutionRequest]:
        run_metadata = dict(metadata or {})
        if (cron_due_at and suppress_scheduler_successor and source_kind == 'scheduler' and run_type == 'scheduled'):
            request_id = cron_run_id(definition_id, cron_due_at)
        else:
            request_id = uuid4().hex[:12]
        if drop_definition_resource_context:
            from storage.resource_access_service import RESOURCE_USER_CONTEXT_METADATA_KEY

            run_metadata[TASK_FAILURE_OWNER_KEY] = snapshot_task_failure_owner(
                run_metadata, session_id, session_policy, request_id
            )
            run_metadata.pop(RESOURCE_USER_CONTEXT_METADATA_KEY, None)
        request = TaskExecutionRequest(
            id=request_id,
            request_type=run_type,
            task_id=definition_id,
            session_key=session_key,
            session_id=session_id,
            post_to=post_to,
            deliver_key=deliver_key,
            prompt=prompt,
            message=prompt,
            source_kind=source_kind,
            source_actor=source_actor,
            parent_run_id=parent_run_id,
            agent_name=agent_name,
            session_policy=session_policy,
            metadata=run_metadata,
        )
        if self._sqlite is None:
            with self._file_enqueue_lock:
                if (
                    suppress_scheduler_successor
                    and self._file_has_unstarted_scheduler_run(definition_id)
                ):
                    return None
                return self.enqueue(request)
        snapshot = self._sqlite.enqueue_definition_run(
            self.queued_run_payload(request),
            resting_sessions=self.resting_sessions(),
            cron_due_at=cron_due_at,
            cron_fire=cron_fire,
            paced=paced,
            command_miss=command_miss,
            suppress_scheduler_successor=suppress_scheduler_successor,
            expected_run_at=expected_run_at,
            expected_timezone=expected_timezone,
            expected_updated_at=expected_updated_at,
            expected_job_id=expected_job_id,
            terminal_error=terminal_error,
            schedule_missed=schedule_missed,
            drop_definition_resource_context=drop_definition_resource_context,
        )
        if snapshot is None:
            return None
        for field_name in (
            "agent_name",
            "agent_id",
            "session_policy",
            "session_id",
            "session_key",
            "post_to",
            "deliver_key",
            "prompt",
            "message",
            "message_payload",
            "metadata",
        ):
            value = snapshot.get(field_name)
            if field_name == "message":
                # The stored legacy duplicate is NULL for new rows, but the
                # in-memory request still exposes the same authoritative text.
                value = snapshot.get("message") or snapshot.get("prompt")
            setattr(request, field_name, value)
        return request

    def enqueue_hook_send(
        self,
        *,
        session_key: str,
        session_id: Optional[str] = None,
        prompt: str,
        post_to: Optional[str] = None,
        deliver_key: Optional[str] = None,
        agent_name: Optional[str] = None,
        session_policy: Optional[str] = None,
        run_type: str = "hook_send",
        definition_id: Optional[str] = None,
        source_kind: str = "cli",
        source_actor: Optional[str] = None,
        parent_run_id: Optional[str] = None,
        metadata: Optional[dict[str, Any]] = None,
        expected_enabled_agent_id: Optional[str] = None,
        expected_reference_agent_id: Optional[str] = None,
        agent_id: Optional[str] = None,
    ) -> TaskExecutionRequest:
        return self.enqueue(
            self.build_hook_send(
                session_key=session_key,
                session_id=session_id,
                prompt=prompt,
                post_to=post_to,
                deliver_key=deliver_key,
                agent_name=agent_name,
                agent_id=agent_id,
                session_policy=session_policy,
                run_type=run_type,
                definition_id=definition_id,
                source_kind=source_kind,
                source_actor=source_actor,
                parent_run_id=parent_run_id,
                metadata=metadata,
            ),
            expected_enabled_agent_id=expected_enabled_agent_id,
            expected_reference_agent_id=expected_reference_agent_id,
        )

    def build_hook_send(
        self,
        *,
        session_key: str,
        session_id: Optional[str] = None,
        prompt: str,
        post_to: Optional[str] = None,
        deliver_key: Optional[str] = None,
        agent_name: Optional[str] = None,
        agent_id: Optional[str] = None,
        session_policy: Optional[str] = None,
        run_type: str = "hook_send",
        definition_id: Optional[str] = None,
        source_kind: str = "cli",
        source_actor: Optional[str] = None,
        parent_run_id: Optional[str] = None,
        metadata: Optional[dict[str, Any]] = None,
    ) -> TaskExecutionRequest:
        """Build a hook request WITHOUT queueing it.

        For the caller that must make the outbox row durable inside someone else's
        transaction (HFR-269): the request is composed here, so its shape cannot drift
        from ``enqueue_hook_send``, and becomes durable only where that caller commits.
        """

        return TaskExecutionRequest(
            id=uuid4().hex[:12],
            request_type=run_type,
            task_id=definition_id,
            session_key=session_key,
            session_id=session_id,
            post_to=post_to,
            deliver_key=deliver_key,
            prompt=prompt,
            message=prompt,
            source_kind=source_kind,
            source_actor=source_actor,
            parent_run_id=parent_run_id,
            agent_name=agent_name,
            agent_id=agent_id,
            session_policy=session_policy,
            metadata=dict(metadata or {}),
        ).for_failure_owner()

    def enqueue_agent_run(
        self,
        *,
        message: str,
        agent_name: Optional[str] = None,
        agent_id: Optional[str] = None,
        agent_backend: Optional[str] = None,
        model: Optional[str] = None,
        reasoning_effort: Optional[str] = None,
        session_policy: Optional[str] = None,
        session_key: str = "",
        session_id: Optional[str] = None,
        post_to: Optional[str] = None,
        deliver_key: Optional[str] = None,
        source_kind: str = "cli",
        source_actor: Optional[str] = None,
        parent_run_id: Optional[str] = None,
        callback_session_id: Optional[str] = None,
        delivery_intent: str = AGENT_RUN_DELIVERY_STEER,
        metadata: Optional[dict[str, Any]] = None,
        expected_enabled_agent_id: Optional[str] = None,
        callback_parent_to_arm: Optional[str] = None,
        run_id: Optional[str] = None,
        serving_conn=None,
    ) -> Optional[TaskExecutionRequest]:
        if not (message or "").strip():
            # Refuse at the door: a blank prompt never reaches an agent backend
            # (``MessageHandler`` returns early), so the run could never be settled
            # by a terminal result. Every caller (CLI, callback, delivery) has a
            # real message; a blank one is a bug in the caller.
            raise ValueError("agent run requires a non-empty message")
        if run_id and serving_conn is None:
            # The caller fixed this identity before enqueueing, so a repeat after an
            # interruption is the same Run, never a second one.
            existing = self.get_run(run_id)
            if existing is not None:
                return TaskExecutionRequest.from_dict(existing)
        normalized_delivery_intent = normalize_agent_run_delivery_intent(delivery_intent)
        run_metadata = dict(metadata or {})
        run_metadata[AGENT_RUN_DELIVERY_INTENT_METADATA_KEY] = normalized_delivery_intent
        request = TaskExecutionRequest(
            id=run_id or uuid4().hex[:12],
            request_type="agent_run",
            session_key=session_key,
            session_id=session_id,
            post_to=post_to,
            deliver_key=deliver_key,
            prompt=message,
            message=message,
            source_kind=source_kind,
            source_actor=source_actor,
            parent_run_id=parent_run_id,
            callback_session_id=callback_session_id,
            callback_status="pending" if callback_session_id else None,
            agent_name=agent_name,
            agent_id=agent_id,
            agent_backend=agent_backend,
            model=model,
            reasoning_effort=reasoning_effort,
            session_policy=session_policy,
            metadata=run_metadata,
        )
        if serving_conn is not None:
            if not run_id or self._sqlite is None or callback_parent_to_arm or source_kind != 'callback':
                raise ValueError('invalid_transactional_callback')
            self._sqlite.admit_callback_run(serving_conn, self.queued_run_payload(request))
            return request
        normalized_callback_parent = str(callback_parent_to_arm or "").strip()
        if normalized_callback_parent and self._sqlite is not None:
            callback_run_id = self._sqlite.enqueue_callback_run(
                self.queued_run_payload(request),
                parent_run_id=normalized_callback_parent,
                source_actor=str(source_actor or ""),
            )
            if callback_run_id is None:
                return None
            stored = self._sqlite.get_run(callback_run_id)
            return TaskExecutionRequest.from_dict(stored) if stored is not None else request
        if normalized_callback_parent:
            terminal_turn_id = str(
                run_metadata.get(CALLBACK_TERMINAL_TURN_ID_METADATA_KEY) or ""
            ).strip()
            existing = self.find_callback_run(
                parent_run_id=normalized_callback_parent,
                source_actor=str(source_actor or ""),
                terminal_turn_id=terminal_turn_id or None,
                callback_session_id=session_id,
            )
            if existing is not None:
                self.update_callback_status(
                    normalized_callback_parent,
                    status="sent",
                    callback_run_id=str(existing["id"]),
                )
                return TaskExecutionRequest.from_dict(existing)
            parent = self.get_run(normalized_callback_parent)
            if parent is None:
                raise ValueError(
                    f"callback parent Run not found: {normalized_callback_parent}"
                )
            parent_status = _normalize_requested_run_status(parent.get("status"))
            if bool(parent.get("cancel_requested")) and parent_status != "canceled":
                return None
        if run_id:
            queued = self._enqueue_identified_run(
                request, expected_enabled_agent_id=expected_enabled_agent_id
            )
        else:
            queued = self.enqueue(
                request,
                expected_enabled_agent_id=expected_enabled_agent_id,
            )
        if normalized_callback_parent:
            self.update_callback_status(
                normalized_callback_parent,
                status="sent",
                callback_run_id=queued.id,
            )
        return queued

    def list_pending(
        self,
        *,
        limit: int | None = None,
        after: tuple[str, str] | None = None,
    ) -> list[TaskExecutionRequest]:
        if self._sqlite is not None:
            return [
                TaskExecutionRequest.from_dict(item)
                for item in self._sqlite.list_runs(
                    status="pending",
                    run_types=tuple(EXECUTION_RUN_TYPES),
                    after=after,
                    limit=limit,
                )
                # ``task_escalation`` belongs here for the same reason ``hook_send``
                # does: it is a queued Agent turn the drain loop must claim. Left out,
                # the escalation row would be durable and never executed -- a failure
                # report the atomic stamp promised and nothing ever delivered.
                if item.get("request_type") in EXECUTION_RUN_TYPES
            ]
        self._ensure_dirs()
        requests: list[TaskExecutionRequest] = []
        for path in self.pending_dir.glob("*.json"):
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except Exception as exc:
                logger.error("Failed to read task request %s: %s", path, exc)
                continue
            if not isinstance(payload, dict):
                continue
            requests.append(TaskExecutionRequest.from_dict(payload))
        ordered = sorted(requests, key=lambda item: (item.created_at, item.id))
        if after is not None:
            ordered = [
                item
                for item in ordered
                if (item.created_at, item.id) > (str(after[0]), str(after[1]))
            ]
        return ordered if limit is None else ordered[: max(0, int(limit))]

    def _file_has_unstarted_scheduler_run(self, definition_id: str) -> bool:
        """Match SQLite's queued-or-claimed scheduler successor fence."""

        for run in self._list_file_runs():
            if (
                str(run.get("task_id") or run.get("definition_id") or "")
                != str(definition_id)
                or run.get("source_kind") != "scheduler"
            ):
                continue
            status = _normalize_requested_run_status(run.get("status"))
            if status == "queued" or (status == "running" and not run.get("pid")):
                return True
        return False

    def list_runs(self, *, status: Optional[str] = None) -> list[dict[str, Any]]:
        if self._sqlite is not None:
            return self._sqlite.list_runs(status=status)
        return self._list_file_runs(status=status)

    def unsettled_watch_run_id(self, definition_id: str) -> Optional[str]:
        if self._sqlite is not None:
            return self._sqlite.unsettled_watch_run_id(definition_id)
        run = self.get_unsettled_watch_run(definition_id)
        return str(run["id"]) if run else None

    def watch_fence_run(self, run_id: str) -> Optional[dict[str, Any]]:
        if self._sqlite is not None:
            return self._sqlite.watch_fence_run(run_id)
        return self.get_run(run_id)

    def get_unsettled_watch_run(self, definition_id: str) -> Optional[dict[str, Any]]:
        """Return the oldest queued/running Watch follow-up for the admission fence."""

        if self._sqlite is not None:
            return self._sqlite.get_unsettled_watch_run(definition_id)
        for run in self._list_file_runs():
            if str(run.get("task_id") or run.get("definition_id") or "") != str(
                definition_id
            ):
                continue
            if str(run.get("request_type") or run.get("run_type") or "") != "watch":
                continue
            if (run.get("metadata") or {}).get(WATCH_HOOK_OUTCOME_METADATA_KEY) in WATCH_INFORMATIONAL_HOOKS:
                continue
            status = _normalize_requested_run_status(run.get("status"))
            if status in {"queued", "running"}:
                return run
        return None

    def consecutive_definition_failures_with_code(
        self,
        definition_id: str,
        failure_code: str,
        *,
        limit: int,
    ) -> int:
        """Count the newest consecutive failed verdicts carrying one stable code."""

        if limit <= 0:
            return 0
        if self._sqlite is not None:
            return self._sqlite.consecutive_definition_failures_with_code(
                definition_id,
                failure_code,
                limit=limit,
            )
        verdicts = [
            run
            for run in self._list_file_runs()
            if str(run.get("definition_id") or run.get("task_id") or "") == str(definition_id)
            and (_normalize_requested_run_status(run.get("status")) or run.get("status")) in {"succeeded", "failed"}
            and not (
                isinstance(run.get("metadata"), dict)
                and run["metadata"].get("interrupt_reason") in RUN_INTERRUPTION_REASONS
            )
        ]
        count = 0
        for run in reversed(verdicts[-limit:]):
            if (_normalize_requested_run_status(run.get("status")) or run.get("status")) != "failed":
                break
            metadata = run.get("metadata")
            if not isinstance(metadata, dict) or metadata.get("failure_code") != failure_code:
                break
            count += 1
        return count

    def list_pending_callbacks(
        self,
        *,
        limit: int = 20,
        after: tuple[str, str] | None = None,
    ) -> list[dict[str, Any]]:
        if self._sqlite is not None:
            return self._sqlite.list_pending_callbacks(limit=limit, after=after)
        runs = [
            item
            for item in self._list_file_runs()
            if item.get("callback_session_id")
            and item.get("callback_status") == "pending"
            and item.get("completed_at")
            and (_normalize_requested_run_status(item.get("status")) or item.get("status")) in TERMINAL_RUN_STATUSES
        ]
        ordered = sorted(
            runs,
            key=lambda item: (item.get("completed_at") or "", item.get("id") or ""),
        )
        if after is not None:
            ordered = [
                item
                for item in ordered
                if (item.get("completed_at") or "", item.get("id") or "")
                > (str(after[0]), str(after[1]))
            ]
        return ordered[:limit]

    def list_deferred_runs(self) -> list[dict[str, Any]]:
        if self._sqlite is not None:
            return self._sqlite.list_deferred_runs()
        return [
            run
            for run in self._list_file_runs()
            if isinstance(run.get("result_payload"), dict)
            and run["result_payload"].get("deferred_terminal_status")
            and (_normalize_requested_run_status(run.get("status")) or run.get("status"))
            not in TERMINAL_RUN_STATUSES
        ]

    def find_escalation_run(self, *, parent_run_id: str) -> Optional[dict[str, Any]]:
        """Return the escalation Run one command fire queued, whatever its status.

        The status is the CALLER's decision to make -- retracting one is only valid
        while it is still non-terminal -- so this reports the row rather than filtering
        it out and answering "there is none".
        """

        if self._sqlite is not None:
            return self._sqlite.find_escalation_run(parent_run_id=parent_run_id)
        for run in self._list_file_runs():
            if (
                run.get("request_type") == "task_escalation"
                and run.get("parent_run_id") == parent_run_id
            ):
                return run
        return None

    def find_callback_run(
        self,
        *,
        parent_run_id: str,
        source_actor: str,
        terminal_turn_id: Optional[str] = None,
        callback_session_id: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        if self._sqlite is not None:
            return self._sqlite.find_callback_run(
                parent_run_id=parent_run_id,
                source_actor=source_actor,
                terminal_turn_id=terminal_turn_id,
                callback_session_id=callback_session_id,
            )
        normalized_turn_id = str(terminal_turn_id or "").strip()
        normalized_session_id = str(callback_session_id or "").strip()
        for run in self._list_file_runs():
            metadata = run.get("metadata")
            if (
                normalized_turn_id
                and normalized_session_id
                and run.get("request_type") == "agent_run"
                and run.get("source_kind") == "callback"
                and run.get("session_id") == normalized_session_id
                and isinstance(metadata, dict)
                and metadata.get(CALLBACK_TERMINAL_TURN_ID_METADATA_KEY) == normalized_turn_id
            ):
                return run
            if (
                run.get("request_type") == "agent_run"
                and run.get("source_kind") == "callback"
                and run.get("parent_run_id") == parent_run_id
                and run.get("source_actor") == source_actor
            ):
                return run
        return None

    def settle_deferred_run(
        self,
        run_id: str,
        *,
        terminal_status: Optional[str] = None,
        error: Optional[str] = None,
        interrupt_reason: Optional[str] = None,
        cancellation_error: Optional[str] = None,
    ) -> bool:
        if self._sqlite is None:
            return False
        return self._sqlite.settle_deferred_run(
            run_id,
            terminal_status=terminal_status,
            error=error,
            interrupt_reason=interrupt_reason,
            cancellation_error=cancellation_error,
        )

    def record_skip_reason(self, run_id: str, *, reason: str) -> bool:
        """Record why the drain deferred a queued run (SQLite only, no-op otherwise)."""

        if self._sqlite is None:
            return False
        return self._sqlite.record_run_skip_reason(run_id, reason=reason)

    def sweep_stale_runs(
        self,
        *,
        owned_run_ids: set[str],
        error_texts: dict[str, str],
        deliverable_run_ids: Optional[set[str]] = None,
        orphan_grace_seconds: int,
        queued_ttl_seconds: int,
    ) -> list[SweptRun]:
        """Terminalize provably stale runs. Empty for the legacy file store."""

        if self._sqlite is None:
            return []
        return self._sqlite.sweep_stale_runs(
            owned_run_ids=owned_run_ids,
            error_texts=error_texts,
            deliverable_run_ids=deliverable_run_ids,
            orphan_grace_seconds=orphan_grace_seconds,
            queued_ttl_seconds=queued_ttl_seconds,
        )

    def supports_guarded_settlement(self) -> bool:
        """Whether this store can terminalize a run without clobbering a cancel.

        Only the SQLite store has the status-scoped UPDATE behind
        :meth:`settle_without_result`. The legacy file store has no equivalent, so
        its callers must fall back to the ``complete()`` path instead.
        """

        return self._sqlite is not None

    def settle_without_result(
        self,
        run_id: str,
        *,
        terminal_status: str = "failed",
        error: Optional[str] = None,
        metadata: Optional[dict[str, Any]] = None,
    ) -> Optional[str]:
        """Terminalize a still-open run whose turn produced no terminal result.

        Returns the status actually written (``terminal_status``, or ``canceled``
        when a ``failed`` settlement met a pending cancel), or ``None`` when nothing
        was written because the row is missing, already terminal, or holds a
        deferred terminal status.
        """

        if self._sqlite is None:
            return None
        return self._sqlite.settle_run_terminal(
            run_id,
            terminal_status=terminal_status,
            error=error,
            metadata=metadata,
        )

    def defer_run_terminal(
        self,
        run_id: str,
        *,
        terminal_status: str,
        error: Optional[str] = None,
        result_text: Optional[str] = None,
        metadata: Optional[dict[str, Any]] = None,
        amend_only: bool = False,
    ) -> bool:
        if self._sqlite is None:
            return False
        return self._sqlite.defer_run_terminal(
            run_id,
            terminal_status=terminal_status,
            error=error,
            result_text=result_text,
            metadata=metadata,
            amend_only=amend_only,
        )

    def update_callback_status(
        self,
        run_id: str,
        *,
        status: str,
        error: Optional[str] = None,
        callback_run_id: Optional[str] = None,
    ) -> None:
        if self._sqlite is not None:
            self._sqlite.update_callback_status(
                run_id,
                status=status,
                error=error,
                callback_run_id=callback_run_id,
            )
            return
        now = _utc_now_iso()
        for state in ("pending", "processing", "completed"):
            path = self._request_path(run_id, state=state)
            if not path.exists():
                continue
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                payload = {"id": run_id}
            if not isinstance(payload, dict):
                payload = {"id": run_id}
            payload.update(
                {
                    "callback_status": status,
                    "callback_error": error,
                    "callback_run_id": callback_run_id if callback_run_id is not None else payload.get("callback_run_id"),
                    "callback_completed_at": now,
                    "updated_at": now,
                }
            )
            write_atomic(path, json.dumps(payload, indent=2))
            return

    def adopt_waited_runs(self) -> None:
        if self._sqlite is not None:
            self._sqlite.adopt_waited_runs()

    def mark_callback_pending(self, run_id: str) -> None:
        if self._sqlite is not None:
            self._sqlite.mark_callback_pending(run_id)
            return
        now = _utc_now_iso()
        for state in ("pending", "processing", "completed"):
            path = self._request_path(run_id, state=state)
            if not path.exists():
                continue
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                payload = {"id": run_id}
            if not isinstance(payload, dict):
                payload = {"id": run_id}
            payload.update(
                {
                    "callback_status": "pending",
                    "callback_error": None,
                    "callback_completed_at": None,
                    "updated_at": now,
                }
            )
            write_atomic(path, json.dumps(payload, indent=2))
            return

    def list_runs_page(
        self,
        *,
        status: Optional[str] = None,
        run_type: Optional[str] = None,
        agent_name: Optional[str] = None,
        agent_backend: Optional[str] = None,
        session_id: Optional[str] = None,
        definition_id: Optional[str] = None,
        created_after: Optional[str] = None,
        created_before: Optional[str] = None,
        query: Optional[str] = None,
        page_request: PageRequest | None,
        newest_first: bool = True,
    ) -> PageResult[dict[str, Any]]:
        if self._sqlite is not None:
            return self._sqlite.list_runs_page(
                status=status,
                run_type=run_type,
                agent_name=agent_name,
                agent_backend=agent_backend,
                session_id=session_id,
                definition_id=definition_id,
                created_after=created_after,
                created_before=created_before,
                query=query,
                page_request=page_request,
                newest_first=newest_first,
            )
        runs = self._list_file_runs(status=status)
        if run_type:
            runs = [item for item in runs if (item.get("run_type") or item.get("request_type")) == run_type]
        if agent_name:
            runs = [item for item in runs if item.get("agent_name") == agent_name]
        if agent_backend:
            runs = [item for item in runs if item.get("agent_backend") == agent_backend]
        if session_id:
            runs = [item for item in runs if item.get("session_id") == session_id]
        if definition_id:
            runs = [item for item in runs if (item.get("definition_id") or item.get("task_id")) == definition_id]
        if created_after:
            runs = [item for item in runs if str(item.get("created_at") or "") >= created_after]
        if created_before:
            runs = [item for item in runs if str(item.get("created_at") or "") <= created_before]
        if query:
            needle = query.casefold()
            fields = ("id", "definition_id", "task_id", "agent_name", "session_id", "prompt", "message", "result_text", "error", "stdout", "stderr")
            runs = [
                item
                for item in runs
                if any(needle in str(item.get(field) or "").casefold() for field in fields)
            ]
        runs = sorted(runs, key=lambda item: (item.get("created_at") or "", item.get("id") or ""), reverse=newest_first)
        return page_sequence(runs, page_request)

    def _list_file_runs(self, *, status: Optional[str] = None) -> list[dict[str, Any]]:
        status_filter = _run_file_state_for_status(status)
        runs: list[dict[str, Any]] = []
        for state, directory in {
            "pending": self.pending_dir,
            "processing": self.processing_dir,
            "completed": self.completed_dir,
        }.items():
            if status_filter and status_filter != state:
                continue
            if not directory.exists():
                continue
            for path in directory.glob("*.json"):
                try:
                    payload = json.loads(path.read_text(encoding="utf-8"))
                except Exception:
                    continue
                if isinstance(payload, dict):
                    normalized_status = _normalize_file_run_status(payload, state)
                    requested_status = _normalize_requested_run_status(status)
                    if requested_status and normalized_status != requested_status:
                        continue
                    payload["status"] = normalized_status
                    runs.append(payload)
        return sorted(runs, key=lambda item: (item.get("created_at") or "", item.get("id") or ""))

    def get_run(self, run_id: str) -> Optional[dict[str, Any]]:
        if self._sqlite is not None:
            return self._sqlite.get_run(run_id)
        for item in self.list_runs():
            if item.get("id") == run_id:
                return item
        return None

    def record_run_activity(self, run_ids: Sequence[str]) -> list[str]:
        """Persist activity on the shared SQLite ledger when available."""

        if self._sqlite is None:
            return []
        return self._sqlite.record_run_activity(run_ids)

    def cancel_run(self, run_id: str, *, suppress_callback: bool = False, stopped_by: str | None = None) -> bool:
        if self._sqlite is not None:
            return self._sqlite.cancel_run(run_id, suppress_callback=suppress_callback, stopped_by=stopped_by)
        now = _utc_now_iso()
        pending_path = self._request_path(run_id, state="pending")
        if pending_path.exists():
            try:
                payload = json.loads(pending_path.read_text(encoding="utf-8"))
            except Exception:
                payload = {"id": run_id}
            if not isinstance(payload, dict):
                payload = {"id": run_id}
            payload.update(
                {
                    "id": run_id,
                    "status": "canceled",
                    "cancel_requested": True,
                    "cancel_requested_at": now,
                    "completed_at": now,
                    "updated_at": now,
                    **(
                        {
                            "callback_status": "skipped",
                            "callback_error": None,
                            "callback_completed_at": now,
                        }
                        if suppress_callback
                        else {}
                    ),
                }
            )
            completed_path = self._request_path(run_id, state="completed")
            write_atomic(completed_path, json.dumps(payload, indent=2))
            pending_path.unlink(missing_ok=True)
            return True

        processing_path = self._request_path(run_id, state="processing")
        if processing_path.exists():
            try:
                payload = json.loads(processing_path.read_text(encoding="utf-8"))
            except Exception:
                payload = {"id": run_id}
            if not isinstance(payload, dict):
                payload = {"id": run_id}
            payload.update(
                {
                    "id": run_id,
                    "cancel_requested": True,
                    "cancel_requested_at": now,
                    "updated_at": now,
                    **(
                        {
                            "callback_status": "skipped",
                            "callback_error": None,
                            "callback_completed_at": now,
                        }
                        if suppress_callback
                        else {}
                    ),
                }
            )
            write_atomic(processing_path, json.dumps(payload, indent=2))
            return True
        return False

    def mark_run_canceled(
        self,
        run_id: str,
        *,
        completed_at: Optional[str] = None,
        suppress_callback: bool = False,
    ) -> bool:
        now = completed_at or _utc_now_iso()
        existing = self.get_run(run_id)
        if existing is None:
            return False
        cancel_requested_at = str(existing.get("cancel_requested_at") or now)
        if self._sqlite is not None:
            self._sqlite.update_run_status(
                run_id,
                status="canceled",
                completed_at=now,
                updated_at=now,
                cancel_requested=True,
                cancel_requested_at=cancel_requested_at,
                **(
                    {
                        "callback_status": "skipped",
                        "callback_error": None,
                        "callback_completed_at": now,
                    }
                    if suppress_callback
                    else {}
                ),
            )
            return True

        for state in ("pending", "processing", "completed"):
            source_path = self._request_path(run_id, state=state)
            if not source_path.exists():
                continue
            try:
                payload = json.loads(source_path.read_text(encoding="utf-8"))
            except Exception:
                payload = {"id": run_id}
            if not isinstance(payload, dict):
                payload = {"id": run_id}
            payload.update(
                {
                    "id": run_id,
                    "status": "canceled",
                    "cancel_requested": True,
                    "cancel_requested_at": payload.get("cancel_requested_at") or now,
                    "completed_at": now,
                    "updated_at": now,
                    **(
                        {
                            "callback_status": "skipped",
                            "callback_error": None,
                            "callback_completed_at": now,
                        }
                        if suppress_callback
                        else {}
                    ),
                }
            )
            completed_path = self._request_path(run_id, state="completed")
            write_atomic(completed_path, json.dumps(payload, indent=2))
            if state != "completed":
                source_path.unlink(missing_ok=True)
            return True
        return False

    def claim(self, request_id: str) -> Optional[TaskExecutionRequest]:
        if self._sqlite is not None:
            now = _utc_now_iso()
            payload = self._sqlite.claim_pending_run(request_id, started_at=now)
            if payload is None:
                return None
            return TaskExecutionRequest.from_dict(payload)
        pending_path = self._request_path(request_id, state="pending")
        processing_path = self._request_path(request_id, state="processing")
        if not pending_path.exists():
            return None
        pending_path.replace(processing_path)
        payload = json.loads(processing_path.read_text(encoding="utf-8"))
        return TaskExecutionRequest.from_dict(payload)

    def refresh_claimed_request(self, request: TaskExecutionRequest) -> TaskExecutionRequest:
        """Refresh the Agent name that a catalog rename may rewrite after claim."""

        if self._sqlite is None:
            return request
        payload = self._sqlite.refresh_run_agent_reference(request.id)
        if payload is None:
            return request
        request.agent_name = payload.get("agent_name")
        request.agent_id = payload.get("agent_id")
        return request

    def requeue(self, request_id: str, *, metadata: Optional[dict[str, Any]] = None) -> None:
        if self._sqlite is not None:
            self._sqlite.mark_run_queued_from_running(
                request_id,
                updated_at=_utc_now_iso(),
                metadata=metadata,
            )
            return
        processing_path = self._request_path(request_id, state="processing")
        pending_path = self._request_path(request_id, state="pending")
        if not processing_path.exists():
            return
        if pending_path.exists():
            processing_path.unlink(missing_ok=True)
            return
        processing_path.replace(pending_path)

    def complete(
        self,
        request: TaskExecutionRequest,
        *,
        ok: bool,
        error: Optional[str] = None,
        task_id: Optional[str] = None,
        session_key: Optional[str] = None,
        session_id: Optional[str] = None,
        interrupt_reason: Optional[str] = None,
        failure_code: Optional[str] = None,
        exit_code: Optional[int] = None,
        stdout: Optional[str] = None,
        stderr: Optional[str] = None,
        timed_out: Optional[bool] = None,
        escalation_run_id: Optional[str] = None,
        definition_projection_error: Optional[str] = None,
    ) -> Optional[str]:
        """Settle one claimed request.

        ``interrupt_reason`` is the caller's structured CLASS for a failure that has
        one, such as ``delivery_target_missing`` or an infrastructure teardown cause.
        It rides the SAME statement as the terminal transition, because that statement
        is also the one that stamps the owed failure notice: ``_merge_owed_failure_notice``
        applies ``extra_metadata`` to the run's ``metadata_json`` BEFORE
        ``_owed_failure_notice_for_transition`` reads ``interrupt_reason`` out of it, so
        the notice is born already carrying its class. A second UPDATE afterwards would
        be too late — the notice never overwrites an existing one, by design, so a class
        written after the stamp would be recorded on the run and missing from the very
        blob the drain renders from.

        Named keywords rather than a general ``metadata`` dict, deliberately: these
        arguments are merged verbatim into a run's metadata, and a wide-open
        passthrough at a completion site is how an unrelated key comes to overwrite
        ``interrupt_reason``, ``failure_code`` or the notice blob itself.

        ``exit_code`` / ``stdout`` / ``stderr`` are a command fire's outcome facts and
        stay ``None`` for every other request type.

        ``escalation_run_id`` names the already-durable Agent turn that carries this
        failure's report (``--on-failure agent``). It rides the metadata channel for
        exactly the reason ``interrupt_reason`` does: ``_merge_owed_failure_notice``
        applies ``extra_metadata`` BEFORE ``_owed_failure_notice_for_transition`` reads
        it, so the marker is in place when the notice decision is made and the same
        failure is not reported twice -- once as a turn, once as an alert.

        Returns the exact terminal status this call wrote, or ``None`` when another
        terminal owner already won.
        """

        extra_metadata: dict[str, Any] = {"ok": ok}
        if interrupt_reason:
            extra_metadata["interrupt_reason"] = interrupt_reason
        if failure_code:
            extra_metadata["failure_code"] = failure_code
        if timed_out is not None:
            extra_metadata[COMMAND_TIMED_OUT_METADATA_KEY] = bool(timed_out)
        if escalation_run_id:
            extra_metadata["escalation_run_id"] = escalation_run_id
        if definition_projection_error:
            extra_metadata["definition_projection_error"] = definition_projection_error
        if self._sqlite is not None:
            # Guarded, NOT ``update_run_status``: that writer's UPDATE has no status
            # predicate, so an ordinary completion rewrote a status another actor had
            # already settled — a real terminal ``succeeded`` result became ``failed``
            # whenever the claimed-request layer finished with an error. The identity
            # columns are still written either way (see ``settle_run_terminal``), so
            # routing through the guard costs nothing a caller depended on.
            return self._sqlite.settle_run_terminal(
                request.id,
                terminal_status="succeeded" if ok else "failed",
                error=error,
                updated_at=_utc_now_iso(),
                task_id=task_id if task_id is not None else request.task_id,
                session_key=session_key if session_key is not None else request.session_key,
                session_id=session_id if session_id is not None else request.session_id,
                metadata=extra_metadata,
                exit_code=exit_code,
                stdout=stdout,
                stderr=stderr,
                retry_busy=True,
            )
        processing_path = self._request_path(request.id, state="processing")
        completed_path = self._request_path(request.id, state="completed")
        if not processing_path.exists():
            return None
        terminal_status = "succeeded" if ok else "failed"
        payload = request.to_dict()
        self._carry_inflight_writes(processing_path, payload)
        payload.update(
            {
                "ok": ok,
                "error": error,
                "completed_at": _utc_now_iso(),
                "task_id": task_id if task_id is not None else request.task_id,
                "session_key": session_key if session_key is not None else request.session_key,
                "session_id": session_id if session_id is not None else request.session_id,
                "callback_session_id": request.callback_session_id,
            }
        )
        # Command outcome facts only when this fire produced them, so a message task's
        # completed JSON keeps exactly the keys it has always had.
        if exit_code is not None:
            payload["exit_code"] = exit_code
        if stdout is not None:
            payload["stdout"] = stdout
        if stderr is not None:
            payload["stderr"] = stderr
        if interrupt_reason or failure_code or timed_out is not None or escalation_run_id:
            # The file backend has no owed-notice machinery at all, so this records the
            # class where its only reader — an operator looking at the completed JSON —
            # can see it, rather than dropping the one fact the caller went to the
            # trouble of classifying. ``escalation_run_id`` rides the same channel: it
            # suppresses nothing here (there is nothing to suppress), but the pointer
            # from a failure to the turn that reports it is the same kind of fact.
            existing = payload.get("metadata")
            payload["metadata"] = {
                **(existing if isinstance(existing, dict) else {}),
                **({"interrupt_reason": interrupt_reason} if interrupt_reason else {}),
                **({"failure_code": failure_code} if failure_code else {}),
                **(
                    {COMMAND_TIMED_OUT_METADATA_KEY: bool(timed_out)}
                    if timed_out is not None
                    else {}
                ),
                **({"escalation_run_id": escalation_run_id} if escalation_run_id else {}),
            }
        if definition_projection_error:
            payload["metadata"] = {
                **(payload.get("metadata") or {}),
                "definition_projection_error": definition_projection_error,
            }
        write_atomic(completed_path, json.dumps(payload, indent=2))
        processing_path.unlink(missing_ok=True)
        return terminal_status

    @staticmethod
    def _carry_inflight_writes(processing_path: Path, payload: dict[str, Any]) -> None:
        """Layer what was written to this run WHILE it ran onto its terminal payload.

        ``complete`` composes that payload from the caller's ``TaskExecutionRequest``,
        which is the copy taken at ENQUEUE: every in-flight write went to the processing
        file and to nothing the caller holds. ``record_task_execution_snapshot`` is one --
        SCT-028's re-stamp of the command the executor really spawned, after its
        post-claim reload of the definition -- so starting from the request alone
        discarded it, and the completed run reported the definition as it stood BEFORE
        an edit committed in that window. SQLite has no such gap: the metadata lives on
        the row ``settle_run_terminal`` updates in place and is carried forward for free,
        which is exactly why this backend has to do it deliberately. Same reason the
        recovery writer (``_settle_processing_file``) composes from the file, and the two
        terminal writers must not disagree about what a settled row remembers.

        The file wins on ``metadata`` key by key rather than wholesale, so a key only
        the request carries is not dropped by a store whose in-flight merges never saw
        it, and the caller's own outcome facts still land afterwards. ``pid`` and
        ``started_at`` come along for the same reason the metadata does: they exist only
        because ``mark_execution_started`` wrote them here.
        """

        try:
            stored = json.loads(processing_path.read_text(encoding="utf-8"))
        except Exception:
            # The payload composed from the request is still a truthful terminal record
            # of the fire; it just forgets what ran. Failing the completion instead would
            # leave the row ``running`` over bookkeeping.
            logger.debug(
                "failed to read in-flight state for %s while completing it",
                processing_path.name,
                exc_info=True,
            )
            return
        if not isinstance(stored, dict):
            return
        stored_metadata = stored.get("metadata")
        if isinstance(stored_metadata, dict):
            existing = payload.get("metadata")
            payload["metadata"] = {
                **(existing if isinstance(existing, dict) else {}),
                **stored_metadata,
            }
        for key in ("pid", "started_at"):
            if stored.get(key) is not None:
                payload[key] = stored[key]

    def settle_turn_participants(
        self,
        request: TaskExecutionRequest,
        run_ids: list[str],
        *,
        ok: bool,
        error: Optional[str] = None,
    ) -> None:
        if self._sqlite is not None:
            from storage.background import (
                settle_agent_runs_for_turn_in_connection,
                run_update_event_transaction,
            )

            with run_update_event_transaction(self._sqlite.engine) as conn:
                settle_agent_runs_for_turn_in_connection(
                    conn,
                    run_ids,
                    ok=ok,
                    error=error,
                )
            return
        self.complete(request, ok=ok, error=error)

