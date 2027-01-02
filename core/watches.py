"""Managed background watch persistence and runtime orchestration."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import os
import signal
import threading
import time
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timedelta, timezone
from functools import partial
from pathlib import Path
from typing import Any, Mapping, Optional
from uuid import uuid4

from config import paths
from config.atomic_io import write_atomic
from config.json_time import parse_iso_datetime
from core.watch_protocol import (
    DEFAULT_RETRY_EXIT_CODE,
    DONE_EXIT_CODE,
    DONE_EXIT_CODE_ENV,
    DONE_MARKER,
    LAST_DELIVERY_ENV,
    NO_EVENT_EXIT_CODE,
    NO_EVENT_MARKER,
    POLL_WAIT_ENV,
    POLL_WAIT_MAX_SECONDS,
    POLL_WAIT_MIN_SECONDS,
    POLL_WAIT_PREFIX,
    WATCH_ID_ENV,
)
from core import device_channel_release, watch_worker
from core.folder_health import FolderTimeout, read_folder
from core.agent_path import with_managed_tools
from core.caller_context import background_command_env
from core.command_runner import SupervisedCommandStartupError, run_supervised_command
from core.process_isolation import (
    DEFAULT_PROCESS_TERMINATE_TIMEOUT_SECONDS,
    PersistedProcessIdentity,
    inspect_process_identity,
    process_group_exists,
    process_identity_from_payload,
    reap_orphaned_process_tree,
    serialize_process_identity,
)
from core.read_attribution import count_watch, track_read_op
from core.runtime_work import (
    RuntimeWorkHandler,
    RuntimeWorkItem,
    RuntimeWorkLane,
    RuntimeWorkRegistrationToken,
)
from core.scheduled_tasks import TaskExecutionRequest, TaskExecutionStore
from storage.background_definitions import DefinitionReceipt, ResidentRows
from storage.background import (
    BOT_PAUSE,
    COMMAND_TIMED_OUT_METADATA_KEY,
    DEFINITION_CYCLE_COLUMNS,
    WATCH_CIRCUIT_BREAKER_METADATA_KEY as CIRCUIT_BREAKER_METADATA_KEY,
    WATCH_FOLLOW_UP_RUN_ID_METADATA_KEY as FOLLOW_UP_RUN_ID_METADATA_KEY,
    WATCH_HOOK_OUTCOME_CIRCUIT_REPAIR,
    WATCH_FAILURE_BACKOFF,
    WATCH_HOOK_OUTCOME_FAILURE_RETRY,
    WATCH_HOOK_OUTCOME_EVENT,
    WATCH_HOOK_OUTCOME_METADATA_KEY,
    WATCH_HOOK_OUTCOME_RETRYING,
    WATCH_HOOK_OUTCOME_WAITER_FAILURE,
    is_watch_failure_report,
    WATCH_LIFETIME_STARTED_AT_METADATA_KEY as LIFETIME_STARTED_AT_METADATA_KEY,
    WATCH_RETRY_NOTICE_ACTIVATION_METADATA_KEY as RETRY_NOTICE_ACTIVATION_METADATA_KEY,
    WATCH_RETRYING_SINCE_METADATA_KEY as RETRYING_SINCE_METADATA_KEY,
    WATCH_RECENT_EVENT_TIMESTAMPS_METADATA_KEY as RECENT_EVENT_TIMESTAMPS_METADATA_KEY,
    WATCH_TARGET_KIND_JOB,
    WATCH_TARGET_METADATA_KEY,
    DefinitionWriteConflict,
    DefinitionWriteExpectation,
    SQLiteBackgroundTaskStore,
    definition_resume_clear_columns,
    watch_activation_unchanged,
    watch_job_target,
    watch_metadata_after_resume,
)
from storage.harness_delivery import WITH_ITS_NOTE
from vibe import runtime
from vibe.i18n import t as i18n_t

logger = logging.getLogger(__name__)

# ``NO_EVENT_EXIT_CODE`` (imported above) marks a waiter that ran to completion and
# decided the cycle is not worth waking the Agent for. It is neither an event (exit 0,
# which authorises a hook) nor a failure (any other non-zero, which authorises a
# failure hook): the cycle is recorded, no hook is built, and the watch ends or
# re-arms quietly. Without it every terminal outcome costs an Agent turn, so waiters
# that can only report "nothing happened" -- green CI, filtered-out review chatter --
# had to either fire a useless turn or spin in forever mode.
#
# It lives in ``core.watch_protocol`` because the lifecycle projections in
# storage must agree that this code is a CLEAN ending.
#
# The code alone is NOT the signal. 64 is BSD ``sysexits`` EX_USAGE, so any watched
# command that rejects its own arguments or configuration exits with it -- and reading
# that as "nothing to report" would swallow the failure notice and, in forever mode,
# rerun the broken command indefinitely. A quiet cycle therefore has to say so: the
# waiter prints this marker, which a command that never heard of the protocol cannot
# emit by accident, and everything else keeps failing loudly.
# A quiet cycle's own output is logged rather than stored: it is diagnostic detail, not
# state, and the whole point of the code is that it costs nothing to reach. The limit is
# wider than an error squash because a suppressed summary lists every watched workflow.
NO_EVENT_SUMMARY_LOG_LIMIT = 1000
#: The count behind ``LAST_DELIVERY_ENV``, on the watch's own ``metadata``, bumped in the same
#: transaction as the follow-up it acknowledges. Entry: a positive ``int``, absent
#: until the first report is queued.
#:
#: Metadata rather than a lifecycle column because a delivery acknowledgement has a
#: DIFFERENT LIFETIME from cycle history: ``definition_resume_clear_columns`` clears
#: ``last_event_at`` when a ``once`` watch is resumed, correctly -- the resumed watch
#: begins a distinct cycle and its row must not claim an event it has not seen yet --
#: and a stamp that resets there tells the resumed waiter that the report it staged
#: cursors for was never delivered, so it reports the same activity again. What the
#: waiter needs is the one fact a resume must NOT rewrite: that the earlier report
#: left. This count only ever moves forward, for the life of the watch.
DELIVERY_ACK_METADATA_KEY = "delivered_reports"
WATCH_MIN_REARM_SECONDS = 5.0
WATCH_FOLLOW_UP_POLL_SECONDS = 2.0
#: Quiet stateless ``poll-wait`` cycles skip redundant SQLite start/result writes
#: while healthy and unchanged, refreshing ``last_started_at`` at most once per
#: heartbeat so ``vibe watch show`` stays within 15 minutes without burning WAL.
WATCH_POLL_WAIT_HEARTBEAT_SECONDS = 900.0
#: Grace window before persisting a steady-state stateless waiter's PID to
#: SQLite runtime state; normal multi-request GitHub looks (~7-9s) finish and
#: exit cleanly without touching SQLite, while any hung waiter (>30s) is
#: persisted for crash reaping.
WATCH_POLL_WAIT_PID_PERSIST_DELAY_SECONDS = 30.0
WATCH_EVENT_BURST_WINDOW_SECONDS = 60.0
WATCH_EVENT_BURST_LIMIT = 5
WATCH_CIRCUIT_OUTPUT_LIMIT = 2000
FOLLOW_UP_SLOT_READY = "ready"
FOLLOW_UP_SLOT_STOPPED = "stopped"
FOLLOW_UP_SLOT_LIFETIME_EXPIRED = "lifetime_expired"
#: Each look costs a row write, so not every second.
FOLDER_SILENT_RETRY_SECONDS = 5
WATCH_RECONCILE_INTERVAL_SECONDS = 2.0
#: Consecutive reconcile store errors that pause reconciliation. A paused lane
#: stops its fast retries and probes the store once per regular scan instead,
#: resuming on the first scan that reconciles cleanly.
WATCH_STORE_RECONCILE_PAUSE_FAILURES = 3
#: Backoff for one watch whose own store call raised: the watch sits out this
#: long before reconcile restarts it, doubling per consecutive failure. A cycle
#: result that commits proves its store path again and clears the backoff.
WATCH_STORE_RETRY_INITIAL_SECONDS = 30.0
WATCH_STORE_RETRY_MAX_SECONDS = 600.0
WATCH_RECOVERY_ENTRY_TIMEOUT_SECONDS = 2 * DEFAULT_PROCESS_TERMINATE_TIMEOUT_SECONDS
#: How often a job Watch looks at its job handle. The job host enforces the job's
#: own deadline on every look (J3), so this also bounds how late a deadline can be
#: enforced while no wrapper does.
WATCH_JOB_POLL_SECONDS = 1.0
#: Why a Watch stopped the job it owns (the job host records the first reason given).
JOB_STOP_WATCH_REMOVED = "watch_removed"
JOB_STOP_WATCH_DISABLED = "watch_disabled"
JOB_STOP_WATCH_LIFETIME = "watch_lifetime"
JOB_STOP_SESSION_ARCHIVED = "session_archived"
JOB_STOP_VIBE_STOP = "vibe_stop"
JOB_STOP_UNREADABLE = "watch_unreadable_state"


class JobWatchUpdateRefused(ValueError):
    """A job Watch takes only a new name, message, or lifetime: its job fixed the rest."""

    code = "job_watch_update_refused"

    def __init__(self, watch_id: str) -> None:
        super().__init__(
            f"watch {watch_id} waits on a running command: only its name, message, and lifetime can be changed"
        )
        self.watch_id = watch_id


def _publish_watch_definitions_updated(*, bookkeeping: bool = False) -> None:
    try:
        from core.inbox_events import publish_definitions_updated

        publish_definitions_updated(definition_type="watch", bookkeeping=bookkeeping)
    except Exception:
        logger.debug("watch definition wake failed", exc_info=True)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_utc_timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = parse_iso_datetime(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _lifetime_started_monotonic(watch: "ManagedWatch") -> float:
    """Project the durable armed-episode origin onto this event loop's clock."""

    now = datetime.now(timezone.utc)
    started_at = _parse_utc_timestamp(
        watch.metadata.get(LIFETIME_STARTED_AT_METADATA_KEY)
    ) or _parse_utc_timestamp(watch.created_at)
    elapsed = max(0.0, (now - started_at).total_seconds()) if started_at else 0.0
    return asyncio.get_running_loop().time() - elapsed


def _recent_event_timestamps(
    metadata: dict[str, Any],
    *,
    now: datetime,
) -> list[str]:
    values = metadata.get(RECENT_EVENT_TIMESTAMPS_METADATA_KEY)
    if not isinstance(values, list):
        return []
    cutoff = now.timestamp() - WATCH_EVENT_BURST_WINDOW_SECONDS
    recent: list[tuple[datetime, str]] = []
    for value in values:
        parsed = _parse_utc_timestamp(value)
        if parsed is not None and cutoff <= parsed.timestamp() <= now.timestamp():
            recent.append((parsed, str(value)))
    recent.sort(key=lambda item: item[0])
    return [value for _parsed, value in recent[-WATCH_EVENT_BURST_LIMIT:]]


def _path_signature(path: Path) -> Optional[tuple[int, int, int]]:
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    return (stat.st_mtime_ns, stat.st_size, stat.st_ino)


def _payload_float(payload: dict[str, Any], key: str, default: float) -> float:
    if key not in payload or payload.get(key) is None:
        return default
    return float(payload[key])


def _process_identity_from_runtime_entry(
    entry: dict[str, Any],
    pid: int,
) -> PersistedProcessIdentity | None:
    return process_identity_from_payload(entry.get("process_identity"), pid)


def _entry_updated_timestamp(entry: dict[str, Any]) -> float | None:
    updated_at = entry.get("updated_at")
    if not isinstance(updated_at, str) or not updated_at:
        return None
    try:
        return parse_iso_datetime(updated_at).timestamp()
    except ValueError:
        return None


def _legacy_pid_was_reused(entry: dict[str, Any], create_time: float) -> bool:
    updated_timestamp = _entry_updated_timestamp(entry)
    return updated_timestamp is not None and create_time > updated_timestamp


@dataclass
class ManagedWatch:
    id: str
    name: Optional[str]
    session_key: str
    session_id: Optional[str] = None
    agent_name: Optional[str] = None
    session_policy: Optional[str] = None
    command: list[str] = field(default_factory=list)
    shell_command: Optional[str] = None
    prefix: Optional[str] = None
    message: Optional[str] = None
    cwd: Optional[str] = None
    mode: str = "once"
    timeout_seconds: float = 21600.0
    lifetime_timeout_seconds: float = 0.0
    retry_exit_codes: list[int] = field(default_factory=lambda: [DEFAULT_RETRY_EXIT_CODE])
    retry_delay_seconds: float = 30.0
    post_to: Optional[str] = None
    deliver_key: Optional[str] = None
    enabled: bool = True
    created_at: str = field(default_factory=_utc_now_iso)
    updated_at: str = field(default_factory=_utc_now_iso)
    last_started_at: Optional[str] = None
    last_finished_at: Optional[str] = None
    retired_at: Optional[str] = None
    last_event_at: Optional[str] = None
    last_error: Optional[str] = None
    last_exit_code: Optional[int] = None
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def job_target(self) -> Optional[dict[str, Any]]:
        """The job handle this Watch waits on, or ``None`` for a waiter-command Watch."""

        return watch_job_target(self.metadata)

    @property
    def last_cycle_outcome(self) -> tuple[Optional[int], Optional[str]]:
        """Return the last completed cycle's exit code and error as one snapshot."""

        namespace = self.__dict__
        return namespace["last_exit_code"], namespace["last_error"]

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["last_exit_code"], payload["last_error"] = self.last_cycle_outcome
        return payload

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "ManagedWatch":
        metadata = payload.get("metadata") if isinstance(payload.get("metadata"), dict) else {}
        # A job Watch has no waiter, so no waiter exit code is ever retried.
        default_retry_codes = [] if watch_job_target(metadata) else [DEFAULT_RETRY_EXIT_CODE]
        return cls(
            id=str(payload.get("id") or uuid4().hex[:12]),
            name=(str(payload["name"]).strip() if payload.get("name") is not None else None) or None,
            session_key=str(payload.get("session_key") or ""),
            session_id=(str(payload["session_id"]).strip() if payload.get("session_id") else None),
            agent_name=(str(payload["agent_name"]).strip() if payload.get("agent_name") else None),
            session_policy=(str(payload["session_policy"]).strip() if payload.get("session_policy") else None),
            command=list(payload.get("command") or []),
            shell_command=(str(payload["shell_command"]).strip() if payload.get("shell_command") else None) or None,
            prefix=(str(payload["prefix"]).strip() if payload.get("prefix") else None) or None,
            message=(str(payload["message"]).strip() if payload.get("message") else None) or None,
            cwd=(str(payload["cwd"]).strip() if payload.get("cwd") else None) or None,
            mode=str(payload.get("mode") or "once"),
            timeout_seconds=_payload_float(payload, "timeout_seconds", 21600.0),
            lifetime_timeout_seconds=_payload_float(payload, "lifetime_timeout_seconds", 0.0),
            retry_exit_codes=[int(code) for code in (payload.get("retry_exit_codes") or default_retry_codes)],
            retry_delay_seconds=_payload_float(payload, "retry_delay_seconds", 30.0),
            post_to=payload.get("post_to"),
            deliver_key=payload.get("deliver_key"),
            enabled=bool(payload.get("enabled", True)),
            created_at=str(payload.get("created_at") or _utc_now_iso()),
            updated_at=str(payload.get("updated_at") or _utc_now_iso()),
            last_started_at=payload.get("last_started_at"),
            last_finished_at=payload.get("last_finished_at"),
            retired_at=payload.get("retired_at"),
            last_event_at=payload.get("last_event_at"),
            last_error=payload.get("last_error"),
            last_exit_code=(int(payload["last_exit_code"]) if payload.get("last_exit_code") is not None else None),
            metadata=metadata,
        )


def _delivered_reports(watch: ManagedWatch) -> int:
    """How many of this watch's event reports have been queued as a follow-up.

    Anything that is not a positive ``int`` reads as none: a row from before the count
    existed, or metadata some other writer corrupted. That direction is the safe one --
    a waiter comparing against a count that went backwards reports its staged event a
    second time, where one that went forwards would advance past activity it never
    delivered.
    """

    value = watch.metadata.get(DELIVERY_ACK_METADATA_KEY)
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def _missing_watch_cwd_error(watch: ManagedWatch) -> Optional[str]:
    if not watch.cwd or Path(watch.cwd).is_dir():
        return None
    return f"watch working directory no longer exists or is not a directory: {watch.cwd}"


def _watch_spawn_cwd(watch: ManagedWatch) -> str:
    if watch.cwd:
        return watch.cwd
    stable_cwd = paths.get_vibe_remote_dir()
    stable_cwd.mkdir(parents=True, exist_ok=True)
    return str(stable_cwd)


class ManagedWatchStore:
    def __init__(self, path: Optional[Path] = None):
        self.path = path or paths.get_watches_path()
        self._sqlite = SQLiteBackgroundTaskStore() if path is None else None
        self._signature: Optional[tuple[int, int, int]] = None
        #: The published mirror. It is replaced, never changed in place: a writer edits
        #: a private copy of an entry and publishes it only once its write has landed,
        #: and a reload builds a new dict. A reader therefore takes no lock -- one dict
        #: reference is one consistent mirror -- so the controller loop never waits
        #: behind a writer holding ``_mirror_lock`` across SQLite I/O on a worker
        #: thread (#2705), and never sees an edit the database has not accepted.
        self._watches: dict[str, ManagedWatch] = {}
        #: Serializes the writers of this mirror: a durable write and the publication
        #: reflecting it are one section, so a same-store reload cannot replace a newer
        #: committed entry with an older one. Readers do not take it. This must be
        #: reentrant: ``_write_watch`` reloads through both its refused-write and
        #: failed-write paths, so replacing the RLock with Lock would self-deadlock.
        self._mirror_lock = threading.RLock()
        #: Set when a failed write left this mirror INCOMPLETE, cleared by the reload
        #: that repairs it. See ``maybe_reload`` and ``_reload_after_lost_write``.
        self._resident_rows: list[tuple] | None = None
        self._reload_required = False
        if self._sqlite is not None:
            self._sqlite.track_definition_changes()
        self.load()

    def load(self) -> None:
        with self._mirror_lock:
            if self._sqlite is not None:
                with track_read_op("watch_store_reload"):
                    baseline = ResidentRows()
                    self._watches = {
                        item["id"]: ManagedWatch.from_dict(item)
                        for item in self._sqlite.list_watches(include_retired=False, enrich=False, resident_rows=baseline)
                    }
                    self._resident_rows = baseline
                count_watch("actual_reloads")
                count_watch("resident_rows", len(self._watches))
                self._reload_required = False
                return
            if not self.path.exists():
                self._watches = {}
                self._signature = None
                self._reload_required = False
                return
            try:
                payload = json.loads(self.path.read_text(encoding="utf-8"))
            except Exception as exc:
                logger.error("Failed to load managed watches: %s", exc)
                self._watches = {}
                self._signature = None
                return

            raw_watches = payload.get("watches", []) if isinstance(payload, dict) else []
            watches: dict[str, ManagedWatch] = {}
            for item in raw_watches:
                if not isinstance(item, dict):
                    continue
                watch = ManagedWatch.from_dict(item)
                watches[watch.id] = watch
            self._watches = watches
            self._signature = _path_signature(self.path)
            self._reload_required = False

    def maybe_reload(self) -> bool:
        """Refresh the mirror when the database changed -- or when WE know it is stale.

        HFR-277, the task store's twin. The probe behind ``self._sqlite.maybe_reload``
        is ``PRAGMA data_version``, which only moves for a COMMITTED write by another
        connection. The write that drops an entry in ``_reload_after_lost_write`` ROLLED
        BACK, so data_version is unchanged and every later call here answered "nothing
        changed": the dropped watch stayed invisible to ``reconcile_watches`` -- which
        picks what runs out of exactly this dict -- while its row sat enabled in SQLite,
        durably, until a restart or an unrelated commit bumped the counter.

        ``_reload_required`` is in-process state rather than a database column on
        purpose: it describes THIS mirror, not the data, and a restart reloads from
        SQLite anyway, so there is nothing for it to survive. Making it durable would
        also mean writing to the database that was just proven unwritable. Only ``load``
        clears it, so a reload that fails again is retried on every later tick.

        A reload that fails after the probe reported a commit sets the same flag: the
        probe has consumed that commit, and without the flag a definition created
        during a store outage stays invisible until some unrelated commit.
        """

        count_watch("reload_calls")
        with self._mirror_lock:
            if self._sqlite is not None:
                changed = self._sqlite.resident_changed("watch", self._resident_rows)
                if self._reload_required:
                    try:
                        self.load()
                    except Exception:
                        # Still unreachable. Keep the flag and the incomplete mirror, and
                        # report "nothing changed" -- the retry is the next tick's.
                        logger.exception(
                            "Could not reload managed watches; the live store stays "
                            "stale until a later attempt succeeds"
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

    def _save(self, watches: Optional[dict[str, ManagedWatch]] = None) -> None:
        """Write ``watches`` -- by default the published mirror -- to the file backend."""

        with self._mirror_lock:
            if self._sqlite is not None:
                return
            self.path.parent.mkdir(parents=True, exist_ok=True)
            if watches is None:
                watches = self._watches
            payload = {
                "watches": [
                    watch.to_dict()
                    for watch in sorted(
                        watches.values(),
                        key=lambda item: (item.created_at, item.id),
                    )
                ]
            }
            write_atomic(self.path, json.dumps(payload, indent=2))
            self._signature = _path_signature(self.path)

    def list_watches(self) -> list[ManagedWatch]:
        return sorted(self._watches.values(), key=lambda item: (item.created_at, item.id))

    def list_watches_for_recovery(self) -> list[ManagedWatch]:
        """Return a strict, current snapshot suitable for process recovery."""
        if self._sqlite is not None:
            raw_watches = self._sqlite.list_watches(enrich=False)
        elif not self.path.exists():
            raw_watches = []
        else:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(payload, dict) or not isinstance(payload.get("watches"), list):
                raise ValueError("managed watch store must contain a watches list")
            raw_watches = payload["watches"]

        watches: list[ManagedWatch] = []
        seen_ids: set[str] = set()
        for item in raw_watches:
            if not isinstance(item, dict):
                raise ValueError("managed watch store contains an invalid watch entry")
            watch_id = item.get("id")
            if not isinstance(watch_id, str) or not watch_id or watch_id in seen_ids:
                raise ValueError("managed watch store contains a missing or duplicate watch id")
            command = item.get("command")
            if command is not None and (
                not isinstance(command, list)
                or any(not isinstance(part, str) for part in command)
                or (command and not command[0])
            ):
                raise ValueError(f"managed watch {watch_id} contains an invalid command")
            shell_command = item.get("shell_command")
            if shell_command is not None and not isinstance(shell_command, str):
                raise ValueError(f"managed watch {watch_id} contains an invalid shell command")
            watch = ManagedWatch.from_dict(item)
            watches.append(watch)
            seen_ids.add(watch.id)
        return sorted(watches, key=lambda item: (item.created_at, item.id))

    def get_watch(self, watch_id: str) -> Optional[ManagedWatch]:
        watch = self._watches.get(watch_id)
        if watch is None and self._sqlite is not None and not self._reload_required:
            # History remains addressable, but never becomes resident again just
            # because a result writer or a CLI command reads it.
            row = self._sqlite.get_definition_record("watch", watch_id)
            if row is not None and row.get("retired_at") is not None:
                return ManagedWatch.from_dict(row)
        return watch

    def _required_watch(self, watch_id: str) -> ManagedWatch:
        watch = self.get_watch(watch_id)
        if watch is None:
            raise KeyError(watch_id)
        return watch

    def _publish(self, watch: ManagedWatch) -> None:
        if self._sqlite is not None and watch.retired_at is not None:
            self._unpublish(watch.id)
        else:
            self._resident_rows = None
            self._watches = {**self._watches, watch.id: watch}

    def _unpublish(self, watch_id: str) -> None:
        if watch_id in self._watches:
            self._resident_rows = None
            self._watches = {key: value for key, value in self._watches.items() if key != watch_id}

    @staticmethod
    def _read_state(watch: ManagedWatch) -> DefinitionWriteExpectation:
        """The guarded state a full-row payload for ``watch`` is derived from.

        The task-store twin, for the same reason: ``ManagedWatch`` is a mirror of the
        stored row, every writer below edits a few fields and writes them ALL back,
        and the dataclass has no ``deleted_at`` to write back at all.
        """

        return DefinitionWriteExpectation.from_read(
            session_id=watch.session_id,
            enabled=watch.enabled,
            deleted_at=None,
            metadata=watch.metadata,
        )

    @property
    def sqlite_backend(self) -> Optional[SQLiteBackgroundTaskStore]:
        """The SQLite backend behind this store, or ``None`` for the file backend.

        The guard ``_write_watch`` applies lives in SQLite; the file backend has no
        compare-and-set at all. Exposed so a caller can ask whether a guarded stamp and
        an outbox row can be committed together (HFR-269).
        """

        return self._sqlite

    def _write_watch(
        self,
        watch: ManagedWatch,
        expect: DefinitionWriteExpectation,
        *,
        queued_run: Optional[dict[str, Any]] = None,
        expected_enabled_agent_id: Optional[str] = None,
        expected_reference_agent_id: Optional[str] = None,
        require_activation: Optional[str] = None,
        bookkeeping: bool = False,
    ) -> bool:
        """Persist a whole watch row; ``False`` means the guard refused the write.

        ``queued_run`` is an ``agent_runs`` outbox payload this write AUTHORISES; it is
        committed in the SAME transaction as the row (HFR-269), so a refusal or a
        failure leaves neither behind. Only the SQLite backend can do that, and passing
        one to the file backend is a caller bug -- see ``sqlite_backend``.

        EVERY way this write can fail to land reloads the mirror (HFR-271). Callers pass
        a detached candidate, never the published entry, so a reader cannot see the
        edit before it lands (#2705); a landed write replaces the published entry's
        complete namespace in one assignment. Existing references stay current, while
        readers capture the immutable ``last_cycle_outcome`` from one published
        namespace. If the write does not stick, its mutation must not either. Reloading on the
        ``False`` return alone was half the job -- a raised exception rolls the
        transaction back just as completely, and left the process serving edits the
        database never accepted. ``reconcile_watches`` chooses which watches keep
        running from this dict, ``_read_state`` derives the NEXT compare-and-set's
        expectation from it, and ``_watch_store_call`` swallows the exception, so
        nothing downstream would ever have corrected it.
        """

        def _publish_snapshot() -> None:
            self._resident_rows = None
            cached = self._watches.get(watch.id)
            if cached is None:
                self._publish(watch)
            elif cached is not watch:
                # Preserve mutation-result identity; outcome readers capture this
                # namespace once rather than reading across its publication point.
                cached.__dict__ = watch.__dict__
            if self._sqlite is not None and watch.retired_at is not None:
                self._unpublish(watch.id)

        # The activation a retry stamp was decided in must still be the stored one in
        # the UPDATE itself: a pause and resume can land between this store's reload
        # and its write (#4015 review).
        activation_guard = (
            (watch_activation_unchanged(require_activation),) if require_activation is not None else ()
        )
        with self._mirror_lock:
            receipt = DefinitionReceipt(watch.id, "watch")
            baseline, self._resident_rows = self._resident_rows, None
            try:
                if self._sqlite is None:
                    if queued_run is not None:
                        raise ValueError(
                            "a file-backed watch store cannot commit a queued run with the watch row"
                        )
                    self._save({**self._watches, watch.id: watch})
                    landed = True
                elif queued_run is None:
                    landed = self._sqlite.upsert_watch(
                        watch.to_dict(),
                        receipt=receipt,
                        expect=expect,
                        expected_enabled_agent_id=expected_enabled_agent_id,
                        expected_reference_agent_id=expected_reference_agent_id,
                        extra_predicates=activation_guard,
                    )
                else:
                    landed = self._sqlite.upsert_watch_with_queued_run(
                        watch.to_dict(), expect=expect, run_payload=queued_run, extra_predicates=activation_guard,
                        receipt=receipt,
                    )
            except Exception:
                self._reload_after_lost_write(watch.id)
                raise
            if not landed:
                self._reload_after_lost_write(watch.id)
            elif not receipt.captured:
                _publish_snapshot()
            else:
                try:
                    if receipt.row is None:
                        self._unpublish(watch.id)
                    else:
                        item = self._sqlite.resident_definition(receipt.row, self._sqlite._watch_from_row)
                        watch = ManagedWatch.from_dict(item)
                        _publish_snapshot()
                    if not self._reload_required:
                        self._resident_rows = receipt.patch(baseline)
                except Exception:
                    # The outbox may have committed. Repair, never authorize replay.
                    self._reload_after_lost_write(watch.id)
        if not landed:
            return False
        if bookkeeping:
            _publish_watch_definitions_updated(bookkeeping=True)
        else:
            _publish_watch_definitions_updated()
        return True

    def _reload_after_lost_write(self, watch_id: str) -> None:
        """Drop a mirror entry the database did not accept, reloading if it can.

        The reload itself can fail -- the fault that killed the write is usually still
        there. Keeping the mutated entry would be the worse answer of the two, so it is
        dropped: an absent watch reads as "gone" to ``reconcile_watches`` and stops that
        watch, where a stale one keeps it running against state the database never had,
        and ``maybe_reload`` restores it as soon as the database is reachable again --
        which it can only do because dropping the entry also marks the mirror as needing
        an UNCONDITIONAL reload (HFR-277). The failed write rolled back, so ``PRAGMA
        data_version`` never moved and the probe alone would report "nothing changed"
        forever.
        """

        with self._mirror_lock:
            try:
                self.load()
            except Exception:
                logger.exception(
                    "Could not reload managed watches after a failed write; dropping the "
                    "stale mirror entry for %s",
                    watch_id,
                )
                self._unpublish(watch_id)
                self._signature = None
                self._reload_required = True

    def upsert_watch(
        self,
        watch: ManagedWatch,
        *,
        expected_enabled_agent_id: Optional[str] = None,
        expected_reference_agent_id: Optional[str] = None,
    ) -> ManagedWatch:
        """Create or adopt a whole watch row (unguarded: the payload is not a re-read).

        The mirror rolls back with the write here too (HFR-275). This is the one entry
        point that can add an id the database has never seen, and a phantom is worse than
        a stale edit: ``reconcile_watches`` would START a watch whose creation the caller
        was told had FAILED, spawning its command and posting its output on every tick,
        with no durable row to stop it and nothing to reload it away.
        """

        with self._mirror_lock:
            watch.updated_at = _utc_now_iso()
            try:
                if self._sqlite is not None:
                    # No ``expect``: the create/adopt entry point (``add_watch``), whose
                    # payload is not derived from a stored row.
                    self._sqlite.upsert_watch(
                        watch.to_dict(),
                        expected_enabled_agent_id=expected_enabled_agent_id,
                        expected_reference_agent_id=expected_reference_agent_id,
                    )
                    if expected_reference_agent_id is not None:
                        self.load()
                else:
                    self._save({**self._watches, watch.id: watch})
            except Exception:
                self._reload_after_lost_write(watch.id)
                raise
            # Published only once the row has landed (#2705); a reference-checked
            # SQLite write was reloaded above.
            if self._sqlite is not None and expected_reference_agent_id is not None:
                result = self._required_watch(watch.id)
            else:
                self._publish(watch)
                result = watch
        _publish_watch_definitions_updated()
        return result

    def add_watch(
        self,
        *,
        name: Optional[str],
        session_key: str,
        command: list[str],
        shell_command: Optional[str],
        prefix: Optional[str],
        cwd: Optional[str],
        mode: str,
        timeout_seconds: float,
        lifetime_timeout_seconds: float,
        retry_exit_codes: list[int],
        retry_delay_seconds: float,
        post_to: Optional[str],
        deliver_key: Optional[str],
        session_id: Optional[str] = None,
        agent_name: Optional[str] = None,
        session_policy: Optional[str] = None,
        message: Optional[str] = None,
        metadata: Optional[dict[str, Any]] = None,
        expected_enabled_agent_id: Optional[str] = None,
        expected_reference_agent_id: Optional[str] = None,
        user_context: Any = None,
    ) -> ManagedWatch:
        from core.vibe_agents import ensure_agent_name_access
        from storage.resource_access_service import (
            ensure_harness_definition_write,
            metadata_with_resource_user_context,
        )

        ensure_harness_definition_write(user_context)
        ensure_agent_name_access(agent_name, user_context=user_context)
        metadata = metadata_with_resource_user_context(metadata, user_context)
        DefinitionWriteExpectation().preserve_bot_state(metadata)
        watch = ManagedWatch(
            id=uuid4().hex[:12],
            name=name,
            session_key=session_key,
            session_id=session_id,
            agent_name=agent_name,
            session_policy=session_policy or ("existing" if session_id or session_key else None),
            command=command,
            shell_command=shell_command,
            prefix=prefix,
            message=message or prefix,
            cwd=cwd,
            mode=mode,
            timeout_seconds=timeout_seconds,
            lifetime_timeout_seconds=lifetime_timeout_seconds,
            retry_exit_codes=retry_exit_codes,
            retry_delay_seconds=retry_delay_seconds,
            post_to=post_to,
            deliver_key=deliver_key,
            metadata=metadata,
        )
        watch.metadata[LIFETIME_STARTED_AT_METADATA_KEY] = watch.created_at
        return self.upsert_watch(
            watch,
            expected_enabled_agent_id=expected_enabled_agent_id,
            expected_reference_agent_id=expected_reference_agent_id,
        )

    def adopt_or_create_job_watch(
        self,
        job: Mapping[str, Any],
        *,
        agent_name: Optional[str] = None,
        session_key: str = "",
        post_to: Optional[str] = None,
        deliver_key: Optional[str] = None,
        message: Optional[str] = None,
        metadata: Optional[dict[str, Any]] = None,
        user_context: Any = None,
        unverifiable_remote: bool = False,
    ) -> str:
        """The id of the Watch that owns ``job`` (its ``meta.json``), created if none does.

        Recovery invariant J6: keyed by ``job_id``, so a hand-over repeated after a
        crash gets the same Watch back, even one removed since. The Watch is a
        ``once`` Watch on the job's Session, delivered through Watch's existing
        follow-up path; its cycle waits on the job and never runs anything.

        Raising means no Watch owns the job, so it raises only once a lookup has
        confirmed that: the owner is looked up before anything that could refuse a new
        Watch (the caller's access, the Agent, the job record's shape), and again
        before a refusal escapes, in case a concurrent hand-over created it meanwhile.
        Once the row is committed this returns its id: a failed mirror refresh
        afterwards is logged, never raised.
        """

        job_id = job.get("job_id")
        owner = self.find_job_watch(job_id)
        if owner is not None:
            return owner
        try:
            return self._create_job_watch(
                job,
                agent_name=agent_name,
                session_key=session_key,
                post_to=post_to,
                deliver_key=deliver_key,
                message=message,
                metadata=metadata,
                user_context=user_context,
                unverifiable_remote=unverifiable_remote,
            )
        except Exception:
            try:
                owner = self.find_job_watch(job_id)
            except Exception:
                owner = None
            if owner is not None:
                return owner
            raise

    def _create_job_watch(
        self,
        job: Mapping[str, Any],
        *,
        agent_name: Optional[str],
        session_key: str,
        post_to: Optional[str],
        deliver_key: Optional[str],
        message: Optional[str],
        metadata: Optional[dict[str, Any]],
        user_context: Any,
        unverifiable_remote: bool = False,
    ) -> str:
        from core.vibe_agents import ensure_agent_name_access
        from storage.resource_access_service import RESOURCE_USER_CONTEXT_METADATA_KEY, ensure_harness_definition_write

        target = _job_target_from_meta(job)
        if unverifiable_remote:
            # The job's Turn was remote but its authorization cannot be verified: the
            # Watch still owns the job (no command runs without an owner), and it never
            # follows up (``watch_allows_runtime``).
            authority = (RESOURCE_USER_CONTEXT_METADATA_KEY, JOB_WATCH_AUTHORIZATION_METADATA_KEY)
            watch_metadata = {key: value for key, value in (metadata or {}).items() if key not in authority}
            watch_metadata[RESOURCE_USER_CONTEXT_METADATA_KEY] = dict(UNVERIFIABLE_REMOTE_AUTHORIZATION)
        else:
            ensure_harness_definition_write(user_context)
            ensure_agent_name_access(agent_name, user_context=user_context)
            watch_metadata = _with_job_watch_authority(metadata, user_context)
        watch_metadata[WATCH_TARGET_METADATA_KEY] = target
        watch = ManagedWatch(
            id=uuid4().hex[:12],
            name=None,
            session_key=session_key,
            session_id=str(job["session_id"]),
            agent_name=agent_name,
            session_policy="existing",
            command=[],
            # What the read model shows for a job Watch; never written as a waiter.
            shell_command=target["command"] or None,
            message=message,
            cwd=str(job.get("cwd") or "") or None,
            mode="once",
            timeout_seconds=0.0,
            retry_exit_codes=[],
            retry_delay_seconds=0.0,
            post_to=post_to,
            deliver_key=deliver_key,
            metadata=watch_metadata,
        )
        watch.metadata[LIFETIME_STARTED_AT_METADATA_KEY] = watch.created_at
        if self._sqlite is not None:
            watch_id = self._sqlite.adopt_or_create_job_watch(watch.to_dict())
            try:
                self.load()
            except Exception:
                logger.warning(
                    "Job %s is Watch %s, but the watch mirror could not be refreshed",
                    target["job_id"],
                    watch_id,
                    exc_info=True,
                )
        else:
            with self._mirror_lock:
                owner = self.find_job_watch(target["job_id"])
                if owner is not None:
                    return owner
                try:
                    self._save({**self._watches, watch.id: watch})
                except Exception:
                    self._reload_after_lost_write(watch.id)
                    raise
                self._publish(watch)
            watch_id = watch.id
        _publish_watch_definitions_updated()
        return watch_id

    def find_job_watch(self, job_id: Any) -> Optional[str]:
        """The id of the Watch that owns or owned ``job_id`` (J6), or ``None``."""

        if self._sqlite is not None:
            return self._sqlite.find_job_watch(job_id)
        for watch in self._watches.values():
            target = watch.job_target
            if target is not None and target["job_id"] == job_id:
                return watch.id
        return None

    def list_job_watch_targets(self) -> list[dict[str, Any]]:
        """Job Watches whose job may still need its owner (``SQLiteBackgroundTaskStore.list_job_watch_targets``).

        The file backend has no removed rows to report: a removed file-backed Watch is gone.
        """

        if self._sqlite is not None:
            return self._sqlite.list_job_watch_targets()
        return [
            {"id": watch.id, "enabled": watch.enabled, "deleted": False, "session_archived": False, "target": target}
            for watch in self._watches.values()
            if (target := watch.job_target) is not None and not target.get("released_at")
        ]

    def job_watch_settled(self, job_id: str) -> bool:
        """The Watch half of J5 for ``LocalJobHost.prune``: no Watch still manages ``job_id``."""

        if self._sqlite is not None:
            return self._sqlite.job_watch_settled(job_id)
        return all(target["job_id"] != job_id for target in (row["target"] for row in self.list_job_watch_targets()))

    def release_job_watch(self, watch_id: str, *, released_at: str) -> None:
        """Record that ``watch_id`` has no job left to manage, so the ownership sweep stops visiting it."""

        with self._mirror_lock:
            landed = self._sqlite is not None and self._sqlite.release_job_watch(watch_id, released_at=released_at)
            cached = self._watches.get(watch_id)
            target = cached.job_target if cached is not None else None
            if cached is not None and target is not None:
                released = {
                    **cached.metadata,
                    WATCH_TARGET_METADATA_KEY: {**target, "released_at": released_at},
                }
                if self._sqlite is None:
                    self._save({**self._watches, watch_id: replace(cached, metadata=released)})
                    landed = True
                self._resident_rows = None
                cached.metadata = released
        if landed:
            _publish_watch_definitions_updated()

    def remove_watch(self, watch_id: str) -> bool:
        """Delete a watch; the mirror rolls back with the delete (HFR-275).

        The safer direction of the same class -- an entry dropped here reads as "gone"
        and stops the watch -- but silently, and NOT self-healing: with the row still
        there and unchanged, ``maybe_reload`` sees no external write, so the watch the
        user was told could not be deleted just stops until the process restarts.
        """

        with self._mirror_lock:
            if self.get_watch(watch_id) is None:
                return False
            try:
                if self._sqlite is not None:
                    self._sqlite.remove_task(watch_id)
                else:
                    self._save({key: value for key, value in self._watches.items() if key != watch_id})
            except Exception:
                self._reload_after_lost_write(watch_id)
                raise
            self._unpublish(watch_id)
        _publish_watch_definitions_updated()
        return True

    def set_enabled(self, watch_id: str, enabled: bool) -> ManagedWatch:
        with self._mirror_lock:
            # A private copy: the published entry changes only once the write lands.
            watch = replace(self._required_watch(watch_id))
            expect = self._read_state(watch)
            if enabled and not watch.enabled:
                # First, because it may refuse (a job Watch): nothing is mutated yet.
                resumed_metadata = watch_metadata_after_resume(
                    watch.metadata,
                    resumed_at=_utc_now_iso(),
                )
                # Same field split the storage layer applies to the Harness UI's
                # toggle, so the two doorways cannot drift apart again.
                self._clear_cycle_state(
                    watch,
                    definition_resume_clear_columns("watch", watch.mode),
                )
                watch.metadata = resumed_metadata
            watch.enabled = enabled
            watch.metadata = dict(watch.metadata or {})
            watch.metadata.pop(BOT_PAUSE, None)
            watch.updated_at = _utc_now_iso()
            if not self._write_watch(watch, expect):
                # Same as the task side: this payload also restores ``last_error`` and the
                # Session binding, so a pause/resume that lost to a teardown must fail
                # loudly rather than quietly undo it.
                raise DefinitionWriteConflict(watch_id, definition_type="watch")
            return self._required_watch(watch_id)

    def update_watch(
        self,
        watch_id: str,
        *,
        expected_state: DefinitionWriteExpectation | None = None,
        name: Optional[str],
        session_key: str,
        session_id: Optional[str],
        command: list[str],
        shell_command: Optional[str],
        prefix: Optional[str],
        cwd: Optional[str],
        mode: str,
        timeout_seconds: float,
        lifetime_timeout_seconds: float,
        retry_exit_codes: list[int],
        retry_delay_seconds: float,
        post_to: Optional[str],
        deliver_key: Optional[str],
        agent_name: Optional[str] = None,
        session_policy: Optional[str] = None,
        message: Optional[str] = None,
        metadata: Optional[dict[str, Any]] = None,
        expected_enabled_agent_id: Optional[str] = None,
        expected_reference_agent_id: Optional[str] = None,
        user_context: Any = None,
    ) -> ManagedWatch:
        from core.vibe_agents import ensure_agent_name_access
        from storage.resource_access_service import (
            ensure_harness_definition_write,
            metadata_with_resource_user_context,
        )

        ensure_harness_definition_write(user_context)
        ensure_agent_name_access(agent_name, user_context=user_context)
        with self._mirror_lock:
            # A private copy: the published entry changes only once the write lands.
            watch = replace(self._required_watch(watch_id))
            # A historical reread must not replace the expectation belonging to
            # the caller's already-resolved update payload.
            expect = expected_state or self._read_state(watch)
            if watch.job_target is not None:
                # A job Watch is a read-only projection of its job: the hand-over fixed
                # its Session, Agent, delivery, and waiter. Only what it says and how
                # long it may wait can change (an allowlist, so a new field is fixed too).
                requested = {
                    "session_key": session_key,
                    "session_id": session_id,
                    "agent_name": agent_name,
                    "session_policy": session_policy if session_policy is not None else watch.session_policy,
                    "post_to": post_to,
                    "deliver_key": deliver_key,
                    "metadata": metadata if metadata is not None else watch.metadata,
                    "command": command,
                    "shell_command": shell_command,
                    "cwd": cwd,
                    "mode": mode,
                    "timeout_seconds": timeout_seconds,
                    "retry_exit_codes": retry_exit_codes,
                    "retry_delay_seconds": retry_delay_seconds,
                }
                if any(value != getattr(watch, field) for field, value in requested.items()):
                    raise JobWatchUpdateRefused(watch_id)
            waiter_lifecycle_changed = (
                mode != watch.mode
                or command != watch.command
                or shell_command != watch.shell_command
                or cwd != watch.cwd
            )
            rearm = (
                waiter_lifecycle_changed and watch.mode == "forever" and watch.retired_at
                and watch.last_exit_code == DONE_EXIT_CODE and not watch.last_error
            )
            if mode != watch.mode:
                # A mode change starts a new lifecycle. Completion and failure
                # metadata from the old mode remains available in run history, but
                # must not determine the definition state under the new mode.
                self._clear_cycle_state(watch, DEFINITION_CYCLE_COLUMNS)
            watch.name = name
            watch.session_key = session_key
            watch.session_id = session_id
            watch.agent_name = agent_name
            if session_policy is None:
                session_policy = watch.session_policy or (
                    "existing" if session_id or session_key else None
                )
            watch.session_policy = session_policy
            watch.command = command
            watch.shell_command = shell_command
            watch.prefix = prefix
            watch.message = message or prefix
            watch.cwd = cwd
            watch.mode = mode
            watch.timeout_seconds = timeout_seconds
            watch.lifetime_timeout_seconds = lifetime_timeout_seconds
            watch.retry_exit_codes = retry_exit_codes
            watch.retry_delay_seconds = retry_delay_seconds
            watch.post_to = post_to
            watch.deliver_key = deliver_key
            # An update re-authors the Watch to its updater; a job Watch records that
            # authority explicitly, like its hand-over did.
            with_authority = (
                _with_job_watch_authority if watch.job_target is not None else metadata_with_resource_user_context
            )
            watch.metadata = with_authority(metadata if metadata is not None else watch.metadata, user_context)
            expect.preserve_bot_state(watch.metadata)
            if rearm:
                self._clear_cycle_state(watch, definition_resume_clear_columns("watch", mode))
                watch.metadata = watch_metadata_after_resume(watch.metadata, resumed_at=_utc_now_iso())
                watch.enabled = True
            elif waiter_lifecycle_changed:
                watch.metadata = dict(watch.metadata)
                watch.metadata.pop(RECENT_EVENT_TIMESTAMPS_METADATA_KEY, None)
                watch.metadata.pop(WATCH_FAILURE_BACKOFF, None)
            watch.updated_at = _utc_now_iso()
            if not self._write_watch(
                watch,
                expect,
                expected_enabled_agent_id=expected_enabled_agent_id,
                expected_reference_agent_id=expected_reference_agent_id,
            ):
                # The edit did NOT land. ``cmd_watch_update`` turns this into a non-zero
                # exit with an error payload instead of echoing an unwritten watch.
                raise DefinitionWriteConflict(watch_id, definition_type="watch")
            if expected_reference_agent_id is not None:
                self.load()
            return self._required_watch(watch_id)

    @staticmethod
    def _clear_cycle_state(watch: ManagedWatch, columns: tuple[str, ...]) -> None:
        # The same columns ``set_definition_enabled`` nulls out, applied to the
        # in-memory mirror.
        for column in columns:
            setattr(watch, column, None)

    def is_activation_live(self, watch_id: str, activation: str) -> bool:
        """Read-only guard: verify the Watch still exists, is enabled, and shares ``activation``."""
        with self._mirror_lock:
            self.maybe_reload()
            watch = self._watches.get(watch_id)
            if watch is None or not watch.enabled:
                return False
            return str((watch.metadata or {}).get(LIFETIME_STARTED_AT_METADATA_KEY) or "") == activation

    def mark_cycle_start(self, watch_id: str, *, started_at: str | None = None) -> bool:
        with self._mirror_lock:
            self.maybe_reload()
            published = self._watches.get(watch_id)
            if published is None:
                return False
            expect = self._read_state(published)
            # A private copy: the published entry changes only once the write lands.
            watch = replace(published)
            watch.last_started_at = started_at or _utc_now_iso()
            # The outcome pair describes the last completed cycle. Keep it stable while
            # the next cycle is in flight; ``mark_cycle_result`` owns both fields.
            watch.updated_at = _utc_now_iso()
            # A runtime stamp: a lost write is reported by the return value, not by an
            # exception through the supervisor loop.
            return self._write_watch(watch, expect, bookkeeping=True)

    def mark_cycle_result(
        self,
        watch_id: str,
        *,
        exit_code: Optional[int],
        error: Optional[str],
        started_at: Optional[str] = None,
        event_detected: bool = False,
        acknowledge_event: bool = True,
        disable: bool = False,
        pause: bool = False,
        metadata_updates: Optional[dict[str, Any]] = None,
        queued_run: Optional[dict[str, Any]] = None,
        require_activation: Optional[str] = None,
        require_definition: ManagedWatch | None = None,
    ) -> bool:
        """Stamp a cycle's outcome; ``False`` means the store refused the write.

        ``require_activation``: refuse unless the Watch, as reloaded here, is still
        enabled in that activation (``watch_lifetime_started_at``). The decision and
        the guarded write then see the same row, so a pause or a re-arm that landed
        while the check ran cannot receive that check's retrying notice.

        ``queued_run`` is the completion-hook outbox row this stamp AUTHORISES. Passing
        it makes the stamp and the hook ONE transaction (HFR-269): both land or neither
        does, so no teardown can commit between them and no failure can disable a
        ``once`` watch while losing the hook that tells the user it finished.
        """

        if disable and pause:
            raise ValueError("a watch cycle cannot retire and pause at the same time")
        with self._mirror_lock:
            self.maybe_reload()
            watch = self.get_watch(watch_id)
            if watch is None or (require_definition is not None and watch != require_definition):
                return False
            if require_activation is not None and (
                not watch.enabled
                or str((watch.metadata or {}).get(LIFETIME_STARTED_AT_METADATA_KEY) or "") != require_activation
            ):
                return False
            expect = self._read_state(watch)
            candidate = replace(watch)
            now = _utc_now_iso()
            # Retirement is state, not a conclusion drawn from cycle history.
            # Only the cycle that changes enabled -> disabled may write it. A cycle
            # landing after a manual pause must preserve that pause; a later result
            # must likewise not erase a genuine earlier retirement.
            was_enabled = candidate.enabled
            if was_enabled:
                candidate.last_finished_at = now if disable or pause else None
                candidate.retired_at = now if disable else None
            # Once retirement commits, these fields describe that terminal outcome.
            # A late cycle still owns its individual Run row, but it cannot replace
            # the definition outcome written by the cycle that retired the Watch.
            if was_enabled or candidate.retired_at is None:
                if started_at is not None:
                    candidate.last_started_at = started_at
                candidate.last_exit_code = exit_code
                candidate.last_error = error
            if event_detected:
                candidate.last_event_at = now
            if error is None and candidate.metadata.get(WATCH_FAILURE_BACKOFF):
                # An event, quiet cycle or configured wait proves that the waiter
                # ran normally again. Do not reset on a supervisor restart.
                candidate.metadata = dict(candidate.metadata)
                candidate.metadata.pop(WATCH_FAILURE_BACKOFF)
            if metadata_updates or (event_detected and acknowledge_event):
                # A NEW dict: ``expect`` above was derived from the stored one and has to
                # keep describing the row as it was read.
                candidate.metadata = {
                    **candidate.metadata,
                    **(metadata_updates or {}),
                }
                if event_detected and acknowledge_event:
                    candidate.metadata[DELIVERY_ACK_METADATA_KEY] = (
                        _delivered_reports(candidate) + 1
                    )
            if device_channel_release.browser_account_channel_enabled() and candidate.last_started_at:
                from storage.browser_handover_grants import WATCH_SETTLED_CYCLE_KEY

                candidate.metadata = {**candidate.metadata, WATCH_SETTLED_CYCLE_KEY: candidate.last_started_at}
            if disable or pause:
                candidate.enabled = False
            candidate.updated_at = _utc_now_iso()
            # Guarded for the reason ``mark_task_result`` is: a cycle result landing after a
            # ``/new`` reclaim would otherwise re-enable the watch and restore the binding
            # the teardown cleared.
            return self._write_watch(
                candidate, expect, queued_run=queued_run, require_activation=require_activation,
                bookkeeping=(
                    not (disable or pause or event_detected or queued_run is not None)
                    and not device_channel_release.browser_account_channel_enabled()
                    and not (set(metadata_updates or ()) - {RETRYING_SINCE_METADATA_KEY, WATCH_FAILURE_BACKOFF})
                    and candidate.retired_at == watch.retired_at
                ),
            )


class WatchRuntimeStateStore:
    def __init__(self, path: Optional[Path] = None):
        self.path = path or paths.get_watch_runtime_path()
        self._sqlite = SQLiteBackgroundTaskStore() if path is None else None

    def write(self, payload: dict[str, Any]) -> None:
        if self._sqlite is not None:
            self._sqlite.write_watch_runtime(payload, updated_at=_utc_now_iso())
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        write_atomic(self.path, json.dumps(payload, indent=2))

    def load(self) -> dict[str, Any]:
        if self._sqlite is not None:
            return self._sqlite.load_watch_runtime()
        try:
            return self.load_for_recovery()
        except Exception:
            return {"watches": {}}

    def load_for_recovery(self) -> dict[str, Any]:
        """Load and validate state used to identify workers from a prior service."""
        if self._sqlite is not None:
            payload = self._sqlite.load_watch_runtime()
        elif not self.path.exists():
            payload = {"watches": {}}
        else:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("watch runtime state must be a JSON object")
        watches = payload.get("watches")
        if not isinstance(watches, dict):
            raise ValueError("watch runtime state must contain a watches object")
        if any(
            not isinstance(watch_id, str)
            or not isinstance(entry, dict)
            or not isinstance(entry.get("running"), bool)
            for watch_id, entry in watches.items()
        ):
            raise ValueError("watch runtime state contains an invalid watch entry")
        return payload


def _shared_run_ledger_backend(
    store: ManagedWatchStore,
    request_store: TaskExecutionStore,
) -> Optional[SQLiteBackgroundTaskStore]:
    """The one SQLite database holding BOTH the watch definitions and the run outbox.

    ``None`` when the two stores cannot share a transaction, which is what decides
    whether a guarded stamp and the hook it authorises can be committed together
    (HFR-269). In production both stores default to the same
    ``paths.get_sqlite_state_path()`` database, so the answer is always the shared
    backend; file-backed stores (tests, legacy state) keep watches in a JSON file and
    runs in a directory of JSON files, and the ``db_path`` comparison also refuses two
    SQLite stores that happen to point at different databases.
    """

    watch_backend = store.sqlite_backend
    run_backend = request_store.sqlite_backend
    if watch_backend is None or run_backend is None:
        return None
    if watch_backend.db_path != run_backend.db_path:
        return None
    return watch_backend


@dataclass
class _CycleResult:
    exit_code: int
    stdout: str
    stderr: str
    timed_out: bool
    startup_failed: bool = False


@dataclass(frozen=True)
class _FollowUpSlot:
    state: str
    blocking_run_id: str | None = None


def _cycle_env(watch: ManagedWatch) -> dict[str, str]:
    """What one waiter cycle is told about itself.

    The watch id lets a waiter own its on-disk state, so two identically configured
    watches cannot silently share a state file. The delivery count lets a waiter that
    staged cursors for a reported event tell whether that report was delivered.
    """

    delivered = _delivered_reports(watch)
    env = {WATCH_ID_ENV: watch.id, LAST_DELIVERY_ENV: str(delivered) if delivered else ""}
    if watch.mode == "forever":
        env[DONE_EXIT_CODE_ENV] = str(DONE_EXIT_CODE)
    if DEFAULT_RETRY_EXIT_CODE in set(watch.retry_exit_codes):
        env[POLL_WAIT_ENV] = "1"
    return env


def _is_quiet_poll_wait_steady(watch: ManagedWatch) -> bool:
    """True when ``watch`` is already durably stamped in a healthy stateless poll-wait state."""
    if watch.job_target is not None:
        return False
    if DEFAULT_RETRY_EXIT_CODE not in set(watch.retry_exit_codes):
        return False
    if watch.last_exit_code != DEFAULT_RETRY_EXIT_CODE or watch.last_error is not None:
        return False
    if not watch.last_started_at:
        return False
    metadata = watch.metadata or {}
    return not metadata.get(RETRYING_SINCE_METADATA_KEY) and not metadata.get(WATCH_FAILURE_BACKOFF)


def _poll_wait_needs_persist(
    watch: ManagedWatch,
    *,
    exit_code: int,
    now: datetime,
    persisted_started_at: Optional[str],
) -> bool:
    """Persist a quiet poll-wait cycle only on state change or every heartbeat window."""
    if watch.last_exit_code != exit_code or watch.last_error is not None:
        return True
    if _end_retrying(watch) or (watch.metadata or {}).get(WATCH_FAILURE_BACKOFF):
        return True
    stamp = _parse_utc_timestamp(persisted_started_at) or _parse_utc_timestamp(watch.updated_at)
    if stamp is None:
        return True
    return (now - stamp).total_seconds() >= WATCH_POLL_WAIT_HEARTBEAT_SECONDS


def _poll_wait_delay(result: _CycleResult) -> Optional[float]:
    """Requested sleep between stateless polls, or ``None`` for an ordinary retry.

    Requires BOTH exit 75 and an exact whole stderr line ``avibe-watch: poll-wait <seconds>``
    so a plain transient retry-75 keeps its configured retry delay and prolonged-retrying notice.
    """
    if result.timed_out or result.exit_code != DEFAULT_RETRY_EXIT_CODE:
        return None
    for line in reversed((result.stderr or "").splitlines()):
        stripped = line.strip()
        if not stripped.startswith(POLL_WAIT_PREFIX):
            continue
        raw = stripped[len(POLL_WAIT_PREFIX) :].strip()
        try:
            seconds = float(raw)
        except ValueError:
            return None
        if not math.isfinite(seconds) or seconds <= 0:
            return None
        return min(max(seconds, POLL_WAIT_MIN_SECONDS), POLL_WAIT_MAX_SECONDS)
    return None


def _is_done_cycle(watch: ManagedWatch, result: _CycleResult) -> bool:
    return (
        watch.mode == "forever"
        and not result.timed_out
        and result.exit_code == DONE_EXIT_CODE
        and any(line.strip() == DONE_MARKER for line in (result.stderr or "").splitlines())
    )


@dataclass(frozen=True)
class _StaleWorkerRecovery:
    recovered: bool
    blocked: tuple[tuple[str, dict[str, Any]], ...] = ()


class _ManagedWatchRuntimeWorkHandler(RuntimeWorkHandler):
    def __init__(self, service: "ManagedWatchService") -> None:
        self.service = service

    def scan(
        self,
        *,
        limit: int,
        occupied: frozenset[str],
        cursor: str | None,
    ) -> tuple[list[RuntimeWorkItem], bool]:
        del limit, cursor
        if "managed-watches" in occupied:
            # Return the partition observation without touching storage. The
            # supervisor records it as deferred against the live owner and
            # rewinds once that owner releases, preserving wakes received while
            # reconciliation is in progress.
            return [
                RuntimeWorkItem(
                    "managed-watches",
                    None,
                    rearm_after_process=False,
                    defer_until_partition_release=True,
                )
            ], False
        # The watch partition serializes recovery. Do not keep unrelated cycles
        # out of their store while waiting for proof or for a worker to exit.
        recovery = _StaleWorkerRecovery(True)
        unblocked = ()
        if self.service._recovery_pending:
            recovery = self.service._inspect_stale_workers()
        elif self.service._recovery_recheck_due():
            unblocked = self.service._inspect_recovery_blocked_watches(
                dict(self.service._unreaped_runtime_entries)
            )
        with self.service._store_worker_lock:
            watches: tuple[ManagedWatch, ...] = ()
            store_error: Exception | None = None
            if recovery.recovered:
                try:
                    self.service.store.maybe_reload()
                    watches = tuple(
                        ManagedWatch.from_dict(watch.to_dict())
                        for watch in self.service.store.list_watches()
                    )
                except Exception as exc:
                    store_error = exc
        return [
            RuntimeWorkItem(
                "managed-watches",
                {
                    "recovery": recovery,
                    "unblocked": unblocked,
                    "watches": watches,
                    "store_error": store_error,
                },
                rearm_after_process=False,
            )
        ], False

    async def process(self, item: RuntimeWorkItem) -> bool:
        observation = item.observation
        recovery = observation["recovery"]
        self.service._apply_stale_worker_recovery(recovery)
        self.service._apply_recovery_unblocked(observation["unblocked"])
        if not recovery.recovered:
            self.service._schedule_runtime_work_wake(
                WATCH_RECONCILE_INTERVAL_SECONDS
            )
            return True
        if self.service._recovery_blocked_watch_ids:
            self.service._schedule_runtime_work_wake(
                WATCH_RECONCILE_INTERVAL_SECONDS
            )
        self.service._recovery_pending = False
        if observation["unblocked"]:
            self.service._runtime_state_dirty = True
        store_error = observation.get("store_error")
        if store_error is None:
            try:
                # Another shared-store reader may have consumed maybe_reload's change
                # result. Reconcile the snapshot, not which reader refreshed it; the
                # active-task map already makes unchanged reconciliation idempotent.
                if self.service.reconcile_watches(observation["watches"]):
                    self.service._runtime_state_dirty = True
            except Exception as exc:
                store_error = exc
        if store_error is not None:
            if not self.service._handle_reconcile_store_error(store_error):
                return False
            # Paused: skip the fast retry. The next regular scan probes the store
            # again and resumes reconciliation once it reads cleanly.
            if self.service._runtime_state_dirty:
                await self.service._persist_runtime_state()
            return True
        self.service._note_store_reconcile_ok()
        await self.service._settle_unowned_jobs()
        if self.service._runtime_state_dirty:
            # A successful write overtaken by another revision already has an
            # immediate wake. Only a failed write needs partition backoff.
            persisted = await self.service._persist_runtime_state()
            if self.service._runtime_state_dirty and not persisted:
                count_watch("state_flush_retries")
                return False
        return True


class ManagedWatchService:
    def __init__(
        self,
        controller,
        store: Optional[ManagedWatchStore] = None,
        request_store: Optional[TaskExecutionStore] = None,
        runtime_store: Optional[WatchRuntimeStateStore] = None,
    ):
        self.controller = controller
        self.store = store or ManagedWatchStore()
        self.request_store = request_store or TaskExecutionStore()
        self.runtime_store = runtime_store or WatchRuntimeStateStore()
        self._running = False
        self._startup_task: Optional[asyncio.Task] = None
        self._reconcile_task: Optional[asyncio.Task] = None
        self._active_tasks: dict[str, asyncio.Task] = {}
        self._canceling_watch_ids: set[str] = set()
        self._active_pids: dict[str, int] = {}
        self._active_process_identities: dict[str, PersistedProcessIdentity] = {}
        self._deferred_pid_watches: set[str] = set()
        self._defer_pid_persist_watches: set[str] = set()
        self._watch_started_at: dict[str, str] = {}
        #: watch_id -> (backoff seconds, monotonic retry deadline) after that
        #: watch's own store call raised.
        self._watch_store_retries: dict[str, tuple[float, float]] = {}
        self._recovery_blocked_watch_ids: set[str] = set()
        self._unreaped_runtime_entries: dict[str, dict[str, Any]] = {}
        self._store_reconcile_failures = 0
        self._recovery_pending = True
        self._recheck_after = 0.0
        self._requires_service_lease = runtime.service_instance_lock_attached_to_process()
        self._runtime_state_dirty = True
        self._runtime_state_revision = 0
        self._store_worker_lock = threading.Lock()
        # Queue behind a stalled binding read on the loop, not in worker threads.
        self._authority_lock = asyncio.Lock()
        # Runtime snapshots own a separate store. Serialize its writers, but
        # never park definition readers behind a slow snapshot commit.
        self._runtime_write_lock = threading.Lock()
        self._runtime_work_token: RuntimeWorkRegistrationToken | None = None
        self._runtime_work_unregistration_task: asyncio.Task[None] | None = None
        self._legacy_probe_task: asyncio.Task[None] | None = None
        self._late_job_host = None
        self._legacy_watch_signature: tuple[int, int, int] | None = None

    def _t(self, key: str, **kwargs: Any) -> str:
        controller_translator = getattr(self.controller, "_t", None)
        if callable(controller_translator):
            return controller_translator(key, **kwargs)
        language = getattr(getattr(self.controller, "config", None), "language", "en")
        return i18n_t(key, language, **kwargs)

    def _localize_watch_worker_error(self, stderr: str) -> str:
        return watch_worker.localize_worker_error(stderr, self._t)

    def active_process_pids(self) -> set[int]:
        """Return active waiter process roots owned by managed watches."""
        return {pid for pid in self._active_pids.values() if isinstance(pid, int) and pid > 0}

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._startup_task = asyncio.create_task(self._start_after_recovery())

    def _supports_runtime_work_lane(self) -> bool:
        supervisor = getattr(self.controller, "runtime_work_supervisor", None)
        return callable(getattr(supervisor, "notify", None))

    async def _run_runtime_sync(self, operation, /, *args, **kwargs):  # noqa: ANN001, ANN202
        call = partial(operation, *args, **kwargs)
        supervisor = getattr(self.controller, "runtime_work_supervisor", None)
        run_sync = getattr(supervisor, "run_sync", None)
        if callable(run_sync):
            return await run_sync(call)
        return await asyncio.to_thread(call)

    def _register_runtime_work_lane(self) -> None:
        previous = self._runtime_work_unregistration_task
        if previous is not None:
            if not previous.done():
                raise RuntimeError(
                    "managed watch runtime work generation is still stopping"
                )
            previous.result()
            self._runtime_work_unregistration_task = None
        if self._runtime_work_token is not None:
            raise RuntimeError("managed watch runtime work generation is already registered")
        self._runtime_work_token = self.controller.runtime_work_supervisor.register(
            RuntimeWorkLane.WATCH_DEFINITIONS,
            _ManagedWatchRuntimeWorkHandler(self),
        )

    def _begin_runtime_work_unregistration(self) -> asyncio.Task[None] | None:
        existing = self._runtime_work_unregistration_task
        if existing is not None:
            return existing
        token = self._runtime_work_token
        if token is None:
            return None
        self._runtime_work_token = None
        task = self.controller.runtime_work_supervisor.begin_unregister(token)
        self._runtime_work_unregistration_task = task
        return task

    def _wake_runtime_work(self) -> None:
        supervisor = getattr(self.controller, "runtime_work_supervisor", None)
        notify = getattr(supervisor, "notify", None)
        if callable(notify):
            notify(RuntimeWorkLane.WATCH_DEFINITIONS)

    def _schedule_runtime_work_wake(self, delay: float) -> None:
        supervisor = getattr(self.controller, "runtime_work_supervisor", None)
        notify_after = getattr(supervisor, "notify_after", None)
        token = self._runtime_work_token
        if callable(notify_after) and token is not None:
            notify_after(token, delay)

    async def _legacy_runtime_work_probe(self) -> None:
        try:
            while self._running:
                await asyncio.sleep(WATCH_RECONCILE_INTERVAL_SECONDS)
                if self.store.sqlite_backend is not None:
                    # Isolated wrappers can outlive the service. They publish
                    # files, not SQLite change events, just like legacy writers.
                    await self._report_late_limits()
                    continue
                signature = await self._run_runtime_sync(_path_signature, self.store.path)
                if signature == self._legacy_watch_signature:
                    continue
                self._legacy_watch_signature = signature
                self._wake_runtime_work()
        except asyncio.CancelledError:
            raise

    async def _start_after_recovery(self) -> None:
        if self._requires_service_lease and not await self._admit():
            return
        try:
            recovery = await self._run_runtime_sync(self._inspect_stale_workers)
            self._apply_stale_worker_recovery(recovery)
            recovered = recovery.recovered
        except Exception:
            recovered = False
            logger.exception("Unexpected error during stale watch worker recovery")
        try:
            if not self._running or not self._owns_service_instance():
                return
            self._recovery_pending = not recovered
            if recovered and not self._supports_runtime_work_lane():
                try:
                    if self.reconcile_watches():
                        self._runtime_state_dirty = True
                    self._write_runtime_state()
                except Exception as exc:
                    self._handle_reconcile_store_error(exc)
            if self._running and self._owns_service_instance() and self._supports_runtime_work_lane():
                self._register_runtime_work_lane()
                self._wake_runtime_work()
                if self.store.sqlite_backend is None:
                    self._legacy_watch_signature = _path_signature(self.store.path)
                self._legacy_probe_task = asyncio.create_task(
                    self._legacy_runtime_work_probe(), name="watch-external-writers"
                )
            elif self._running and self._owns_service_instance():
                self._reconcile_task = asyncio.create_task(self._watch_store())
        finally:
            if self._startup_task is asyncio.current_task():
                self._startup_task = None

    def _inspect_stale_workers(self) -> _StaleWorkerRecovery:
        blocked: dict[str, dict[str, Any]] = {}

        def block(watch_id: str, entry: dict[str, Any]) -> None:
            blocked[watch_id] = dict(entry)

        def result(recovered: bool) -> _StaleWorkerRecovery:
            return _StaleWorkerRecovery(
                recovered,
                tuple((watch_id, entry) for watch_id, entry in blocked.items()),
            )

        try:
            runtime_state = self.runtime_store.load_for_recovery()
        except Exception:
            logger.warning(
                "Unable to read prior watch runtime state; deferring watch reconciliation",
                exc_info=True,
            )
            return result(False)

        if not isinstance(runtime_state, dict):
            logger.warning("Prior watch runtime state is malformed; deferring watch reconciliation")
            return result(False)
        runtime_watches = runtime_state.get("watches")
        if not isinstance(runtime_watches, dict) or any(
            not isinstance(watch_id, str)
            or not isinstance(entry, dict)
            or not isinstance(entry.get("running"), bool)
            for watch_id, entry in runtime_watches.items()
        ):
            logger.warning("Prior watch runtime state is malformed; deferring watch reconciliation")
            return result(False)
        if not runtime_watches:
            return result(True)

        try:
            with self._store_worker_lock:
                backend = self.store.sqlite_backend
                if backend is not None:
                    watch_ids = backend.existing_live_watch_ids(runtime_watches)
                else:
                    watches = self.store.list_watches_for_recovery()
                    if not isinstance(watches, list) or any(not isinstance(watch, ManagedWatch) for watch in watches):
                        raise ValueError("managed watch store returned an invalid watch list")
                    watch_ids = {watch.id for watch in watches}
        except Exception:
            logger.warning(
                "Unable to read managed watch definitions; deferring watch reconciliation",
                exc_info=True,
            )
            return result(False)

        for watch_id, entry in runtime_watches.items():
            if not entry.get("running"):
                continue
            pid = entry.get("pid")
            if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0 or pid == os.getpid():
                continue
            label = f"stale watch {watch_id}"
            if watch_id not in watch_ids:
                label += " (deleted definition)"
            if not self._recover_stale_worker(entry, pid, label):
                block(watch_id, entry)
        return result(True)

    @staticmethod
    def _recover_stale_worker(entry: dict[str, Any], pid: int, label: str, *, retry_reads: bool = True) -> bool:
        """Startup and recheck have the same authority: only the persisted tree."""
        try:
            expected = _process_identity_from_runtime_entry(entry, pid)
            if expected is not None:
                outcome = reap_orphaned_process_tree(logger, label, expected_identity=expected, retry_reads=retry_reads)
                return outcome != "unconfirmed"
            # Legacy records can prove exit or reuse, never authorize a signal.
            if not runtime.pid_alive(pid):
                return not process_group_exists(pid, logger, label)
            live = inspect_process_identity(pid)
            return live is not None and _legacy_pid_was_reused(entry, live.create_time)
        except Exception:
            logger.warning("Unable to recover %s pid=%s; leaving it tracked", label, pid, exc_info=True)
            return False

    def _apply_stale_worker_recovery(
        self,
        recovery: _StaleWorkerRecovery,
    ) -> None:
        if not recovery.blocked:
            return
        self._recheck_after = time.monotonic() + WATCH_RECONCILE_INTERVAL_SECONDS
        for watch_id, entry in recovery.blocked:
            self._block_watch_after_failed_recovery(watch_id, entry)

    def _recovery_recheck_due(self) -> bool:
        # Startup and unrelated definition edits wake the lane immediately.
        return bool(self._unreaped_runtime_entries) and time.monotonic() >= self._recheck_after

    def _reap_stale_workers(self) -> bool:
        recovery = self._inspect_stale_workers()
        self._apply_stale_worker_recovery(recovery)
        return recovery.recovered

    def _block_watch_after_failed_recovery(self, watch_id: str, entry: dict[str, Any]) -> None:
        self._recovery_blocked_watch_ids.add(watch_id)
        self._unreaped_runtime_entries[watch_id] = dict(entry)
        self._runtime_state_dirty = True

    def _inspect_recovery_blocked_watches(
        self,
        entries: dict[str, dict[str, Any]],
    ) -> tuple[str, ...]:
        unblocked: list[str] = []
        for watch_id, entry in entries.items():
            if not isinstance(entry, dict):
                continue
            pid = entry.get("pid")
            if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0 or pid == os.getpid():
                continue
            # The next scan is the retry. Never stack per-worker backoffs in front of new Watches.
            if not self._recover_stale_worker(entry, pid, f"blocked stale watch {watch_id}", retry_reads=False):
                continue
            logger.info("Unblocking recovered watch_id=%s", watch_id)
            unblocked.append(watch_id)
        self._recheck_after = time.monotonic() + WATCH_RECONCILE_INTERVAL_SECONDS
        return tuple(unblocked)

    def _apply_recovery_unblocked(self, watch_ids: tuple[str, ...]) -> bool:
        if not watch_ids:
            return False
        for watch_id in watch_ids:
            self._recovery_blocked_watch_ids.discard(watch_id)
            self._unreaped_runtime_entries.pop(watch_id, None)
        return True

    def _recheck_recovery_blocked_watches(self) -> bool:
        entries = {
            watch_id: dict(entry)
            for watch_id, entry in self._unreaped_runtime_entries.items()
            if watch_id in self._recovery_blocked_watch_ids
        }
        return self._apply_recovery_unblocked(
            self._inspect_recovery_blocked_watches(entries)
        )

    async def stop(self) -> None:
        self._begin_stop()
        runtime_work_stop = self._begin_runtime_work_unregistration()
        legacy_probe = self._legacy_probe_task
        self._legacy_probe_task = None
        if legacy_probe is not None and legacy_probe is not asyncio.current_task():
            await asyncio.gather(legacy_probe, return_exceptions=True)
        startup_task = self._startup_task
        if startup_task and startup_task is not asyncio.current_task():
            await startup_task
        self._startup_task = None
        if self._reconcile_task:
            self._reconcile_task.cancel()
            try:
                await self._reconcile_task
            except asyncio.CancelledError:
                pass
            self._reconcile_task = None
        if self._active_tasks:
            await asyncio.gather(*self._active_tasks.values(), return_exceptions=True)
        self._active_tasks.clear()
        self._canceling_watch_ids.clear()
        self._active_pids.clear()
        self._active_process_identities.clear()
        self._deferred_pid_watches.clear()
        self._defer_pid_persist_watches.clear()
        self._watch_started_at.clear()
        self._runtime_state_dirty = True
        await self._persist_runtime_state()
        if runtime_work_stop is not None:
            await runtime_work_stop
            if self._runtime_work_unregistration_task is runtime_work_stop:
                self._runtime_work_unregistration_task = None

    async def _watch_store(self) -> None:
        while self._running:
            if not self._owns_service_instance():
                return
            if self._recovery_pending:
                try:
                    recovery = await self._run_runtime_sync(self._inspect_stale_workers)
                    self._apply_stale_worker_recovery(recovery)
                    recovered = recovery.recovered
                except asyncio.CancelledError:
                    raise
                except Exception:
                    recovered = False
                    logger.exception("Unexpected error retrying stale watch worker recovery")
                if not recovered:
                    await asyncio.sleep(WATCH_RECONCILE_INTERVAL_SECONDS)
                    continue
                self._recovery_pending = False
                self._runtime_state_dirty = True
            try:
                if self._recovery_recheck_due():
                    blocked = {
                        watch_id: dict(entry)
                        for watch_id, entry in self._unreaped_runtime_entries.items()
                        if watch_id in self._recovery_blocked_watch_ids
                    }
                    unblocked = await self._run_runtime_sync(
                        self._inspect_recovery_blocked_watches,
                        blocked,
                    )
                else:
                    unblocked = ()
                if self._apply_recovery_unblocked(unblocked):
                    self._runtime_state_dirty = True
                with track_read_op("watch_reconcile"):
                    self.store.maybe_reload()
                    if self.reconcile_watches():
                        self._runtime_state_dirty = True
                    if self._runtime_state_dirty:
                        self._write_runtime_state()
                    self._note_store_reconcile_ok()
                    await self._settle_unowned_jobs()
                    await self._report_late_limits()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._handle_reconcile_store_error(exc)
            await asyncio.sleep(WATCH_RECONCILE_INTERVAL_SECONDS)

    def reconcile_watches(
        self,
        watches: tuple[ManagedWatch, ...] | list[ManagedWatch] | None = None,
    ) -> bool:
        if not self._owns_service_instance():
            return False
        watches = self.store.list_watches() if watches is None else watches
        desired_ids = {watch.id for watch in watches if watch.enabled}
        for watch_id in self._watch_store_retries.keys() - desired_ids:
            del self._watch_store_retries[watch_id]
        changed = False
        for watch in watches:
            if (
                not watch.enabled
                or watch.id in self._active_tasks
                or watch.id in self._recovery_blocked_watch_ids
            ):
                continue
            retry_in = self._watch_store_retry_in(watch.id)
            if retry_in > 0:
                self._schedule_runtime_work_wake(retry_in)
                continue
            task = asyncio.create_task(self._run_watch(watch.id))
            self._active_tasks[watch.id] = task
            task.add_done_callback(lambda _task, watch_id=watch.id: self._on_watch_done(watch_id))
            changed = True

        for watch_id, task in list(self._active_tasks.items()):
            if watch_id in desired_ids:
                continue
            if self._cancel_watch(watch_id, task):
                changed = True

        return changed

    def _cancel_watch(self, watch_id: str, task: asyncio.Task) -> bool:
        # Repeated scans or shutdown must not interrupt asynchronous teardown.
        # Track our request explicitly, including on Python 3.10.
        if watch_id in self._canceling_watch_ids or not task.cancel():
            return False
        self._canceling_watch_ids.add(watch_id)
        return True

    def _on_watch_done(self, watch_id: str) -> None:
        self._active_tasks.pop(watch_id, None)
        self._canceling_watch_ids.discard(watch_id)
        self._active_pids.pop(watch_id, None)
        self._active_process_identities.pop(watch_id, None)
        self._deferred_pid_watches.discard(watch_id)
        self._defer_pid_persist_watches.discard(watch_id)
        self._watch_started_at.pop(watch_id, None)
        self._write_runtime_state()

    def _runtime_state_payload(self) -> dict[str, Any]:
        """Assemble the loop-owned runtime projection without storage I/O."""

        payload: dict[str, Any] = {
            "watches": {
                watch_id: dict(entry)
                for watch_id, entry in self._unreaped_runtime_entries.items()
            }
        }
        now = _utc_now_iso()
        for watch_id, task in self._active_tasks.items():
            deferred = watch_id in self._deferred_pid_watches
            entry = {
                "running": not task.done(),
                "pid": None if deferred else self._active_pids.get(watch_id),
                "started_at": self._watch_started_at.get(watch_id),
                "updated_at": now,
            }
            identity = None if deferred else self._active_process_identities.get(watch_id)
            if identity is not None:
                entry["process_identity"] = serialize_process_identity(identity)
            payload["watches"][watch_id] = entry
        return payload

    def _mark_runtime_state_dirty(self) -> None:
        self._runtime_state_revision += 1
        self._runtime_state_dirty = True
        if self._supports_runtime_work_lane() and self._running:
            self._wake_runtime_work()

    async def _persist_runtime_state(self) -> bool:
        if self._recovery_pending:
            return False
        revision = self._runtime_state_revision
        payload = self._runtime_state_payload()
        try:
            await self._run_runtime_sync(self._write_runtime_state_payload, payload)
            if revision == self._runtime_state_revision:
                self._runtime_state_dirty = False
            else:
                self._wake_runtime_work()
            return True
        except Exception:
            self._runtime_state_dirty = True
            logger.exception("Failed to persist watch runtime state")
            return False

    def _write_runtime_state_payload(self, payload: dict[str, Any]) -> None:
        count_watch("snapshot_persist")
        with self._runtime_write_lock, track_read_op("watch_snapshot"):
            self.runtime_store.write(payload)

    def _write_runtime_state(self) -> None:
        """Legacy synchronous persistence; production is owned by the lane."""

        self._mark_runtime_state_dirty()
        if self._supports_runtime_work_lane():
            return
        if self._recovery_pending:
            return
        try:
            self._write_runtime_state_payload(self._runtime_state_payload())
            self._runtime_state_dirty = False
        except Exception:
            self._runtime_state_dirty = True
            logger.exception("Failed to persist watch runtime state")

    def _back_off_watch_after_store_error(self, operation: str, exc: Exception, *, watch_id: str) -> None:
        """Keep one watch out of reconcile after its own store call raised.

        Only this watch backs off: a store error seen by one watch says nothing
        about the definitions reconcile has yet to start.
        """

        previous = self._watch_store_retries.get(watch_id)
        delay = (
            WATCH_STORE_RETRY_INITIAL_SECONDS
            if previous is None
            else min(previous[0] * 2, WATCH_STORE_RETRY_MAX_SECONDS)
        )
        self._watch_store_retries[watch_id] = (delay, time.monotonic() + delay)
        logger.error(
            "Watch %s stopped after a store error (operation=%s); retrying in %.0fs: %s",
            watch_id,
            operation,
            delay,
            exc,
            exc_info=True,
        )

    def _watch_store_retry_in(self, watch_id: str) -> float:
        retry = self._watch_store_retries.get(watch_id)
        if retry is None:
            return 0.0
        return max(0.0, retry[1] - time.monotonic())

    def _handle_reconcile_store_error(self, exc: Exception) -> bool:
        """Count one reconcile store error; ``True`` means reconciliation is paused."""

        self._store_reconcile_failures += 1
        failures = self._store_reconcile_failures
        if failures < WATCH_STORE_RECONCILE_PAUSE_FAILURES:
            logger.warning(
                "Managed watch reconcile failed; will retry (attempt=%s/%s): %s",
                failures,
                WATCH_STORE_RECONCILE_PAUSE_FAILURES,
                exc,
                exc_info=True,
            )
        elif failures == WATCH_STORE_RECONCILE_PAUSE_FAILURES:
            logger.error(
                "Pausing managed watch reconciliation after %s consecutive store errors; "
                "probing the store on each regular scan until it recovers: %s",
                failures,
                exc,
                exc_info=True,
            )
        else:
            logger.debug("Managed watch store still unavailable (attempt=%s): %s", failures, exc)
        return failures >= WATCH_STORE_RECONCILE_PAUSE_FAILURES

    def _note_store_reconcile_ok(self) -> None:
        if self._store_reconcile_failures >= WATCH_STORE_RECONCILE_PAUSE_FAILURES:
            logger.info(
                "Managed watch store recovered after %s failed reconcile attempts; "
                "reconciliation resumed",
                self._store_reconcile_failures,
            )
        self._store_reconcile_failures = 0

    # Track the storage phases, never the potentially unbounded waiter itself.
    @track_read_op("watch_cycle")
    def _watch_store_call(self, watch_id: str, operation: str, callback, *, guarded: bool = False) -> bool:
        """Run a store call for ``watch_id``; ``False`` means "do not proceed".

        TWO ways a store call can fail to happen, and the supervisor has to stop for
        BOTH. An exception backs the watch off, as before. ``guarded=True`` says the
        callback's OWN return value is the answer as well: ``mark_cycle_start`` and
        ``mark_cycle_result`` are compare-and-set writes (HFR-261) that return
        ``False`` when a ``/new`` reclaim or an archive committed after the payload
        was read, and this wrapper used to DISCARD that -- ``callback(); return True``
        reported a refused write to the loop as a landed one, so the cycle went on to
        spawn its command and enqueue its hook against a definition the database had
        already torn down.

        Not the default, because a ``False`` return is not universally a refusal:
        ``maybe_reload`` returns ``False`` for "nothing changed", which is the common
        case and must not stop the watch. Only the guarded writers opt in.
        """

        phase = {
            "reload": "reload",
            "mark_cycle_start": "mark_start", "mark_cycle_result": "mark_result",
        }.get(operation)
        if phase:
            count_watch(phase)
        started = time.monotonic()
        with self._store_worker_lock:
            count_watch("lock_wait_ms", (time.monotonic() - started) * 1000)
            result = callback()
        if guarded and result is False:
            # NOT a store error: the row is fine, this write simply lost to a
            # concurrent lifecycle change. Backing off would restart a watch whose
            # row has been torn down, so the watch is simply stopped.
            logger.warning(
                "Watch %s stopping: the store refused %s because a guarded lifecycle "
                "or follow-up admission prerequisite changed",
                watch_id,
                operation,
            )
            return False
        return True

    async def _watch_store_call_async(
        self,
        watch_id: str,
        operation: str,
        callback,
        *,
        guarded: bool = False,
    ) -> bool:
        try:
            return await self._run_runtime_sync(
                self._watch_store_call,
                watch_id,
                operation,
                callback,
                guarded=guarded,
            )
        except Exception as exc:
            self._back_off_watch_after_store_error(operation, exc, watch_id=watch_id)
            return False

    def _current_asyncio_task(self) -> Optional["asyncio.Task[Any]"]:
        try:
            return asyncio.current_task()
        except RuntimeError:
            return None

    def _begin_stop(self, *, cancel_reconcile: bool = True) -> None:
        self._running = False
        self._begin_runtime_work_unregistration()
        current_task = self._current_asyncio_task()
        if cancel_reconcile and self._reconcile_task and self._reconcile_task is not current_task:
            self._reconcile_task.cancel()
        if self._legacy_probe_task and self._legacy_probe_task is not current_task:
            self._legacy_probe_task.cancel()
        for watch_id, task in list(self._active_tasks.items()):
            if task is not current_task:
                self._cancel_watch(watch_id, task)
        self._runtime_state_dirty = True
        self._write_runtime_state()

    async def _admit(self) -> bool:
        if not self._requires_service_lease or getattr(self.controller, 'shutdown_requested', False):
            return self._owns_service_instance()
        held = await runtime.check_service_lease(lambda: self._running)
        return self._running and self._owns_service_instance(lease_held=held)

    def _owns_service_instance(self, *, lease_held: Optional[bool] = None) -> bool:
        # Shutdown keeps the service lease while other runtime owners drain, before
        # stop() cancels our tasks. A service-wide SIGTERM can already have ended a
        # waiter in that gap. Quiesce now: that result is an interrupted cycle, not
        # a waiter failure that may retire the durable Watch or queue a hook.
        # ``lease_held`` is the lease check already made off the loop, if any.
        if getattr(self.controller, "shutdown_requested", False):
            self._begin_stop()
            return False
        if not self._requires_service_lease:
            return True
        if lease_held if lease_held is not None else runtime.current_process_owns_service_instance(cached=True):
            return True
        # Says what was established, not what was inferred from it: the check
        # re-opens the lock file and looks for a record naming this pid, so a
        # false answer means either the lock went away or the record could not
        # be read. Claiming a transition nobody observed sent three release
        # candidates looking for a lock that was never lost.
        logger.error(
            "Managed watch service stopping: re-reading the service lock did not "
            "confirm this process as its holder -- either the lock was released, "
            "or its holder record could not be read"
        )
        self._begin_stop()
        return False

    def _circuit_repair_prompt(
        self,
        watch: ManagedWatch,
        result: _CycleResult,
        event_timestamps: list[str],
    ) -> str:
        return self._t(
            "harness.watch.circuitRepairPrompt",
            name=watch.name or watch.id,
            id=watch.id,
            count=len(event_timestamps),
            window=int(WATCH_EVENT_BURST_WINDOW_SECONDS),
            timestamps="\n".join(f"- {value}" for value in event_timestamps),
            stdout=_squash_tail(result.stdout, limit=WATCH_CIRCUIT_OUTPUT_LIMIT)
            or self._t("harness.watch.emptyOutput"),
            stderr=_squash_tail(result.stderr, limit=WATCH_CIRCUIT_OUTPUT_LIMIT)
            or self._t("harness.watch.emptyOutput"),
            retry_codes=", ".join(str(code) for code in watch.retry_exit_codes),
        )

    def _commit_success_cycle(
        self,
        watch: ManagedWatch,
        result: _CycleResult,
        *,
        require_activation: Optional[str] = None,
    ) -> bool:
        now = datetime.now(timezone.utc)
        now_iso = now.isoformat()
        recent = _recent_event_timestamps(watch.metadata, now=now)
        observed = [*recent, now_iso]
        if watch.mode == "forever" and len(observed) > WATCH_EVENT_BURST_LIMIT:
            stdout = _squash_tail(result.stdout, limit=WATCH_CIRCUIT_OUTPUT_LIMIT)
            stderr = _squash_tail(result.stderr, limit=WATCH_CIRCUIT_OUTPUT_LIMIT)
            request = self._hook_request(
                watch,
                event_detected=True,
                hook_outcome=WATCH_HOOK_OUTCOME_CIRCUIT_REPAIR,
                prompt=self._circuit_repair_prompt(watch, result, observed),
            )
            if request is None:
                return False
            incident = {
                "status": "tripped",
                "triggered_at": now_iso,
                "event_timestamps": observed,
                "exit_code": 0,
                "stdout": stdout,
                "stderr": stderr,
                "repair_run_id": request.id,
            }
            return self._persist_cycle_result(
                watch,
                request=request,
                exit_code=0,
                error=self._t(
                    "harness.watch.circuitPausedError",
                    count=len(observed),
                    window=int(WATCH_EVENT_BURST_WINDOW_SECONDS),
                    run_id=request.id,
                ),
                event_detected=True,
                acknowledge_event=False,
                disable=False,
                pause=True,
                metadata_updates={
                    RECENT_EVENT_TIMESTAMPS_METADATA_KEY: observed,
                    CIRCUIT_BREAKER_METADATA_KEY: incident,
                },
                require_activation=require_activation,
            )

        metadata_updates = {
            **({RECENT_EVENT_TIMESTAMPS_METADATA_KEY: observed} if watch.mode == "forever" else {}),
            **(_end_retrying(watch) or {}),
        } or None
        return self._commit_cycle_result(
            watch,
            exit_code=0,
            error=None,
            event_detected=True,
            disable=watch.mode == "once",
            prompt=_build_prompt(watch.message or watch.prefix, result.stdout, printed=True),
            metadata_updates=metadata_updates,
            require_activation=require_activation,
        )

    async def _commit_success_cycle_async(
        self,
        watch: ManagedWatch,
        result: _CycleResult,
        *,
        require_activation: Optional[str] = None,
    ) -> bool:
        try:
            committed = await self._run_runtime_sync(
                self._commit_success_cycle,
                watch,
                result,
                require_activation=require_activation,
            )
        except Exception as exc:
            self._back_off_watch_after_store_error(
                "commit successful watch cycle",
                exc,
                watch_id=watch.id,
            )
            return False
        if committed:
            self._watch_store_retries.pop(watch.id, None)
        return committed

    async def _wait_for_follow_up_slot(
        self,
        watch_id: str,
        *,
        lifetime_started: float,
    ) -> _FollowUpSlot:
        """Wait for the prior Agent work without letting Watch lifetime drift."""

        terminal_statuses = {"succeeded", "failed", "canceled"}
        future_completion_seen: tuple[str, float] | None = None
        # The caller just checked the definition against the authorized one.
        # Subsequent polls must reload.
        first = True
        while self._running:
            if not self._owns_service_instance():
                return _FollowUpSlot(FOLLOW_UP_SLOT_STOPPED)
            count_watch("fence")
            if not first and not await self._watch_store_call_async(
                watch_id,
                "reload before follow-up fence",
                self.store.maybe_reload,
            ):
                return _FollowUpSlot(FOLLOW_UP_SLOT_STOPPED)
            first = False
            watch = self.store.get_watch(watch_id)
            if watch is None or not watch.enabled:
                return _FollowUpSlot(FOLLOW_UP_SLOT_STOPPED)
            lifetime_remaining = None
            if watch.lifetime_timeout_seconds > 0:
                lifetime_remaining = watch.lifetime_timeout_seconds - (
                    asyncio.get_running_loop().time() - lifetime_started
                )
            try:
                unsettled = await self._run_runtime_sync(
                    self.request_store.unsettled_watch_run_id,
                    watch_id,
                )
            except Exception as exc:
                self._back_off_watch_after_store_error(
                    "read follow-up fence",
                    exc,
                    watch_id=watch_id,
                )
                return _FollowUpSlot(FOLLOW_UP_SLOT_STOPPED)
            if unsettled:
                blocking_run_id = unsettled
                if lifetime_remaining is not None and lifetime_remaining <= 0:
                    return _FollowUpSlot(
                        FOLLOW_UP_SLOT_LIFETIME_EXPIRED,
                        blocking_run_id=blocking_run_id,
                    )
                delay = WATCH_FOLLOW_UP_POLL_SECONDS
                if lifetime_remaining is not None:
                    delay = min(delay, lifetime_remaining)
                await asyncio.sleep(delay)
                continue

            run_id = str(watch.metadata.get(FOLLOW_UP_RUN_ID_METADATA_KEY) or "").strip()
            if not run_id:
                if lifetime_remaining is not None and lifetime_remaining <= 0:
                    return _FollowUpSlot(FOLLOW_UP_SLOT_LIFETIME_EXPIRED)
                return _FollowUpSlot(FOLLOW_UP_SLOT_READY)
            try:
                run = await self._run_runtime_sync(self.request_store.watch_fence_run, run_id)
            except Exception as exc:
                self._back_off_watch_after_store_error(
                    "read previous follow-up",
                    exc,
                    watch_id=watch_id,
                )
                return _FollowUpSlot(FOLLOW_UP_SLOT_STOPPED)
            if run is None:
                if lifetime_remaining is not None and lifetime_remaining <= 0:
                    return _FollowUpSlot(FOLLOW_UP_SLOT_LIFETIME_EXPIRED)
                return _FollowUpSlot(FOLLOW_UP_SLOT_READY)
            status = str(run.get("status") or "").strip().lower()
            if status not in terminal_statuses:
                if lifetime_remaining is not None and lifetime_remaining <= 0:
                    return _FollowUpSlot(
                        FOLLOW_UP_SLOT_LIFETIME_EXPIRED,
                        blocking_run_id=run_id,
                    )
                delay = WATCH_FOLLOW_UP_POLL_SECONDS
                if lifetime_remaining is not None:
                    delay = min(delay, lifetime_remaining)
                await asyncio.sleep(delay)
                continue
            if lifetime_remaining is not None and lifetime_remaining <= 0:
                return _FollowUpSlot(FOLLOW_UP_SLOT_LIFETIME_EXPIRED)
            if watch.mode != "forever":
                return _FollowUpSlot(FOLLOW_UP_SLOT_READY)
            completed_at = _parse_utc_timestamp(
                run.get("completed_at") or run.get("updated_at")
            )
            if completed_at is None:
                return _FollowUpSlot(FOLLOW_UP_SLOT_READY)
            wall_elapsed = (datetime.now(timezone.utc) - completed_at).total_seconds()
            if wall_elapsed >= 0:
                elapsed = wall_elapsed
            else:
                loop_now = asyncio.get_running_loop().time()
                if future_completion_seen is None or future_completion_seen[0] != run_id:
                    future_completion_seen = (run_id, loop_now)
                elapsed = loop_now - future_completion_seen[1]
            remaining = WATCH_MIN_REARM_SECONDS - elapsed
            if remaining <= 0:
                return _FollowUpSlot(FOLLOW_UP_SLOT_READY)
            delay = min(remaining, WATCH_FOLLOW_UP_POLL_SECONDS)
            if lifetime_remaining is not None:
                delay = min(delay, lifetime_remaining)
            await asyncio.sleep(delay)
        return _FollowUpSlot(FOLLOW_UP_SLOT_STOPPED)

    async def _commit_lifetime_timeout_async(
        self,
        watch: ManagedWatch,
        *,
        blocking_run_id: str | None = None,
    ) -> bool:
        if watch.job_target is not None:
            return await self._stop_job_at_lifetime_async(watch, blocking_run_id=blocking_run_id)
        kwargs: dict[str, Any] = {}
        if blocking_run_id is None:
            kwargs["body"] = _lifetime_timeout_hook_body(watch)
        else:
            kwargs["error"] = self._t(
                "harness.watch.lifetimeExpiredWithActiveFollowUp",
                run_id=blocking_run_id,
            )
        return await self._commit_cycle_result_async(
            watch,
            exit_code=124,
            error=kwargs.pop("error", None),
            disable=True,
            **kwargs,
        )

    async def _wait_for_job(self, watch: ManagedWatch, *, lifetime_started: float) -> None:
        """A job Watch's cycle: wait on the job handle until the job ends; never run anything.

        The handle outlives this process, so after a restart the next cycle re-attaches
        to the same job and reports it once. No pid is registered for this Watch: the
        stale-worker reaping at startup must never touch a job. The job host enforces
        the job's own deadline on every look (J3); the Watch's lifetime is enforced
        here; removal, pausing, and archive stop the job in ``_settle_unowned_jobs``,
        never through this task's cancellation, which a restart causes too.
        """

        while self._running:
            # File-system work stays off the loop every Session shares: the lease
            # stat and, below, the job host's path resolution each took 2 s on the
            # owner's controller when the disk was slow. A cancel (restart) during
            # either only abandons a read; the next start re-attaches to the job.
            if not await self._admit():
                return
            current = self.store.get_watch(watch.id)
            if current is None or not current.enabled or current.job_target is None:
                return
            watch = current
            lifetime_remaining: Optional[float] = None
            if watch.lifetime_timeout_seconds > 0:
                lifetime_remaining = watch.lifetime_timeout_seconds - (
                    asyncio.get_running_loop().time() - lifetime_started
                )
                if lifetime_remaining <= 0:
                    await self._commit_lifetime_timeout_async(watch)
                    return
            target = watch.job_target
            failure: Exception | None = None
            status = None
            try:
                host = await asyncio.to_thread(_job_host, target)
                if getattr(self.controller, "shutdown_requested", False):
                    # Before the look, which may enforce the job's deadline (a kill).
                    self._begin_stop()
                    return
                status = await host.wait(target["job_id"], deadline_s=0)
            except KeyError:
                status = None  # the job record is gone: report what is known
            except Exception as exc:
                failure = exc
            # The look above awaited; a shutdown that began meanwhile leaves this Watch
            # for the next start, whatever the look found.
            if getattr(self.controller, "shutdown_requested", False):
                self._begin_stop()
                return
            if isinstance(failure, ValueError):
                # Unreadable state (its deadline, say): the Watch cannot keep its promises
                # for this job, so it stops the command, and lets go only once the job
                # host confirms nothing of it runs.
                if await _stop_job(target, JOB_STOP_UNREADABLE):
                    await self._commit_job_result_async(watch)
                else:
                    await self._hold_unmanageable_job_async(watch, failure)
                return
            if failure is not None:
                # Possibly transient (I/O): keep the job, say so, and look again later.
                await self._hold_unmanageable_job_async(watch, failure)
                return
            if status is None or status.state != "running":
                await self._commit_job_result_async(watch)
                return
            delay = WATCH_JOB_POLL_SECONDS
            if lifetime_remaining is not None:
                delay = min(delay, lifetime_remaining)
            await asyncio.sleep(delay)

    async def _stop_job_at_lifetime_async(
        self,
        watch: ManagedWatch,
        *,
        blocking_run_id: str | None,
    ) -> bool:
        """The Watch's lifetime ended: stop the job it owns, then report how the job ended."""

        target = watch.job_target
        if not await _stop_job(target, JOB_STOP_WATCH_LIFETIME):
            # Retiring the Watch now would leave the job running with no owner.
            return await self._hold_unmanageable_job_async(
                watch, RuntimeError(f"job {target['job_id']} could not be stopped at the Watch's lifetime")
            )
        if blocking_run_id is None:
            return await self._commit_job_result_async(watch)
        # As for every Watch: while an earlier follow-up is still in flight, no second
        # report is queued; the stamp says why.
        return await self._commit_cycle_result_async(
            watch,
            exit_code=None,
            error=self._t(
                "harness.watch.lifetimeExpiredWithActiveFollowUp",
                run_id=blocking_run_id,
            ),
            disable=True,
            metadata_updates={
                WATCH_TARGET_METADATA_KEY: {**target, "released_at": _utc_now_iso()},
            },
        )

    async def _commit_job_result_async(self, watch: ManagedWatch) -> bool:
        """Report how the job ended through Watch's follow-up and retire the Watch, in one commit.

        The command's exit code goes into the report and the target, never into
        ``last_exit_code``: every reader of that column treats it as a waiter's code,
        where 64 means "no event" and 124 a timeout.
        """

        target = watch.job_target
        try:
            outcome = await asyncio.to_thread(_job_outcome, watch, target)
        except KeyError:
            outcome = _missing_job_outcome(watch, target)
        except _JobStillRunning as exc:
            # Never reported as ended: whoever called this had no proof it ended.
            return await self._hold_unmanageable_job_async(watch, exc)
        except Exception as exc:
            # The outcome cannot be read. The Watch lets go only once nothing of the job runs.
            if not await _stop_job(target, JOB_STOP_UNREADABLE):
                return await self._hold_unmanageable_job_async(watch, exc)
            outcome = _unreadable_job_outcome(watch, target)
        counts = {}
        if outcome.exit_code is not None:
            from core.agent_core.tools.job_survivors import exit_observation

            # Outside the stop-on-unreadable-state path: optional evidence is
            # never cause to stop a command or discard the shell's result.
            observation, counts = await exit_observation(str(target["state_dir"]))
            if observation:
                outcome = replace(outcome, report=f"{outcome.report}\n\n{observation}")
        return await self._commit_cycle_result_async(
            watch,
            exit_code=None,
            error=self._t(outcome.error_key, **outcome.error_args) if outcome.error_key else None,
            event_detected=outcome.event_detected,
            disable=True,
            prompt=(
                (
                    _build_prompt(watch.message or watch.prefix, outcome.report)
                    if outcome.event_detected
                    else _append_watch_message(outcome.report, watch)
                )
                if outcome.report
                else None
            ),
            metadata_updates={
                WATCH_TARGET_METADATA_KEY: {
                    **target,
                    **counts,
                    "exit_code": outcome.exit_code,
                    "released_at": _utc_now_iso(),
                },
                COMMAND_TIMED_OUT_METADATA_KEY: outcome.timed_out,
            },
        )

    async def _hold_unmanageable_job_async(self, watch: ManagedWatch, exc: BaseException) -> bool:
        """The Watch can neither follow nor stop its job: it keeps it, says so, and tries again later.

        Never released: letting go of a job that may still run would leave it with no
        owner. The stamp keeps the Watch enabled and queues no follow-up.
        """

        logger.warning(
            "Watch %s cannot follow or stop job %s; it keeps the job and retries: %s",
            watch.id,
            watch.job_target["job_id"],
            exc,
        )
        await self._commit_cycle_result_async(
            watch,
            exit_code=None,
            error=self._t("harness.watch.jobUnmanageable"),
            disable=False,
        )
        self._back_off_watch_after_store_error("hold an unmanageable job", exc, watch_id=watch.id)
        return False

    async def _report_late_limits(self) -> None:
        """Only the wrapper's late-stop outbox. No Watch per background process."""
        if not self._running or not self._owns_service_instance():
            return
        try:
            if await self._run_runtime_sync(self._drain_late_limits):
                notify = getattr(getattr(self.controller, 'runtime_work_supervisor', None), 'notify', None)
                if callable(notify):
                    notify(RuntimeWorkLane.REQUESTS)
        except Exception:
            logger.warning('Cannot check late job stops; will retry', exc_info=True)

    def _drain_late_limits(self) -> bool:
        from core.agent_core.tools.jobs import LocalJobHost

        root = agent_jobs_dir()
        if not (root / 'limits').is_dir():
            return False
        if self._late_job_host is None:
            self._late_job_host = LocalJobHost(str(root))
        queued = False
        for path, (job, line) in self._late_job_host.late_stops().items():
            try:
                queued |= self._queue_late_limit(job, line)
                # A crash between enqueue and unlink replays the same Run id.
                path.unlink(missing_ok=True)
            except Exception:
                logger.warning('Cannot deliver late stop for %s; will retry', path.name, exc_info=True)
        return queued

    def _queue_late_limit(self, job: dict[str, Any], line: str) -> bool:
        from core.scheduled_tasks_models import UnresolvableSessionTarget, resolve_session_id_target
        from core.vibe_agents import VibeAgentAccessError, ensure_agent_name_access
        from modules.agents.vibey.agent import VibeyAgent
        from storage.resource_access_service import ResourceAccessError, ensure_harness_definition_write, metadata_allows_harness_runtime

        backend = self.request_store.sqlite_backend
        if backend is None:
            raise RuntimeError('Job follow-ups require the Session ledger')
        job_id, session_id = job['job_id'], job['session_id']
        run_id = hashlib.sha256(f'job-limit:{job_id}'.encode()).hexdigest()[:32]
        if self.request_store.get_run(run_id) is not None:
            return False
        try:
            target = resolve_session_id_target(session_id)
            # Never take authority from the writable job directory. Use the
            # original Turn and the same access checks as a job Watch.
            route = VibeyAgent.job_route_for(backend.engine, job)
            if route.get('unverifiable_remote'):
                return False
            context = route.get('user_context')
            ensure_harness_definition_write(context)
            ensure_agent_name_access(target.agent_name, user_context=context)
            metadata = _with_job_watch_authority(None, context)
            if not metadata_allows_harness_runtime(metadata):
                return False
        except (UnresolvableSessionTarget, ResourceAccessError, VibeAgentAccessError):
            return False
        self.request_store.enqueue_agent_run(
            run_id=run_id, session_policy='existing', session_id=session_id, session_key=target.session_key.to_key(),
            agent_name=target.agent_name, agent_id=target.agent_id, source_kind='job_limit',
            source_actor=job_id, metadata=metadata, delivery_intent='steer', message=line,
        )
        return True

    async def _settle_unowned_jobs(self) -> None:
        """Stop the job of every job Watch that no longer owns it, then release that Watch.

        A Watch owns its job while it is enabled. Removal, pausing (``/new`` and a
        refused remote origin included), and Session archive all leave the row not
        enabled -- written by the CLI, the Web UI, or a teardown, in any process, maybe
        while this service was down -- so ownership is reconciled here from the rows
        rather than at each of those doorways.
        """

        if not await self._admit():
            return
        try:
            rows = await self._run_runtime_sync(self.store.list_job_watch_targets)
        except Exception:
            logger.warning("Could not read job Watches to settle their jobs", exc_info=True)
            return
        for row in rows:
            if _job_still_owned(row):
                continue
            if not await _stop_job(row["target"], _unowned_job_stop_reason(row)):
                continue
            try:
                await self._run_runtime_sync(
                    self.store.release_job_watch,
                    row["id"],
                    released_at=_utc_now_iso(),
                )
            except Exception:
                logger.warning("Could not release job Watch %s", row["id"], exc_info=True)

    async def _sleep_before_retry(
        self,
        watch: ManagedWatch,
        *,
        lifetime_started: float,
        delay_override: Optional[float] = None,
    ) -> None:
        delay = watch.retry_delay_seconds if delay_override is None else delay_override
        if watch.lifetime_timeout_seconds > 0:
            elapsed = asyncio.get_running_loop().time() - lifetime_started
            delay = min(
                delay,
                max(0.0, watch.lifetime_timeout_seconds - elapsed),
            )
        await asyncio.sleep(delay)

    async def _record_waiter_error(
        self, watch: ManagedWatch, activation: str, code: int, error: str,
        *, stderr: str = "", startup_reason_key: str | None = None,
    ) -> bool:
        """A forever waiter owns its cadence even while its owner cannot receive notices."""
        now = datetime.now(timezone.utc)
        prior = _failure_backoff(watch, activation)
        count = min(prior.get("count", 0) + 1, 5)
        since = prior.get("since") or now.isoformat()
        delay = max(watch.retry_delay_seconds, (30, 60, 120, 240, 300)[count - 1])
        next_at = now + timedelta(seconds=delay)
        state = {"activation": activation, "count": count, "since": since, "next": next_at.isoformat()}
        notice = {}
        if count == 3:
            from core.agent_input import format_harness_time
            from core.handlers.model_hub.events import bounded_diagnostic_detail

            if startup_reason_key:
                reason = self._t(startup_reason_key)
            else:
                reason = self._t("harness.watch.failureRetryExit", code=code)
                lines = stderr.rstrip().splitlines()
                if lines and (detail := bounded_diagnostic_detail(lines[-1])):
                    reason += ": " + _squash_error(detail, limit=180)
            notice = dict(
                request_id="wfe" + hashlib.sha256(f"{watch.id}\0{activation}\0{since}".encode()).hexdigest()[:29],
                hook_outcome=WATCH_HOOK_OUTCOME_FAILURE_RETRY,
                failure_detail=reason,
                prompt=self._t(
                    "harness.watch.failureRetryNotice", name=watch.name or watch.id, id=watch.id,
                    reason=reason, next_time=format_harness_time(next_at.astimezone()),
                ),
                follow_up_fence=False,
            )
        return await self._commit_cycle_result_async(
            watch, exit_code=code, error=error, require_activation=activation,
            metadata_updates={**(_end_retrying(watch) or {}), WATCH_FAILURE_BACKOFF: state}, **notice,
        )

    async def _run_watch(self, watch_id: str) -> None:
        from contextlib import nullcontext
        from storage.resource_access_service import HARNESS_ACCESS_FORBIDDEN_CODE, metadata_has_remote_resource_context

        lifetime_started: float | None = None
        self._watch_started_at[watch_id] = _utc_now_iso()
        self._runtime_state_dirty = True
        self._write_runtime_state()

        while self._running:
            if not await self._admit():
                return
            if self._watch_store_retry_in(watch_id) > 0:
                return
            if not await self._watch_store_call_async(
                watch_id,
                "reload",
                self.store.maybe_reload,
            ):
                return
            watch = self.store.get_watch(watch_id)
            if watch is None or not watch.enabled:
                return
            remote = metadata_has_remote_resource_context(watch.metadata)
            try:
                async with self._authority_lock if remote else nullcontext():
                    if not self._running or not self._owns_service_instance():
                        return
                    allowed = await self._run_runtime_sync(watch_allows_runtime, watch)
            except Exception as exc:
                self._back_off_watch_after_store_error("check authority", exc, watch_id=watch_id)
                return
            if not self._running or not self._owns_service_instance():
                return
            if not allowed:
                await self._watch_store_call_async(
                    watch.id,
                    "suspend_remote_origin",
                    lambda: self.store.mark_cycle_result(
                        watch.id,
                        exit_code=None,
                        error=HARNESS_ACCESS_FORBIDDEN_CODE,
                        disable=True,
                        require_definition=watch,
                    ),
                    guarded=True,
                )
                return
            # An edit can change the author without changing the activation.
            # Include edits from other processes during a slow binding check.
            if remote and not await self._watch_store_call_async(watch_id, "reload", self.store.maybe_reload):
                return
            if self.store.get_watch(watch_id) != watch:
                continue
            if lifetime_started is None:
                lifetime_started = _lifetime_started_monotonic(watch)

            follow_up_slot = await self._wait_for_follow_up_slot(
                watch_id,
                lifetime_started=lifetime_started,
            )
            if follow_up_slot.state == FOLLOW_UP_SLOT_STOPPED:
                return
            # Waiting for a previous Run can take arbitrarily long.
            if self._requires_service_lease and not await self._admit():
                return
            if self.store.get_watch(watch_id) != watch:
                continue
            if follow_up_slot.state == FOLLOW_UP_SLOT_LIFETIME_EXPIRED:
                await self._commit_lifetime_timeout_async(
                    watch,
                    blocking_run_id=follow_up_slot.blocking_run_id,
                )
                return

            lifetime_bounded_cycle = False
            if watch.lifetime_timeout_seconds > 0:
                elapsed = asyncio.get_running_loop().time() - lifetime_started
                remaining_lifetime = watch.lifetime_timeout_seconds - elapsed
                if remaining_lifetime <= 0:
                    await self._commit_lifetime_timeout_async(
                        watch,
                    )
                    return
                cycle_timeout = watch.timeout_seconds
                if cycle_timeout <= 0 or remaining_lifetime <= cycle_timeout:
                    cycle_timeout = remaining_lifetime
                    lifetime_bounded_cycle = True
            else:
                cycle_timeout = watch.timeout_seconds

            cycle_activation = str((watch.metadata or {}).get(LIFETIME_STARTED_AT_METADATA_KEY) or "")
            due = _parse_utc_timestamp(_failure_backoff(watch, cycle_activation).get("next"))
            if due is not None and (remaining := (due - datetime.now(timezone.utc)).total_seconds()) > 0:
                await asyncio.sleep(min(remaining, remaining_lifetime) if watch.lifetime_timeout_seconds > 0 else remaining)
                continue  # Recheck ownership, lifetime and any edits before starting.

            # ``guarded=True``: a REFUSED start guard stops the cycle here, BEFORE
            # ``_run_cycle`` spawns the waiter and before any hook is enqueued.
            # Watches already in steady stateless ``poll-wait`` state use a read-only
            # activation check instead of writing ``mark_cycle_start`` on every tick;
            # any cycle that actually persists a result stamps ``last_started_at`` there.
            monitor = getattr(self.controller, 'folder_monitor', None)
            if monitor and not watch.job_target and await monitor.blocked(watch.cwd):
                await asyncio.sleep(1)
                continue
            cycle_started_at = _utc_now_iso()
            persisted_started_at = watch.last_started_at
            skip_start_write = _is_quiet_poll_wait_steady(watch)
            if skip_start_write:
                if not await self._watch_store_call_async(
                    watch.id,
                    "check_activation",
                    lambda: self.store.is_activation_live(watch.id, cycle_activation),
                    guarded=True,
                ):
                    return
            else:
                if not await self._watch_store_call_async(
                    watch.id,
                    "mark_cycle_start",
                    lambda: self.store.mark_cycle_start(watch.id, started_at=cycle_started_at),
                    guarded=True,
                ):
                    return
                persisted_started_at = cycle_started_at
            watch = replace(watch, last_started_at=cycle_started_at)
            if watch.job_target is not None:
                await self._wait_for_job(watch, lifetime_started=lifetime_started)
                return
            cwd_error = None
            try:
                if watch.cwd:
                    try:
                        cwd_error = await read_folder(watch.cwd, lambda: _missing_watch_cwd_error(watch))
                    except FolderTimeout:
                        # It does not answer: nothing was started, and nothing is known about it.
                        await self._sleep_before_retry(
                            watch, lifetime_started=lifetime_started, delay_override=FOLDER_SILENT_RETRY_SECONDS)
                        continue
                if cwd_error:
                    raise FileNotFoundError(cwd_error)
                if skip_start_write:
                    self._defer_pid_persist_watches.add(watch.id)
                else:
                    self._defer_pid_persist_watches.discard(watch.id)
                try:
                    result = await self._run_cycle(watch, timeout_seconds=cycle_timeout)
                finally:
                    self._defer_pid_persist_watches.discard(watch.id)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if not self._owns_service_instance():
                    return
                if monitor and watch.cwd and await monitor.interrupted(watch.cwd):
                    continue
                if watch.mode == "forever":
                    if not await self._record_waiter_error(
                        watch, cycle_activation, 1, str(exc) or type(exc).__name__,
                        startup_reason_key="harness.watch.failureRetryCwd" if cwd_error else "harness.watch.failureRetryStart",
                    ):
                        return
                    continue
                if watch.cwd:
                    try:
                        cwd_error = await read_folder(watch.cwd, lambda: _missing_watch_cwd_error(watch))
                    except FolderTimeout:
                        await self._sleep_before_retry(
                            watch, lifetime_started=lifetime_started, delay_override=FOLDER_SILENT_RETRY_SECONDS)
                        continue
                if cwd_error:
                    await self._stop_watch_for_missing_cwd_async(watch, error_text=cwd_error)
                    return
                result = _CycleResult(
                    exit_code=1,
                    stdout="",
                    stderr=str(exc),
                    timed_out=False,
                    startup_failed=True,
                )

            if not self._owns_service_instance():
                return

            if monitor and watch.cwd and result.exit_code and (
                result.timed_out or result.exit_code in (4, 126) or 'EINTR' in result.stderr
                or 'Interrupted system call' in result.stderr
            ):
                if await monitor.interrupted(watch.cwd) and not result.timed_out:
                    continue
            if _is_done_cycle(watch, result):
                # The final hook, delivery acknowledgement and retirement must
                # share the existing guarded transaction. Never re-arm between them.
                event = bool(result.stdout.strip())
                await self._commit_cycle_result_async(
                    watch,
                    exit_code=DONE_EXIT_CODE,
                    error=None,
                    disable=True,
                    event_detected=event,
                    prompt=_build_prompt(watch.message or watch.prefix, result.stdout, printed=True) if event else None,
                    metadata_updates=_end_retrying(watch),
                    require_activation=cycle_activation,
                )
                return

            if result.exit_code == 0:
                if not await self._commit_success_cycle_async(
                    watch,
                    result,
                    require_activation=cycle_activation if skip_start_write else None,
                ):
                    return
                # The delivery count moved in the same transaction as the hook, so the
                # report is durable and every later cycle can see that it was -- after a
                # restart, and after a resume, which is the only reason it lives outside
                # the lifecycle columns. Nothing to carry in memory: the next iteration
                # re-reads the watch.
                if watch.mode != "forever":
                    return
                continue

            if _is_quiet_cycle(result):
                # A quiet cycle still has to leave a trace. Its output is the ONLY
                # record of what the waiter saw and chose not to report -- a green CI
                # summary, the review comments a filter swallowed -- and no hook
                # carries it, so without this line it is discarded with the process.
                # The stamp says a cycle ran and found nothing; the log says what.
                summary = _squash_tail(result.stderr, limit=NO_EVENT_SUMMARY_LOG_LIMIT) or _squash_tail(
                    result.stdout, limit=NO_EVENT_SUMMARY_LOG_LIMIT
                )
                logger.info(
                    "Watch cycle found nothing to report watch_id=%s name=%s%s",
                    watch.id,
                    watch.name or "-",
                    f": {summary}" if summary else "",
                )
                # No prompt, prefix or body: ``_hook_request`` returns None, so this
                # commits the cycle WITHOUT authorising a hook. The stamp still lands,
                # so ``vibe watch show`` can say the cycle ran and found nothing.
                #
                # Through the async wrapper like every other result branch: a store
                # failure here must back the watch off and stop it, not escape
                # ``_run_cycle`` and kill the task silently -- reconcile would restart
                # the same quiet cycle and hide the storage problem instead of
                # surfacing it.
                if not await self._commit_cycle_result_async(
                    watch,
                    exit_code=NO_EVENT_EXIT_CODE,
                    error=None,
                    disable=watch.mode == "once",
                    metadata_updates=_end_retrying(watch),
                    require_activation=cycle_activation if skip_start_write else None,
                ):
                    return
                if watch.mode != "forever":
                    return
                # The waiter decides its own polling cadence; the retry delay only
                # keeps a waiter that returns immediately from spinning the cycle loop.
                await self._sleep_before_retry(
                    watch,
                    lifetime_started=lifetime_started,
                )
                continue

            if result.timed_out or result.exit_code == 124:
                error_text = "timed out"
                if 124 in set(watch.retry_exit_codes):
                    # A retry authorises no hook: the watch keeps running, and there is
                    # nothing to tell the user yet. A configured retry is the waiter
                    # saying "still waiting", so it records its exit code and no error.
                    if not await self._commit_cycle_result_async(
                        watch,
                        exit_code=124,
                        error=None,
                        disable=False,
                        retrying_started_at=cycle_started_at,
                        retrying_activation=cycle_activation,
                    ):
                        return
                    await self._sleep_before_retry(
                        watch,
                        lifetime_started=lifetime_started,
                    )
                    continue
                if watch.mode == "forever":
                    if not await self._record_waiter_error(watch, cycle_activation, 124, error_text, stderr=result.stderr):
                        return
                    continue
                await self._commit_cycle_result_async(
                    watch,
                    exit_code=124,
                    error=error_text,
                    disable=True,
                    body=(
                        _lifetime_timeout_hook_body(watch)
                        if result.timed_out and lifetime_bounded_cycle
                        else _failure_hook_body(
                            watch,
                            exit_code=124,
                            error_text="" if result.timed_out else _squash_error(result.stderr),
                            timed_out=result.timed_out,
                            timeout_seconds=cycle_timeout if result.timed_out else None,
                        )
                    ),
                )
                return

            if result.exit_code in set(watch.retry_exit_codes):
                poll_delay = _poll_wait_delay(result)
                if poll_delay is not None:
                    # Stateless quiet poll: worker and waiter processes have already
                    # exited, cursors are durable on disk, and the service sleeps in
                    # asyncio until the next look without triggering a retrying notice.
                    # Only write to SQLite on state transition or every 15-minute heartbeat.
                    if _poll_wait_needs_persist(
                        watch,
                        exit_code=result.exit_code,
                        now=datetime.now(timezone.utc),
                        persisted_started_at=persisted_started_at,
                    ):
                        if not await self._commit_cycle_result_async(
                            watch,
                            exit_code=result.exit_code,
                            error=None,
                            disable=False,
                            metadata_updates=_end_retrying(watch),
                            require_activation=cycle_activation,
                        ):
                            return
                    await self._sleep_before_retry(
                        watch,
                        lifetime_started=lifetime_started,
                        delay_override=poll_delay,
                    )
                    continue
                # "Still waiting": the exit code is the whole verdict. ``last_error``
                # stays for real failures, so a healthy waiter never reads as broken.
                if not await self._commit_cycle_result_async(
                    watch,
                    exit_code=result.exit_code,
                    error=None,
                    disable=False,
                    retrying_started_at=cycle_started_at,
                    retrying_activation=cycle_activation,
                ):
                    return
                await self._sleep_before_retry(
                    watch,
                    lifetime_started=lifetime_started,
                )
                continue

            stderr_detail = _squash_error(result.stderr)
            error_text = stderr_detail or f"watch command exited with status {result.exit_code}"
            if watch.mode == "forever":
                if not await self._record_waiter_error(
                    watch, cycle_activation, result.exit_code, error_text, stderr=result.stderr,
                ):
                    return
                continue
            await self._commit_cycle_result_async(
                watch,
                exit_code=result.exit_code,
                error=error_text,
                disable=True,
                body=_failure_hook_body(
                    watch,
                    exit_code=result.exit_code,
                    error_text=stderr_detail,
                    startup_failed=result.startup_failed,
                ),
                require_activation=cycle_activation if skip_start_write else None,
            )
            return

    async def _run_cycle(
        self,
        watch: ManagedWatch,
        *,
        timeout_seconds: float,
    ) -> _CycleResult:
        """Run one waiter cycle through the shared supervised-command runner.

        The runner owns the process mechanics; this method owns watch policy:
        the active-pid/identity registries, runtime-state writes, and the
        localization of worker errors.
        """

        spawn_cwd = _watch_spawn_cwd(watch)
        loop = asyncio.get_running_loop()
        monitor = getattr(self.controller, 'folder_monitor', None)
        check = loop.call_later(3, monitor.probe, watch.cwd) if monitor and watch.cwd else None
        defer_pid_persist = watch.id in self._defer_pid_persist_watches
        pid_persisted = False
        pid_persist_handle: Optional[asyncio.TimerHandle] = None

        def _flush_deferred_pid() -> None:
            nonlocal pid_persisted, pid_persist_handle
            pid_persist_handle = None
            self._deferred_pid_watches.discard(watch.id)
            if watch.id in self._active_pids:
                pid_persisted = True
                self._runtime_state_dirty = True
                self._write_runtime_state()

        def _register_spawn(pid: int, identity: Optional[PersistedProcessIdentity]) -> None:
            nonlocal pid_persisted, pid_persist_handle
            self._active_pids[watch.id] = pid
            if identity is not None:
                self._active_process_identities[watch.id] = identity
            else:
                logger.warning(
                    "Unable to capture process identity for watch worker pid=%s watch_id=%s; "
                    "a future recovery will leave it untouched",
                    pid,
                    watch.id,
                )
            if defer_pid_persist and WATCH_POLL_WAIT_PID_PERSIST_DELAY_SECONDS > 0:
                self._deferred_pid_watches.add(watch.id)
                pid_persist_handle = loop.call_later(
                    WATCH_POLL_WAIT_PID_PERSIST_DELAY_SECONDS,
                    _flush_deferred_pid,
                )
            else:
                self._deferred_pid_watches.discard(watch.id)
                pid_persisted = True
                self._runtime_state_dirty = True
                self._write_runtime_state()

        try:
            result = await run_supervised_command(
                command=watch.command,
                shell_command=watch.shell_command,
                cwd=spawn_cwd,
                timeout_seconds=timeout_seconds,
                label=f"watch {watch.id}",
                on_spawn=_register_spawn,
                max_output_bytes=None,
                env=await with_managed_tools(background_command_env(
                    session_id=watch.session_id,
                    source="watch",
                    metadata=watch.metadata,
                )),
                # Which watch this waiter belongs to. A waiter that keeps persistent
                # state per watch -- cursor files, locks -- cannot otherwise tell
                # itself apart from an identically configured sibling watch, and two
                # of them sharing one file lose whichever events the other reports.
                extra_env=_cycle_env(watch),
            )
        except SupervisedCommandStartupError as exc:
            detail = self._localize_watch_worker_error(exc.detail)
            raise RuntimeError(
                detail or self._t("harness.watch.supervisorExitedDuringStartup")
            ) from None
        finally:
            if check:
                check.cancel()
            if pid_persist_handle is not None:
                pid_persist_handle.cancel()
                pid_persist_handle = None
            self._deferred_pid_watches.discard(watch.id)
            self._active_pids.pop(watch.id, None)
            self._active_process_identities.pop(watch.id, None)
            if pid_persisted:
                self._runtime_state_dirty = True
                self._write_runtime_state()

        if result.timed_out:
            return _CycleResult(
                exit_code=result.exit_code,
                stdout="",
                stderr=result.stderr,
                timed_out=True,
            )

        if watch_worker.decode_watch_worker_spawn_errno(result.stderr) and monitor and watch.cwd:
            if await monitor.interrupted(watch.cwd):
                raise InterruptedError(watch.cwd)
        # The worker's own status 1 is not an exit by the waiter, even when
        # that waiter uses 1 as an ordinary waiting code.
        worker_error = result.exit_code == 1 and bool(watch_worker.decode_watch_worker_error(result.stderr))
        if watch.mode == "forever" and worker_error:
            raise RuntimeError(self._localize_watch_worker_error(result.stderr.strip()))
        return _CycleResult(
            exit_code=result.exit_code,
            stdout=result.stdout.strip(),
            stderr=self._localize_watch_worker_error(result.stderr.strip()),
            timed_out=False,
            startup_failed=worker_error,
        )

    def _retrying_notice(
        self, watch: ManagedWatch, exit_code: Optional[int], cycle_started_at: str, *, activation: Optional[str] = None,
    ) -> dict[str, Any]:
        """The retry commit's extras: the run of retries, and its notice once per activation.

        A waiter that keeps returning "still waiting" while its own check is wrong is
        silent for hours (11-18: five hours "waiting on Apple"). Carried by the retry
        commit it already makes: no timer, and no extra run of the check. Both facts
        are durable and belong to the activation (``watch_lifetime_started_at``) that
        ran the check: a store retry or a supervisor restart neither loses nor repeats
        them, and a stale cycle cannot lend them to a newer activation. Runs on the
        store worker inside ``_commit_cycle_result``. On the shared SQLite ledger the
        marker and the notice commit together; split (file-backed) stores keep the
        same ordering as every other Watch hook there (HFR-267). The notice id is
        stable per activation, so a replayed commit cannot queue it twice.
        """
        # The activation this check ran in, read before it ran. The commit requires it
        # (``mark_cycle_result(require_activation=...)``): a pause or a re-arm that
        # landed meanwhile refuses the stamp and its notice together (#4015 review).
        metadata = watch.metadata or {}
        if activation is None:
            activation = str(metadata.get(LIFETIME_STARTED_AT_METADATA_KEY) or "")
        recorded = metadata.get(RETRYING_SINCE_METADATA_KEY)
        since = (
            str(recorded.get("since") or "")
            if isinstance(recorded, dict) and recorded.get("activation") == activation
            else ""
        ) or cycle_started_at
        extras: dict[str, Any] = {
            "metadata_updates": {RETRYING_SINCE_METADATA_KEY: {"activation": activation, "since": since}},
            "require_activation": activation,
        }
        try:
            elapsed = (datetime.now(timezone.utc) - parse_iso_datetime(since)).total_seconds()
        except ValueError:
            return extras
        notice_id = "wrn" + hashlib.sha256(f"{watch.id}\0{activation}".encode()).hexdigest()[:9]
        if elapsed < WATCH_RETRY_NOTICE_SECONDS:
            return extras
        if metadata.get(RETRY_NOTICE_ACTIVATION_METADATA_KEY) == activation:
            return extras
        extras["metadata_updates"][RETRY_NOTICE_ACTIVATION_METADATA_KEY] = activation
        extras.update(
            hook_outcome=WATCH_HOOK_OUTCOME_RETRYING,
            prompt=self._t(
                "harness.watch.retryingNotice", id=watch.id, elapsed=self._elapsed_text(elapsed), code=exit_code,
            ),
            follow_up_fence=False,
            request_id=notice_id,
        )
        return extras

    def _elapsed_text(self, seconds: float) -> str:
        minutes = int(seconds // 60)
        hours, minutes = divmod(minutes, 60)
        if hours:
            return self._t("harness.watch.elapsedHours", hours=hours, minutes=minutes)
        return self._t("harness.watch.elapsedMinutes", minutes=minutes)

    def _hook_request(
        self,
        watch: ManagedWatch,
        *,
        event_detected: bool = False,
        hook_outcome: Optional[str] = None,
        prompt: Optional[str] = None,
        prefix: Optional[str] = None,
        body: Optional[str] = None,
    ) -> Optional[TaskExecutionRequest]:
        """The cycle's completion hook, BUILT and not yet durable.

        ``None`` when there is no prompt to deliver. Composing the request is pure;
        ``_commit_cycle_result`` decides where it becomes durable.
        """

        final_prompt = prompt or _build_prompt(prefix, body)
        if not final_prompt:
            return None
        note = (watch.message or watch.prefix or "").strip()
        return self.request_store.build_hook_send(
            session_key=watch.session_key,
            session_id=watch.session_id,
            post_to=watch.post_to,
            deliver_key=watch.deliver_key,
            prompt=final_prompt,
            agent_name=watch.agent_name,
            session_policy=watch.session_policy,
            run_type="watch",
            definition_id=watch.id,
            source_kind="watch",
            metadata={
                **watch.metadata,
                WATCH_HOOK_OUTCOME_METADATA_KEY: hook_outcome
                or (
                    WATCH_HOOK_OUTCOME_EVENT
                    if event_detected
                    else WATCH_HOOK_OUTCOME_WAITER_FAILURE
                ),
                WITH_ITS_NOTE: bool(note) and f"\n{note}\n" in f"\n{final_prompt}\n",
            },
        )

    def _persist_cycle_result(
        self,
        watch: ManagedWatch,
        *,
        request: Optional[TaskExecutionRequest],
        exit_code: Optional[int],
        error: Optional[str],
        event_detected: bool,
        acknowledge_event: bool,
        disable: bool,
        pause: bool,
        metadata_updates: Optional[dict[str, Any]],
        follow_up_fence: bool = True,
        require_activation: Optional[str] = None,
    ) -> bool:
        updates = dict(metadata_updates or {})
        if request is not None and follow_up_fence:
            updates[FOLLOW_UP_RUN_ID_METADATA_KEY] = request.id
            request.metadata = {
                **watch.metadata,
                **updates,
                WATCH_HOOK_OUTCOME_METADATA_KEY: request.metadata.get(
                    WATCH_HOOK_OUTCOME_METADATA_KEY
                ),
                WITH_ITS_NOTE: request.metadata.get(WITH_ITS_NOTE),
            }
            if device_channel_release.browser_account_channel_enabled():
                from storage.browser_handover_grants import WATCH_CYCLE_KEY

                request.metadata[WATCH_CYCLE_KEY] = watch.last_started_at
            if is_watch_failure_report(request.request_type, request.metadata) and error:
                # Preserve the waiter's diagnostic, not the full Agent hook prompt,
                # if no owner can receive the report.
                request.metadata["watch_failure_detail"] = error
            if event_detected and acknowledge_event:
                request.metadata[DELIVERY_ACK_METADATA_KEY] = _delivered_reports(watch) + 1
        # A follow-up Run has a different audience. Strip private job references.
        if request is not None:
            from storage.job_watch_privacy import without_command
            request.metadata = without_command(request.metadata)
        atomic = request is not None and _shared_run_ledger_backend(
            self.store, self.request_store
        ) is not None
        queued_run = self.request_store.queued_run_payload(request) if atomic and request else None
        if not self._watch_store_call(
            watch.id,
            "mark_cycle_result",
            lambda: self.store.mark_cycle_result(
                watch.id,
                exit_code=exit_code,
                error=error,
                started_at=watch.last_started_at,
                event_detected=event_detected,
                acknowledge_event=acknowledge_event,
                disable=disable,
                pause=pause,
                metadata_updates=updates,
                queued_run=queued_run,
                **({"require_activation": require_activation} if require_activation is not None else {}),
            ),
            guarded=True,
        ):
            return False
        if request is not None and queued_run is None:
            self.request_store.enqueue(request)
        return True

    def _commit_cycle_result(
        self,
        watch: ManagedWatch,
        *,
        exit_code: Optional[int],
        error: Optional[str],
        event_detected: bool = False,
        acknowledge_event: bool = True,
        disable: bool = False,
        pause: bool = False,
        metadata_updates: Optional[dict[str, Any]] = None,
        hook_outcome: Optional[str] = None,
        prompt: Optional[str] = None,
        prefix: Optional[str] = None,
        body: Optional[str] = None,
        follow_up_fence: bool = True,
        request_id: Optional[str] = None,
        failure_detail: Optional[str] = None,
        retrying_started_at: Optional[str] = None,
        retrying_activation: Optional[str] = None,
        require_activation: Optional[str] = None,
    ) -> bool:
        """Record a cycle's outcome and queue the hook it authorises, as ONE decision.

        ``False`` means the guarded stamp was refused, nothing was written and no hook
        exists; the caller must stop the watch.

        HFR-267 made the guarded stamp run BEFORE the hook, which was necessary and not
        sufficient: TWO COMMITS ARE NOT ONE DECISION.

            self.store.mark_cycle_result(...)             # transaction 1, COMMITS
            self.request_store.enqueue_hook_send(...)      # transaction 2, COMMITS

        A ``/new`` reclaim or an archive from another connection can commit in the gap
        between those commits. The stamp is accepted -- it won its compare-and-set
        fairly, against the state that existed when it ran -- and the hook is queued
        afterwards anyway, into a session the teardown has deleted and under a
        definition it has paused or soft-deleted. Nothing is refused, because by the
        time the teardown lands there is nothing left to refuse. Reordering moved the
        window; it could not close it.

        And the ordering introduced the inverse: a failure between the two commits left
        a ``once``/terminal watch durably DISABLED with its completion hook lost, so the
        user is never told the watch finished.

        Both disappear when the stamp and the outbox row share a transaction (HFR-269).
        When the two stores do not share a database -- file-backed test and legacy
        configurations -- they cannot, and the fallback keeps HFR-267's order; the
        file-backed watch store has no compare-and-set for a teardown to outrun.
        """

        if retrying_started_at is not None:
            # Decided here, on the store worker that commits it, from the stored Watch.
            extras = self._retrying_notice(watch, exit_code, retrying_started_at, activation=retrying_activation)
            metadata_updates = {**(metadata_updates or {}), **extras.pop("metadata_updates", {})}
            hook_outcome = extras.get("hook_outcome", hook_outcome)
            prompt = extras.get("prompt", prompt)
            follow_up_fence = extras.get("follow_up_fence", follow_up_fence)
            request_id = extras.get("request_id", request_id)
            require_activation = extras.get("require_activation")
        request = self._hook_request(
            watch,
            event_detected=event_detected,
            hook_outcome=hook_outcome,
            prompt=prompt,
            prefix=prefix,
            body=body,
        )
        if request is not None and request_id:
            request.id = request_id
        if request is not None and failure_detail:
            request.metadata["watch_failure_detail"] = failure_detail
        return self._persist_cycle_result(
            watch,
            request=request,
            exit_code=exit_code,
            error=error,
            event_detected=event_detected,
            acknowledge_event=acknowledge_event,
            disable=disable,
            pause=pause,
            metadata_updates=metadata_updates,
            follow_up_fence=follow_up_fence,
            require_activation=require_activation,
        )

    async def _commit_cycle_result_async(
        self,
        watch: ManagedWatch,
        **kwargs: Any,
    ) -> bool:
        try:
            committed = await self._run_runtime_sync(
                self._commit_cycle_result,
                watch,
                **kwargs,
            )
        except Exception as exc:
            self._back_off_watch_after_store_error(
                "mark_cycle_result",
                exc,
                watch_id=watch.id,
            )
            return False
        if committed:
            self._watch_store_retries.pop(watch.id, None)
        return committed

    def _stop_watch_for_missing_cwd(self, watch: ManagedWatch, *, error_text: str) -> None:
        watch_label = watch.name or watch.id
        self._commit_cycle_result(
            watch,
            exit_code=1,
            error=error_text,
            disable=True,
            body=_append_watch_message(
                (
                    f"Watch '{watch_label}' stopped because its working directory is no longer available.\n"
                    f"Working directory: {watch.cwd}\n"
                    "Update or recreate the watch with a valid cwd before monitoring continues."
                ),
                watch,
            ),
        )

    async def _stop_watch_for_missing_cwd_async(
        self,
        watch: ManagedWatch,
        *,
        error_text: str,
    ) -> bool:
        try:
            return await self._run_runtime_sync(
                self._stop_watch_for_missing_cwd,
                watch,
                error_text=error_text,
            )
        except Exception as exc:
            self._back_off_watch_after_store_error(
                "mark_cycle_result",
                exc,
                watch_id=watch.id,
            )
            return False


def agent_jobs_dir() -> Path:
    """Where Vibey's jobs live (plan section 5.3): the adapter's ``LocalJobHost`` hosts them here."""

    return paths.get_state_dir() / "agent_core" / "jobs"


def _job_target_from_meta(job: Mapping[str, Any]) -> dict[str, Any]:
    """The Watch target for a job's ``meta.json`` (``job.schema.json``); ``ValueError`` if it cannot be one."""

    job_id = job.get("job_id")
    state_dir = job.get("state_dir")
    command = job.get("command")
    if not isinstance(job_id, str) or not job_id.startswith("job_"):
        raise ValueError("a job Watch needs the job's job_id")
    if not isinstance(state_dir, str) or not os.path.isabs(state_dir):
        raise ValueError("a job Watch needs the job's absolute state_dir")
    if os.path.basename(os.path.normpath(state_dir)) != job_id:
        raise ValueError("the job's state_dir does not name its job_id")
    if not isinstance(command, str):
        raise ValueError("a job Watch needs the job's command")
    if not str(job.get("session_id") or "").strip():
        raise ValueError("a job Watch needs the job's session_id")
    target = {"kind": WATCH_TARGET_KIND_JOB, "job_id": job_id, "state_dir": state_dir, "command": command}
    if job.get('speaks_by_send') is True:
        target.update(command='', speaks_by_send=True, response_id=job.get('response_id'),
                      response_seq=job.get('response_seq'), tool_call_id=job.get('tool_call_id'))
    return target


def _job_host(target: Mapping[str, Any]):
    """The job host over the directory that holds ``target``'s job (``LocalJobHost``, PR #2337)."""

    from core.agent_core.tools.jobs import LocalJobHost

    state_dir = os.path.normpath(str(target.get("state_dir") or ""))
    if not os.path.isabs(state_dir) or os.path.basename(state_dir) != target["job_id"]:
        raise ValueError(f"job Watch target has no usable job directory: {state_dir!r}")
    return LocalJobHost(os.path.dirname(state_dir))


async def _stop_job(target: Mapping[str, Any], reason: str, *, skip_exited: bool = False) -> bool:
    """Kill ``target``'s process tree through its job host with ``reason``.

    ``True`` only with proof that nothing of the job runs: its record is gone, or the
    job host's status says it is not running. Anything else, a failed kill included,
    is ``False``, and the caller must keep the job.
    """

    job_id = target["job_id"]
    try:
        host = _job_host(target)
    except Exception:
        logger.warning("Job %s has no usable job directory; it cannot be stopped", job_id, exc_info=True)
        return False
    try:
        if skip_exited and host.exited_without_group(job_id):
            return True
        await host.kill(job_id, reason=reason)
    except KeyError:
        return True  # the record is gone
    except Exception:
        # The status below still decides: a job that already ended needs no kill.
        logger.warning("Could not stop job %s (%s)", job_id, reason, exc_info=True)
    try:
        return host.status(job_id).state != "running"
    except KeyError:
        return True
    except Exception:
        logger.warning("Could not confirm that job %s stopped", job_id, exc_info=True)
        return False


def _job_still_owned(row: Mapping[str, Any]) -> bool:
    """Whether the Watch of a ``list_job_watch_targets`` row still owns its job.

    Enabled and not removed: a job Watch is never re-enabled once it lets go
    (``watch_metadata_after_resume`` refuses), so this cannot flip back.
    """

    return bool(row["enabled"] and not row["deleted"])


def _unowned_job_stop_reason(row: Mapping[str, Any]) -> str:
    if row["deleted"]:
        return JOB_STOP_SESSION_ARCHIVED if row["session_archived"] else JOB_STOP_WATCH_REMOVED
    return JOB_STOP_WATCH_DISABLED


class _JobStillRunning(RuntimeError):
    """A job whose outcome was asked for has not ended."""


@dataclass(frozen=True)
class _JobOutcome:
    #: The follow-up for the agent, in the ``bash`` tool's English.
    report: str
    exit_code: Optional[int]
    #: The Watch's ``last_error``, which people read: an i18n key and its arguments.
    error_key: Optional[str]
    error_args: dict[str, Any]
    timed_out: bool
    event_detected: bool = True


def _job_outcome(watch: ManagedWatch, target: Mapping[str, Any]) -> _JobOutcome:
    """How the job ended, as the Watch follow-up states it (C-7 section 5).

    The command, the exit code, the elapsed time, and the output tail under the
    ``bash`` tool's rules: its truncation notices, and ``Full output:`` only for a log
    that was never bounded on disk (J4). Raises ``KeyError`` when the job record is
    gone.
    """

    from core.agent_core.tools.output import JobOutput

    host = _job_host(target)
    job_id = target["job_id"]
    meta = host.meta(job_id)
    status = host.status(job_id)
    if status.state == "gone" and host.belongs_to_another_home(job_id):
        # A copy never owned this job. Release its Watch without a failure or a follow-up.
        return _JobOutcome("", None, None, {}, False, event_detected=False)
    if status.state == "running":
        raise _JobStillRunning(f"job {job_id} is still running")
    output = JobOutput(host, job_id)
    output.finish()
    text, truncation = output.render("(no output)")
    reason = host.stop_reason(job_id)
    line, error_key, error_args, timed_out = _job_status(
        watch, status, reason, meta.get("timeout_s"),
        uncertain=status.state == "gone" and host.unconfirmed_stop(job_id, reason),
    )
    elapsed = _job_elapsed_seconds(meta, str(target["state_dir"]))
    header = f"Watch {watch.id} finished" + (f" after {_format_elapsed(elapsed)}." if elapsed is not None else ".")
    location = output.where()
    if target.get('speaks_by_send'):
        hint = _job_output_hint(watch)
        text = text.replace(f' {location}]', f' {hint}]' if hint else ']').replace(f'[{location}]', f'[{hint}]' if hint else '')
        location = hint
    parts = [header, *_report_command(target), "", text]
    if truncation is None and location:
        parts += ["", location]
    parts += ["", line]
    return _JobOutcome(
        report="\n".join(parts),
        exit_code=status.exit_code if status.state == "exited" else None,
        error_key=error_key,
        error_args=error_args,
        timed_out=timed_out,
    )


def _job_output_hint(watch):
    from storage import resource_access_service as access
    from storage.project_access_service import manages

    # The Watch's authority, never that of the worker that happens to finish it.
    metadata = watch.metadata or {}
    if access.metadata_has_remote_resource_context(metadata):
        try:
            if not manages(access.resource_user_context_from_metadata(metadata)):
                return ''
        except access.ResourceAccessError:
            return ''
    elif metadata.get(JOB_WATCH_AUTHORIZATION_METADATA_KEY) != JOB_WATCH_LOCAL_AUTHORIZATION:
        return ''
    return f'Output log: run `vibe watch show {watch.id}` for state_dir (output.log, tail.log).'


def _report_command(target):
    return [] if target.get('speaks_by_send') else [f"Command: {target['command']}"]


def _missing_job_outcome(watch: ManagedWatch, target: Mapping[str, Any]) -> _JobOutcome:
    line = f"The job record of this command is gone ({target['job_id']}), so how it ended is unknown"
    return _JobOutcome(
        report='\n'.join([f'Watch {watch.id} finished.', *_report_command(target), '', line]),
        exit_code=None,
        error_key="harness.watch.jobRecordGone",
        error_args={"job_id": target["job_id"]},
        timed_out=False,
        event_detected=False,
    )


def _unreadable_job_outcome(watch: ManagedWatch, target: Mapping[str, Any]) -> _JobOutcome:
    line = f"The job state of this command could not be read ({target['job_id']}), so how it ended is unknown"
    return _JobOutcome(
        report='\n'.join([f'Watch {watch.id} finished.', *_report_command(target), '', line]),
        exit_code=None,
        error_key="harness.watch.jobStateUnreadable",
        error_args={"job_id": target["job_id"]},
        timed_out=False,
        event_detected=False,
    )


def _job_status(
    watch: ManagedWatch,
    status: Any,
    stop_reason: Optional[str],
    timeout_s: Any,
    *,
    uncertain: bool = False,
) -> tuple[str, Optional[str], dict[str, Any], bool]:
    """How the job ended: the report's last line, the error's i18n key and arguments, and
    whether the job's own timeout ended it.

    A report comes only from an owning Watch, so the only stoppers it can name are the
    job's deadline, ``vibe stop``, the Watch's lifetime, and the Watch itself when the
    job's state could not be read. The lines are the ``bash``
    tool's (Pi's ``bash.ts``, MIT, Copyright (c) 2025 Mario Zechner) where it has one.
    """

    from core.agent_core.tools.args import format_number
    from core.agent_core.tools.job_limit_copy import limit_line
    from core.agent_core.tools.jobs import STOP_TIMEOUT, resource_stop

    if status.state == "exited":
        line = f"Command exited with code {status.exit_code}"
        if status.exit_code == 0:
            return line, None, {}, False
        return line, "harness.watch.jobExitedWithCode", {"code": status.exit_code}, False
    if breach := resource_stop(stop_reason):
        if uncertain:
            return limit_line(*breach, uncertain=True), 'harness.watch.jobLimitUnconfirmed', {}, False
        key = 'jobProcessLimit' if breach[0] == 'processes' else 'jobMemoryLimit'
        return limit_line(*breach), f'harness.watch.{key}', {}, False
    if stop_reason == STOP_TIMEOUT:
        if isinstance(timeout_s, (int, float)) and not isinstance(timeout_s, bool):
            return f"Command timed out after {format_number(timeout_s)} seconds", "harness.watch.jobTimedOut", {}, True
        return "Command timed out", "harness.watch.jobTimedOut", {}, True
    if stop_reason == JOB_STOP_VIBE_STOP:
        return "Command stopped by `vibe stop`", "harness.watch.jobStoppedByVibeStop", {}, False
    if stop_reason == JOB_STOP_WATCH_LIFETIME:
        line = (
            f"Command stopped: Watch {watch.id} reached its lifetime of "
            f"{format_number(watch.lifetime_timeout_seconds)} seconds"
        )
        return line, "harness.watch.jobStoppedAtLifetime", {}, False
    if stop_reason == JOB_STOP_UNREADABLE:
        return "Command stopped: its job state could not be read", "harness.watch.jobStoppedUnreadable", {}, False
    return "Command terminated without an exit code", "harness.watch.jobEndedWithoutExitCode", {}, False


def _job_elapsed_seconds(meta: Mapping[str, Any], state_dir: str) -> Optional[float]:
    """From the job's start to when it ended: its ``exit`` (or ``stopped``) record, else now."""

    created_at = meta.get("created_at")
    if not isinstance(created_at, str):
        return None
    started = _parse_utc_timestamp(created_at)
    if started is None:
        return None
    ended = time.time()
    for name in ("exit", "stopped"):
        try:
            ended = os.path.getmtime(os.path.join(state_dir, name))
            break
        except OSError:
            continue
    return max(0.0, ended - started.timestamp())


def _format_elapsed(seconds: float) -> str:
    total = int(round(seconds))
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours}h {minutes}m"
    if minutes:
        return f"{minutes}m {secs}s"
    return f"{secs}s"


# A job Watch records whose authority its follow-up runs under: a remote snapshot, or
# this marker for the installation's own (local) Turns. Never implied by absence.
JOB_WATCH_AUTHORIZATION_METADATA_KEY = "job_watch_authorization"
JOB_WATCH_LOCAL_AUTHORIZATION = "local"
# The snapshot of a remote Turn whose authorization could not be found.
UNVERIFIABLE_REMOTE_AUTHORIZATION = {"unverifiable": True}


def _with_job_watch_authority(metadata: Optional[Mapping[str, Any]], user_context: Any) -> dict[str, Any]:
    """``metadata`` recording ``user_context`` as a job Watch's authority: its snapshot, or the local marker."""
    from storage.resource_access_service import metadata_with_resource_user_context, resolve_resource_access_context

    result = metadata_with_resource_user_context(metadata, user_context)
    result.pop(JOB_WATCH_AUTHORIZATION_METADATA_KEY, None)
    if not resolve_resource_access_context(user_context).is_remote:
        result[JOB_WATCH_AUTHORIZATION_METADATA_KEY] = JOB_WATCH_LOCAL_AUTHORIZATION
    return result


def watch_allows_runtime(watch: "ManagedWatch") -> bool:
    """Whether a Watch may keep running and follow up, under the authority it recorded.

    A legacy (waiter-command) Watch keeps the rule that a missing snapshot means a
    local definition. A job Watch must carry its authorization explicitly: a remote
    snapshot that still passes the recheck, or the local marker; anything else,
    including an unverifiable snapshot, is denied.
    """
    from storage.resource_access_service import (
        RESOURCE_USER_CONTEXT_METADATA_KEY,
        metadata_allows_harness_runtime,
        metadata_has_remote_resource_context,
    )

    metadata = watch.metadata
    if watch.job_target is None:
        return metadata_allows_harness_runtime(metadata)
    if metadata_has_remote_resource_context(metadata):
        return (
            metadata[RESOURCE_USER_CONTEXT_METADATA_KEY] != UNVERIFIABLE_REMOTE_AUTHORIZATION
            and metadata_allows_harness_runtime(metadata)
        )
    return isinstance(metadata, dict) and metadata.get(JOB_WATCH_AUTHORIZATION_METADATA_KEY) == JOB_WATCH_LOCAL_AUTHORIZATION


async def hand_over_job(
    job: Mapping[str, Any],
    *,
    store: Optional[ManagedWatchStore] = None,
    **route: Any,
) -> str:
    """``LocalJobHost``'s ``on_hand_over``: the id of the job's Watch, adopted or created (J6).

    ``route`` goes to ``ManagedWatchStore.adopt_or_create_job_watch``: the Agent, the
    delivery target, a message, and the user context. Raises only when no Watch owns
    the job.
    """

    # The default store loads every Watch from the database when it is built, so it
    # is built on the worker too, never on the controller loop.
    return await asyncio.to_thread(
        lambda: (store or ManagedWatchStore()).adopt_or_create_job_watch(job, **route),
    )


def stop_all_jobs(store: Optional[ManagedWatchStore] = None, *, jobs_dir: Optional[Path] = None) -> None:
    """``vibe stop`` ends every command a job runs, as it ends other tool commands (plan section 5.3).

    Called holding the free service lock, so no service owns the jobs meanwhile.
    Watch-owned jobs go first, each stopped with the reason that applies: an enabled
    Watch stays enabled, and the next start re-attaches, finds the job stopped by
    ``vibe stop``, and reports that once; jobs of Watches that no longer own them are
    settled as the service would. Then jobs addressed by live wrappers or orphan
    groups are stopped, a foreground ``bash`` call's included. Restarts and
    upgrades never come here, so their jobs keep running.

    ``store`` defaults to the state database's, when there is one. The Watch half and
    the directory half are independent: Watch rows that cannot be read, or a row
    that cannot be settled, never keep the directory's jobs running.
    """

    rows: list[dict[str, Any]] = []
    try:
        if store is None and paths.get_sqlite_state_path().exists():
            store = ManagedWatchStore()
        if store is not None:
            rows = store.list_job_watch_targets()
    except Exception:
        logger.warning("vibe stop could not read job Watches; it still stops every job in the jobs directory", exc_info=True)
    directories = {os.path.realpath(str(jobs_dir or agent_jobs_dir()))}
    for row in rows:
        state_dir = str(row["target"].get("state_dir") or "")
        if os.path.isabs(state_dir):
            directories.add(os.path.realpath(os.path.dirname(os.path.normpath(state_dir))))

    from core.agent_core.tools.jobs import live_job_candidates

    async def _stop_all() -> None:
        try:
            candidates = live_job_candidates(directories)
        except Exception:
            logger.warning("vibe stop could not discover live jobs; still checking job Watches", exc_info=True)
            candidates = None
        for row in rows:
            try:
                owned = _job_still_owned(row)
                reason = JOB_STOP_VIBE_STOP if owned else _unowned_job_stop_reason(row)
                target = row["target"]
                # An exit records the shell's result. A live wrapper may still
                # drain background children; stop its group with the Watch's reason.
                skip_exited = candidates is not None and os.path.realpath(target["state_dir"]) not in candidates
                if await _stop_job(target, reason, skip_exited=skip_exited) and not owned:
                    store.release_job_watch(row["id"], released_at=_utc_now_iso())
            except Exception:
                logger.warning("vibe stop could not settle job Watch %s", row["id"], exc_info=True)
        for state_dir in sorted(candidates or ()):
            target = {"job_id": os.path.basename(state_dir), "state_dir": state_dir}
            await _stop_job(target, JOB_STOP_VIBE_STOP)

    asyncio.run(_stop_all())


def _signal_label(signal_number: int) -> str:
    try:
        return f"signal {signal_number} ({signal.Signals(signal_number).name})"
    except ValueError:
        return f"signal {signal_number}"


def _format_timeout_seconds(seconds: float) -> int:
    return int(round(seconds)) if seconds >= 1 else int(seconds)


def _append_watch_message(body: str, watch: ManagedWatch) -> str:
    saved = (watch.message or "").strip() or (watch.prefix or "").strip()
    if not saved:
        return body
    return f"{body}\n\nIts message, written for when it fires:\n{saved}"


def _lifetime_timeout_hook_body(watch: ManagedWatch) -> str:
    watch_label = watch.name or watch.id
    seconds = _format_timeout_seconds(watch.lifetime_timeout_seconds)
    phrase = "without reporting a new event" if watch.mode == "forever" else "without reporting its event"
    body = (
        f"Watch '{watch_label}' ended {phrase}: it reached its lifetime of {seconds} s.\n"
        "To go on watching, create it again, with more time if needed."
    )
    return _append_watch_message(body, watch)


def _failure_hook_body(
    watch: ManagedWatch,
    *,
    exit_code: int,
    error_text: str = "",
    timed_out: bool = False,
    timeout_seconds: Optional[float] = None,
    startup_failed: bool = False,
) -> str:
    """The hook text telling the Agent why a Watch stopped, with its message marked below."""

    watch_label = watch.name or watch.id
    detail = error_text.strip()
    if timed_out or exit_code == 124:
        if timed_out and timeout_seconds is not None:
            reason = f"the waiter ran out of time after {_format_timeout_seconds(timeout_seconds)} s."
        else:
            reason = "the waiter exited with timeout code 124."
        lines = [f"Watch '{watch_label}' ended without reporting its event: {reason}"]
        if not timed_out and detail:
            lines.append(f"Error: {detail}")
        lines.append("To go on watching, create it again, with more time if needed.")
        return _append_watch_message("\n".join(lines), watch)

    if startup_failed:
        lines = [f"Watch '{watch_label}' failed: the waiter could not start."]
        if detail:
            lines.append(f"Error: {detail}")
        lines.append("Nothing is known of the event. Fix the waiter and create it again.")
        return _append_watch_message("\n".join(lines), watch)

    if os.name != "nt" and exit_code < 0:
        sig_label = _signal_label(-exit_code)
        lines = [
            f"Watch '{watch_label}' ended without reporting its event: the waiter was stopped by {sig_label}."
        ]
        if detail:
            lines.append(f"Error: {detail}")
        lines.append("Nothing is known of the event. To go on watching, create it again.")
        return _append_watch_message("\n".join(lines), watch)

    lines = [f"Watch '{watch_label}' failed: the waiter exited with code {exit_code}."]
    if detail:
        lines.append(f"Error: {detail}")
    lines.append("Nothing is known of the event. Fix the waiter and create it again.")
    return _append_watch_message("\n".join(lines), watch)


#: How long a Watch may keep retrying before it says so, once per activation.
WATCH_RETRY_NOTICE_SECONDS = 3600


def _failure_backoff(watch: ManagedWatch, activation: str) -> dict[str, Any]:
    state = (watch.metadata or {}).get(WATCH_FAILURE_BACKOFF)
    if (watch.mode == "forever" and isinstance(state, dict) and state.get("activation") == activation
            and isinstance(state.get("count"), int) and 1 <= state["count"] <= 5):
        return state
    return {}


def _end_retrying(watch: ManagedWatch) -> dict[str, Any] | None:
    """Any outcome but a retry ends the run of consecutive retries."""
    return {RETRYING_SINCE_METADATA_KEY: None} if (watch.metadata or {}).get(RETRYING_SINCE_METADATA_KEY) else None


#: Between the note of whoever set the Watch, whom its line names, and what anybody can have written.
PRINTED = "[Printed by its command:]"


def _build_prompt(prefix: Optional[str], body: Optional[str], *, printed: bool = False) -> str:
    """``printed``: the body is what the command of the Watch printed, and not a report of Avibe's own about it."""
    note, text = (prefix or "").strip(), (body or "").strip()
    return "\n\n".join(filter(None, (note, f"{PRINTED}\n{text}" if printed and text else text)))


def _is_quiet_cycle(result: "_CycleResult") -> bool:
    """Did the waiter finish and say, in so many words, that nothing happened?

    Both halves are required. The exit code cannot carry this on its own because it
    is also ``sysexits`` EX_USAGE, and the marker cannot carry it on its own because
    a waiter that reports an event prints its findings and exits 0.
    """

    if result.exit_code != NO_EVENT_EXIT_CODE:
        return False
    return _has_no_event_marker(result.stderr) or _has_no_event_marker(result.stdout)


def _has_no_event_marker(text: Optional[str]) -> bool:
    """Is the marker a line of its own in ``text``?

    A whole line, not a substring: an EX_USAGE failure that merely mentions the
    protocol -- "missing avibe-watch: no-event marker" -- would otherwise be read as
    a quiet cycle, and its failure notice swallowed and, in forever mode, its broken
    command rerun forever.
    """

    return any(line.strip() == NO_EVENT_MARKER for line in (text or "").splitlines())


def _squash_error(text: str, *, limit: int = 240) -> str:
    compact = " ".join((text or "").split())
    if len(compact) <= limit:
        return compact
    return compact[: limit - 1].rstrip() + "…"


def _squash_tail(text: str, *, limit: int) -> str:
    """The END of ``text``, squashed to ``limit``.

    A quiet cycle's point is its last words. ``wait_action.py --only-on-failure``
    prints its green workflow summary just before exiting, after however many
    "still waiting" lines the poll took, so head-first truncation logs the waiting
    and drops the summary this log line exists to preserve.
    """

    compact = " ".join((text or "").split())
    if len(compact) <= limit:
        return compact
    return "…" + compact[-(limit - 1) :].lstrip()
