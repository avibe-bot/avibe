from __future__ import annotations

import heapq
import json
import logging
import time
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from itertools import islice
from pathlib import Path
from typing import Any, Callable, Collection, Iterable, Optional, Sequence, TypeVar
from zoneinfo import ZoneInfo

from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger
from sqlalchemy import (
    Integer,
    Text,
    and_,
    bindparam,
    case,
    cast,
    exists,
    func,
    insert,
    literal,
    literal_column,
    or_,
    select,
    text,
    tuple_,
    union_all,
    update,
)

from config import paths
from config.json_time import (
    json_dumps as _json_dumps,
    json_loads as _json_loads,
    parse_iso_datetime,
    utc_now_iso as _utc_now_iso,
)
from config.platform_registry import PLATFORM_REGISTRY
from storage import task_clock, task_recovery
from storage.agent_session_rows import (
    require_runnable_session,
    INBOX_SESSION_VISIBILITIES,
    reserve_write_lock,
    try_reserve_write_lock,
    session_openable_in_chat,
    unchanged_text,
)
from storage.db import (
    SQLITE_WRITE_RETRY_DELAYS,
    SqliteInvalidationProbe,
    _is_sqlite_busy,
    create_sqlite_engine,
    get_cached_sqlite_engine,
    is_migration_lock_held_by_current_thread,
    retry_sqlite_write,
)
from storage.delivery_states import DELIVERY_STATE_MATRIX
from storage.migrations import (
    background_store_current,
    background_tables_ready,
    ensure_background_indexes,
    guard_source_checkout_default_state_migration,
    initialize_background_tables,
)
from storage.models import (
    agents,
    agent_runs,
    agent_sessions,
    message_deliveries,
    messages,
    command_failure_incidents,
    run_definitions,
    scopes,
)
from storage.pagination import PageRequest, PageResult, page_result_from_limit_plus_one
from core.read_attribution import count_logical, outside_read_family, track_read_op
from core.watch_protocol import DONE_EXIT_CODE, NO_EVENT_EXIT_CODE
from storage.session_reclaim import (
    BOT_PAUSE,
    DEFINITION_AGENT_BINDING_REVISION_KEY,
    SESSION_SETTINGS_SNAPSHOT_KEY,
)
from vibe.message_types import types_with
from storage.background_definitions import _BackgroundDefinitionsMixin, record_command_failure
from storage.background_failure_notices import (
    ACK_EVIDENCE_DELIVERY_ONLY as ACK_EVIDENCE_DELIVERY_ONLY,
    ACK_EVIDENCE_RECEIPT as ACK_EVIDENCE_RECEIPT,
    HEALTH_DEGRADED as HEALTH_DEGRADED,
    HEALTH_FAILING as HEALTH_FAILING,
    HEALTH_HEALTHY as HEALTH_HEALTHY,
    HEALTH_UNKNOWN as HEALTH_UNKNOWN,
    HEALTH_WINDOW_HOURS as HEALTH_WINDOW_HOURS,
    HEALTH_WINDOW_RUNS as HEALTH_WINDOW_RUNS,
    INTERRUPT_REASON_SQL as INTERRUPT_REASON_SQL,
    NOTICE_FAILED as NOTICE_FAILED,
    NOTICE_KIND_BINDING_CHANGE as NOTICE_KIND_BINDING_CHANGE,
    NOTICE_KIND_FAILURE as NOTICE_KIND_FAILURE,
    NOTICE_PENDING as NOTICE_PENDING,
    NOTICE_SENT as NOTICE_SENT,
    NOTICE_SKIPPED as NOTICE_SKIPPED,
    NOTICE_TERMINAL_STATES as NOTICE_TERMINAL_STATES,
    OWED_FAILURE_NOTICE_KEY as OWED_FAILURE_NOTICE_KEY,
    OWED_NOTICE_INDEX as OWED_NOTICE_INDEX,
    OWED_NOTICE_KIND_SQL as OWED_NOTICE_KIND_SQL,
    OWED_NOTICE_NEXT_ATTEMPT_SQL as OWED_NOTICE_NEXT_ATTEMPT_SQL,
    OWED_NOTICE_STATE_SQL as OWED_NOTICE_STATE_SQL,
    RUN_INTERRUPTION_REASONS as RUN_INTERRUPTION_REASONS,
    WATCH_CIRCUIT_BREAKER_METADATA_KEY as WATCH_CIRCUIT_BREAKER_METADATA_KEY,
    WATCH_FOLLOW_UP_RUN_ID_METADATA_KEY as WATCH_FOLLOW_UP_RUN_ID_METADATA_KEY,
    WATCH_HOOK_OUTCOME_CIRCUIT_REPAIR as WATCH_HOOK_OUTCOME_CIRCUIT_REPAIR,
    WATCH_FAILURE_BACKOFF as WATCH_FAILURE_BACKOFF,
    WATCH_HOOK_OUTCOME_FAILURE_RETRY as WATCH_HOOK_OUTCOME_FAILURE_RETRY,
    WATCH_INFORMATIONAL_HOOKS as WATCH_INFORMATIONAL_HOOKS,
    WATCH_HOOK_OUTCOME_EVENT as WATCH_HOOK_OUTCOME_EVENT,
    WATCH_HOOK_OUTCOME_METADATA_KEY as WATCH_HOOK_OUTCOME_METADATA_KEY,
    WATCH_HOOK_OUTCOME_RETRYING as WATCH_HOOK_OUTCOME_RETRYING,
    WATCH_HOOK_OUTCOME_WAITER_FAILURE as WATCH_HOOK_OUTCOME_WAITER_FAILURE,
    WATCH_LIFETIME_STARTED_AT_METADATA_KEY as WATCH_LIFETIME_STARTED_AT_METADATA_KEY,
    WATCH_RECENT_EVENT_TIMESTAMPS_METADATA_KEY as WATCH_RECENT_EVENT_TIMESTAMPS_METADATA_KEY,
    WATCH_RETRY_NOTICE_ACTIVATION_METADATA_KEY as WATCH_RETRY_NOTICE_ACTIVATION_METADATA_KEY,
    WATCH_RETRYING_SINCE_METADATA_KEY as WATCH_RETRYING_SINCE_METADATA_KEY,
    WATCH_TARGET_KIND_JOB as WATCH_TARGET_KIND_JOB,
    WATCH_TARGET_METADATA_KEY as WATCH_TARGET_METADATA_KEY,
    JobWatchResumeRefused as JobWatchResumeRefused,
    _ACK_EVIDENCE_PRIORITY as _ACK_EVIDENCE_PRIORITY,
    _NEXT_ATTEMPT_NOT_TEXT as _NEXT_ATTEMPT_NOT_TEXT,
    _OWED_NOTICE_ATTEMPTS_SQL as _OWED_NOTICE_ATTEMPTS_SQL,
    _OWED_NOTICE_NEXT_ATTEMPT_TYPE_SQL as _OWED_NOTICE_NEXT_ATTEMPT_TYPE_SQL,
    _BackgroundFailureNoticeMixin,
    _UnstampableInstant as _UnstampableInstant,
    _callback_parent_owns_failure_notice as _callback_parent_owns_failure_notice,
    _decoded_failure_notice_metadata as _decoded_failure_notice_metadata,
    _expected_next_attempt_at as _expected_next_attempt_at,
    _is_a_definition_verdict as _is_a_definition_verdict,
    _job_watch_id as _job_watch_id,
    _merge_owed_failure_notice as _merge_owed_failure_notice,
    _merge_replayed_turn_delivery_evidence as _merge_replayed_turn_delivery_evidence,
    _not_a_retrying_notice as _not_a_retrying_notice,
    _not_an_out_of_band_interruption as _not_an_out_of_band_interruption,
    _owed_failure_notice_for_transition as _owed_failure_notice_for_transition,
    _report_still_needs_handoff as _report_still_needs_handoff,
    _run_can_own_failure_notice as _run_can_own_failure_notice,
    _watch_target_sql as _watch_target_sql,
    command_failure_is_record_only as command_failure_is_record_only,
    command_run_failure_policy as command_run_failure_policy,
    fail_unadmitted_reports_for_session_teardown as fail_unadmitted_reports_for_session_teardown,
    is_watch_failure_report as is_watch_failure_report,
    notice_write_expectation as notice_write_expectation,
    owed_notice_absent as owed_notice_absent,
    owed_notice_eligible as owed_notice_eligible,
    owed_notice_state_unchanged as owed_notice_state_unchanged,
    rearm_notices_for_escalations_canceled_with_session as rearm_notices_for_escalations_canceled_with_session,
    watch_activation_unchanged as watch_activation_unchanged,
    watch_job_target as watch_job_target,
    watch_metadata_after_resume as watch_metadata_after_resume,
)
from storage.background_turn_runs import (
    _DEFERRED_QUEUE_UPDATED_SESSION_IDS_KEY as _DEFERRED_QUEUE_UPDATED_SESSION_IDS_KEY,
    _DEFERRED_RUN_EVENT_ROWS_KEY as _DEFERRED_RUN_EVENT_ROWS_KEY,
    _cancel_aware_terminal_status as _cancel_aware_terminal_status,
    _capture_run_backend as _capture_run_backend,
    _defer_queue_updated_from_connection as _defer_queue_updated_from_connection,
    _defer_run_ids_updated_from_connection as _defer_run_ids_updated_from_connection,
    _defer_run_rows_updated_from_connection as _defer_run_rows_updated_from_connection,
    _pop_deferred_queue_updated_session_ids_from_connection as _pop_deferred_queue_updated_session_ids_from_connection,
    _publish_queue_updated as _publish_queue_updated,
    _publish_run_rows_updated as _publish_run_rows_updated,
    _retry_run_update_write as _retry_run_update_write,
    _run_rows_for_ids as _run_rows_for_ids,
    _runs_blocked_by_live_activities as _runs_blocked_by_live_activities,
    _turn_participant_terminal_write as _turn_participant_terminal_write,
    agent_run_cancellation_won_in_connection as agent_run_cancellation_won_in_connection,
    apply_live_agent_run_cancellation_in_connection as apply_live_agent_run_cancellation_in_connection,
    attach_agent_run_delivery_in_connection as attach_agent_run_delivery_in_connection,
    cancel_agent_runs_for_retired_deliveries_in_connection as cancel_agent_runs_for_retired_deliveries_in_connection,
    cancel_not_requested as cancel_not_requested,
    cancel_queued_agent_run_delivery_in_connection as cancel_queued_agent_run_delivery_in_connection,
    claim_agent_runs_for_turn_in_connection as claim_agent_runs_for_turn_in_connection,
    enqueue_run_in_connection as enqueue_run_in_connection,
    inspect_agent_runs_for_turn_in_connection as inspect_agent_runs_for_turn_in_connection,
    pop_deferred_run_event_rows_from_connection as pop_deferred_run_event_rows_from_connection,
    record_agent_run_delivery_outcome_in_connection as record_agent_run_delivery_outcome_in_connection,
    run_update_event_transaction as run_update_event_transaction,
    settle_agent_runs_for_turn_in_connection as settle_agent_runs_for_turn_in_connection,
    upsert_definition_in_connection as upsert_definition_in_connection,
)

logger = logging.getLogger(__name__)

CALLBACK_TERMINAL_TURN_ID_METADATA_KEY = "callback_terminal_turn_id"
RUN_LAST_ACTIVITY_METADATA_KEY = "last_activity_at"
TASK_PAUSED_AFTER_CONSUMPTION = "paused_after_consumption"
TASK_RETIREMENT_SCHEDULE_CONSUMED = "schedule_consumed"
BOT_CRON_RESUMED = "_avibe_bot_cron_resumed"
TASK_RETIREMENT_SCHEDULE_MISSED = "schedule_missed"
TASK_SCHEDULE_CONSUMED_METADATA_KEY = "task_schedule_consumed"
_VISIBLE_MESSAGE_RECEIPT_TYPES = types_with("inboxPreview")


def task_schedule_generation(metadata: Any) -> Optional[dict[str, str]]:
    """Return the exact one-shot generation owned by a scheduler Run.

    Older Runs used a boolean marker. That proves only that some schedule was
    consumed, not which generation owned the result, so it deliberately remains
    unknown instead of being reconstructed from mutable definition history.
    """

    if not isinstance(metadata, dict):
        return None
    raw = metadata.get(TASK_SCHEDULE_CONSUMED_METADATA_KEY)
    if not isinstance(raw, dict):
        return None
    fields = ("run_at", "timezone", "updated_at", "job_id", "retired_at")
    generation = {field: str(raw.get(field) or "").strip() for field in fields}
    return generation if all(generation.values()) else None


def _require_enabled_agent_identity(
    conn: Any,
    *,
    agent_name: Optional[str],
    expected_agent_id: Optional[str],
) -> None:
    """Validate one direct Agent selection inside its durable write transaction."""

    name = str(agent_name or "").strip()
    agent_id = str(expected_agent_id or "").strip()
    if not name or not agent_id:
        raise ValueError("an enabled Agent identity is required for this write")
    row = conn.execute(
        select(agents.c.id)
        .where(agents.c.id == agent_id)
        .where(agents.c.name == name)
        .where(agents.c.enabled == 1)
        .where(agents.c.archived_at.is_(None))
        .limit(1)
    ).first()
    if row is None:
        raise ValueError(f"agent '{name}' was archived, disabled, renamed, or replaced before the write")


def _require_agent_reference_identity(
    conn: Any,
    *,
    expected_agent_id: Optional[str],
) -> dict[str, str]:
    """Resolve an existing durable Agent reference by ID inside its write."""

    agent_id = str(expected_agent_id or "").strip()
    if not agent_id:
        raise ValueError("an Agent identity is required for this reference write")
    row = conn.execute(
        select(
            agents.c.id,
            agents.c.name,
            agents.c.backend,
            agents.c.enabled,
            agents.c.archived_at,
            agents.c.metadata_json,
        )
        .where(agents.c.id == agent_id)
        .limit(1)
    ).mappings().first()
    if row is None:
        raise ValueError(f"agent reference '{agent_id}' no longer exists")
    from core.vibe_agents import agent_reference_is_usable

    if not agent_reference_is_usable(
        enabled=bool(row["enabled"]),
        archived_at=row["archived_at"],
        metadata=_json_loads(row["metadata_json"], {}),
    ):
        raise ValueError(f"agent reference '{row['name']}' is disabled")
    return {
        "id": str(row["id"]),
        "name": str(row["name"]),
        "backend": str(row["backend"]),
    }


def _resolve_agent_identity_by_name(conn: Any, agent_name: Any) -> Optional[dict[str, str]]:
    """Resolve legacy spelling to the catalog's canonical durable identity."""

    cleaned_name = str(agent_name or "").strip()
    if not cleaned_name:
        return None
    from core.vibe_agents import normalize_agent_name

    try:
        normalized_name = normalize_agent_name(cleaned_name)
    except ValueError:
        return None
    row = conn.execute(
        select(agents.c.id, agents.c.name, agents.c.backend)
        .where(agents.c.normalized_name == normalized_name)
        .limit(1)
    ).mappings().first()
    if row is None:
        return None
    return {
        "id": str(row["id"]),
        "name": str(row["name"]),
        "backend": str(row["backend"]),
    }


def _pin_run_to_definition_agent(
    conn: Any,
    run_values: dict[str, Any],
    *,
    agent_name: Any,
) -> None:
    """Point a not-yet-inserted run row at the Agent its DEFINITION names now.

    Both stamp-plus-enqueue writers compose their run row LONG before the transaction
    opens: the escalation turn a command failure authorises, and the completion hook a
    terminal watch authorises, are built from the definition as the executor claimed
    it -- minutes or hours of command runtime earlier. A rename in that window rewrites
    ``run_definitions.agent_name`` and every ACTIVE run's reference (see
    ``core.vibe_agents._rewrite_references``), but this row does not exist yet, so it
    escapes the rewrite and is inserted naming an Agent the catalog no longer has.
    ``refresh_run_agent_reference`` then resolves nothing at claim time and the turn
    carrying the report cannot run -- while the notice its stamp suppressed is already
    gone. That is the one unrecoverable outcome the two-report invariant exists to
    prevent: neither report, not both.

    The narrower race -- a rename landing AFTER the payload was reloaded -- needs
    nothing here, because it bumps the definition's agent binding revision and
    ``definition_state_unchanged`` refuses the whole stamp, rolling both writes back.
    What survives that guard is a rename the reload already absorbed, leaving the
    definition current and only this pre-composed run row stale. So the name is read
    from the definition values being written in THIS transaction, and resolved to the
    catalog's durable ``agent_id`` so the NEXT rename cannot reopen the window. A row
    that already carries an ``agent_id`` is left alone: it is pinned by identity, which
    a rename does not move.
    """

    if str(run_values.get("agent_id") or "").strip():
        return
    name = str(agent_name or "").strip()
    if not name:
        return
    agent = _resolve_agent_identity_by_name(conn, name)
    if agent is None:
        # Archived or deleted, not renamed. Keep the definition's own spelling and
        # leave the claim to report it: inventing an id here would bind the turn to
        # an Agent the user removed.
        run_values["agent_name"] = name
        return
    run_values["agent_id"] = agent["id"]
    run_values["agent_name"] = agent["name"]


def resolve_run_at(run_at: str, timezone_name: Optional[str]) -> datetime:
    """The instant a one-shot ``run_at`` names, in the task's own timezone.

    A ``run_at`` with no UTC offset is not an instant — it is a wall-clock
    reading, and something has to say which zone to read it in. The task
    carries a ``timezone`` for exactly that, so that is the answer; resolving
    it any other way makes when a task fires depend on the machine.

    ``datetime.astimezone()`` is the other way, and it is the wrong one: on a
    naive value it silently assumes the *host* zone first. The scheduler used
    it while the payload used this rule, so the two disagreed by the offset
    between host and task zone and the UI promised a fire time the scheduler
    would not honour. One resolver, imported by both, is why that cannot come
    back — the scheduler at ``core/scheduled_tasks.py::_build_trigger`` and
    ``compute_next_run_at`` below are its two callers.
    """

    tz = ZoneInfo(timezone_name or "UTC")
    instant = parse_iso_datetime(run_at)
    return instant.replace(tzinfo=tz) if instant.tzinfo is None else instant.astimezone(tz)


def compute_next_run_at(
    *,
    enabled: bool,
    schedule_type: Optional[str],
    cron: Optional[str],
    run_at: Optional[str],
    timezone_name: Optional[str],
) -> Optional[str]:
    """Next fire time (tz-aware ISO) for a scheduled task, or None.

    Shared by the harness API payload and the CLI so the two never drift. A
    disabled task, an unparseable schedule, or an ``at`` task whose time has
    already passed all yield ``None``.
    """
    if not enabled or schedule_type not in ("cron", "at"):
        return None
    try:
        tz = ZoneInfo(timezone_name or "UTC")
        now = datetime.now(tz)
        if schedule_type == "cron":
            if not cron:
                return None
            trigger = CronTrigger.from_crontab(cron, timezone=tz)
        elif schedule_type == "at":
            if not run_at:
                return None
            instant = resolve_run_at(run_at, timezone_name)
            if instant.timestamp() <= now.timestamp():
                # A one-shot whose time has already passed has no next run.
                return None
            trigger = DateTrigger(run_date=instant)
        else:
            return None
        next_fire = trigger.get_next_fire_time(None, now)
        return next_fire.isoformat() if next_fire else None
    except Exception:
        return None


def _scheduled_next_fire_sort_key(row: dict[str, Any]) -> tuple[bool, datetime, str]:
    """Project and sort one enabled Task by its actual next fire instant."""

    next_run_at = compute_next_run_at(
        enabled=bool(row.get("enabled")),
        schedule_type=row.get("schedule_type"),
        cron=row.get("cron"),
        run_at=row.get("run_at"),
        timezone_name=row.get("timezone"),
    )
    row["next_run_at"] = next_run_at
    instant = _parse_iso_instant(next_run_at)
    return (
        instant is None,
        instant or datetime.max.replace(tzinfo=timezone.utc),
        str(row.get("id") or ""),
    )


RUN_STATUS_ALIASES: dict[str, str] = {
    "pending": "queued",
    "queued": "queued",
    "processing": "running",
    "running": "running",
    "completed": "succeeded",
    "succeeded": "succeeded",
    "failed": "failed",
    "canceled": "canceled",
    "cancelled": "canceled",
}
_LIKE_ESCAPE = "\\"
# Every run status Session teardown condemns, which is deliberately WIDER than the
# set it terminalizes in the same statement. Teardown flags all four
# ``cancel_requested`` and then flips only ``pending``/``queued`` to ``canceled`` on
# the spot; a run the executor has already claimed is canceled a moment later, by the
# executor, out of that transaction. For anything that has to compensate for a
# teardown cancel, the decision is made here, so this is the set to key on.
# ``storage.sessions_service._delete_agent_session_rows`` uses this directly;
# ``_ACTIVE_RUN_STATUSES`` in ``storage.workbench_sessions_service`` still mirrors it
# to keep that module's import graph unchanged, so widen the two together.
TEARDOWN_CONDEMNED_RUN_STATUSES = ("pending", "queued", "processing", "running")
# What a task/watch is *doing*, which is not what ``enabled`` records.
#
# ``enabled`` is a switch: it says whether the scheduler may fire the row, and
# nothing else. Reading it as a state made two different things look identical —
# a one-shot watch that finished on its own and a watch the user paused both
# store ``enabled = 0`` — and left the states users actually ask about
# ("what is running right now?", "what is still waiting?") unnameable. These
# four are derived per row from columns that already exist; no migration.
DEFINITION_LIFECYCLE_STATES = ("running", "waiting", "paused", "finished")
DEFINITION_STATUS_COUNTS = ("total",) + DEFINITION_LIFECYCLE_STATES
# The status filters the API accepts, and which states each one selects. An
# empty tuple means "no restriction". ``active`` is the default view: waiting and
# running are one question ("is this thing still live?"), and the row itself says
# which of the two it is, so it is a filter value without being a count key.
DEFINITION_STATUS_FILTERS: dict[str, tuple[str, ...]] = {
    "all": (),
    "active": ("waiting", "running"),
    "running": ("running",),
    "waiting": ("waiting",),
    "paused": ("paused",),
    "finished": ("finished",),
}
RUN_STATUS_COUNTS = ("all", "queued", "running", "succeeded", "failed", "canceled")
# run_definitions.definition_type -> the user-facing kind the UI routes on.
# The column says "scheduled"; every surface calls that thing a task.
_DEFINITION_KINDS = {"scheduled": "task", "watch": "watch"}
_BLANK_DEFINITION_SUMMARY: dict[str, Any] = {
    "definition_name": None,
    "definition_kind": None,
    "definition_deleted": False,
}
# Where a definition's session binding hides when it has no ``session_id``: a
# legacy IM binding, then a ``create_per_run`` delivery target. Precedence order.
_DEFINITION_SESSION_KEY_FIELDS = ("session_key", "deliver_key")
ORPHANED_TASK_OWNER_METADATA_KEY = "orphaned_task_owner"
TASK_OWNER_UNAVAILABLE_REASON_CODE = "task_owner_session_unavailable"
_SQLITE_TRIM_WHITESPACE = " \t\n\r\f\v"


def definition_owner_session_id(metadata: Any) -> Optional[str]:
    """Return a valid creation-owner Session ID from definition metadata."""

    if not isinstance(metadata, dict):
        return None
    created_by = metadata.get("created_by")
    if not isinstance(created_by, dict):
        return None
    caller = created_by.get("caller")
    if not isinstance(caller, dict):
        return None
    raw_owner = caller.get("session_id")
    if not isinstance(raw_owner, str):
        return None
    return raw_owner.strip() or None


def command_failure_policy(metadata: Any) -> str:
    """What a failed command run does: ``agent`` reports each one, ``auto``, the default, a repeated one once.

    A row that says nothing, or ``none`` as until 3.3.1, has the default: a Task had failed 620 times there and nobody
    was told (2027-01-01). The row stays as it is, for an older Avibe."""
    said = metadata.get("on_failure") if isinstance(metadata, dict) else None
    return "agent" if str(said or "").strip().lower() == "agent" else "auto"


def failure_owner_session_id(session_id: Any, session_policy: Any, metadata: Any) -> Optional[str]:
    """A success-only reserved Session never owns a definition's failure."""
    if session_policy in (None, "", "existing") and isinstance(session_id, str) and session_id.strip():
        return session_id.strip()
    return definition_owner_session_id(metadata)


TASK_FAILURE_OWNER_KEY = "task_failure_owner"


def snapshot_task_failure_owner(
    metadata: dict[str, Any], session_id: Any, session_policy: Any, run_id: str,
) -> dict[str, Any]:
    """Bind a deferred handoff to this fire, independently of its execution Session."""
    from storage.resource_access_service import RESOURCE_USER_CONTEXT_METADATA_KEY

    owner = failure_owner_session_id(session_id, session_policy, metadata)
    auth = metadata.get(RESOURCE_USER_CONTEXT_METADATA_KEY)
    if RESOURCE_USER_CONTEXT_METADATA_KEY in metadata and not isinstance(auth, dict):
        owner = None  # Malformed provenance is not a local grant.
    # The id distinguishes runtime provenance from free-form definition metadata
    # copied verbatim to a legacy Run. Null authority explicitly records local.
    return {"run_id": run_id, "session_id": owner, RESOURCE_USER_CONTEXT_METADATA_KEY: auth if owner else None}


def task_resume_block(metadata: Any, session_id: Any) -> Optional[dict[str, str]]:
    """Return the durable reason an orphaned Task cannot be resumed yet."""

    if str(session_id or "").strip() or not isinstance(metadata, dict):
        return None
    marker = metadata.get(ORPHANED_TASK_OWNER_METADATA_KEY)
    if not isinstance(marker, dict):
        return None
    if marker.get("reason_code") != TASK_OWNER_UNAVAILABLE_REASON_CODE:
        return None
    owner_session_id = str(marker.get("owner_session_id") or "").strip()
    if not owner_session_id:
        return None
    return {
        "code": TASK_OWNER_UNAVAILABLE_REASON_CODE,
        "owner_session_id": owner_session_id,
    }


def definition_owner_session_id_expression() -> Any:
    """Return the durable Session that manages a scheduled definition, when known.

    Definitions created from an Avibe Agent shell preserve their creation
    provenance under ``metadata_json.created_by.caller.session_id``. That is
    the owner used by user-facing Session projections: the execution target may
    be a newly-created Session, or absent for a pure command / per-run task.
    Invalid and legacy metadata deliberately resolve to ``NULL`` so callers can
    fall back to the historical bound ``run_definitions.session_id``. A recorded
    owner that has since been archived or removed is treated the same way for
    projections, preserving visibility for pre-upgrade orphaned definitions.
    """

    metadata_json = run_definitions.c.metadata_json
    raw_owner = func.json_extract(
        metadata_json,
        "$.created_by.caller.session_id",
    )
    return case(
        (
            func.json_valid(metadata_json) == 1,
            case(
                (
                    func.json_type(metadata_json, "$.created_by.caller.session_id")
                    == "text",
                    func.nullif(func.trim(raw_owner, _SQLITE_TRIM_WHITESPACE), ""),
                ),
                else_=None,
            ),
        ),
        else_=None,
    )


def definition_bound_to_session_expression(session_id: str) -> Any:
    """Match execution bindings, excluding stale bindings on per-run definitions."""

    return and_(
        run_definitions.c.session_id == session_id,
        run_definitions.c.session_policy.is_distinct_from("create_per_run"),
    )


def _definition_binding_value(session_policy: Any, value: Any) -> Any:
    """Per-run definitions have a placement policy, never a session binding."""

    return None if session_policy == "create_per_run" else value


def definition_binding_column(column: Any) -> Any:
    """The SQL equivalent for readers and guards comparing effective bindings."""

    return case((run_definitions.c.session_policy == "create_per_run", None), else_=column)


def scheduled_definition_owned_by_session_expression(session_id: str) -> Any:
    """Return the owner-first Session predicate for scheduled Task projections.

    Creation ownership wins while that owner Session still exists and is not
    archived. Once the owner is gone, the execution target resumes the legacy
    fallback so persisted Tasks remain visible instead of becoming orphaned.
    """

    owner_session_id = definition_owner_session_id_expression()
    owner_session_is_live = exists(
        select(literal(1))
        .select_from(agent_sessions)
        .where(
            agent_sessions.c.id == owner_session_id,
            agent_sessions.c.status != "archived",
        )
    )
    return or_(
        and_(owner_session_id == session_id, owner_session_is_live),
        and_(
            or_(owner_session_id.is_(None), ~owner_session_is_live),
            definition_bound_to_session_expression(session_id),
        ),
    )


def scheduled_definition_reclaimable_by_session_expression(session_id: str) -> Any:
    """Return the teardown predicate for scheduled Tasks touching a Session.

    Teardown is broader than banner projection: removing an execution target must
    also stop a Task created by a different Session from firing into that dead
    target. Owner-first remains the projection rule; this expression is only for
    reclaim and archive accounting.
    """

    # Teardown must retain the raw provenance match even after the owner row is
    # archived; that is the event that caused this cleanup. Projection uses the
    # liveness-aware owner-first expression above, while teardown covers both
    # owner identity and execution target identity.
    owner_session_id = definition_owner_session_id_expression()
    return or_(
        owner_session_id == session_id,
        definition_bound_to_session_expression(session_id),
    )


# The exit code a waiter that ran out of lifetime carries. Written by
# ``core/watches.py`` (the ``timeout`` convention), read here to tell an ending
# that ran out of time from one that failed.
_TIMEOUT_EXIT_CODE = 124
# The exit code a waiter carries when it ran to completion and found nothing worth
# an Agent turn. Shared with ``core/watches.py`` through ``core.watch_protocol``,
# read here because it is a CLEAN ending: the projections
# below classify every finished non-zero code as a failure, which reported an
# intentionally quiet cycle -- green CI, filtered review chatter -- as an error.
# 64 is also BSD ``sysexits`` EX_USAGE, so the supervisor only records it bare like
# this for a waiter that also printed the no-event marker; a generic command that
# rejects its own arguments is recorded with its error text and stays a failure
# here, because every branch above requires ``no_error``.
# The runs a definition's own executions are recorded as. A watch's supervisor
# heartbeat is *also* an ``agent_runs`` row and is ``running`` for as long as the
# waiter lives, so counting it as an execution would make every healthy waiter
# read as "running" and leave "waiting" unreachable. Waiter liveness is a
# separate field (``process_alive``), not a state.
_WATCH_RUNTIME_RUN_TYPE = "watch_runtime"


def _watch_runtime_run_id(watch_id: str) -> str:
    """A watch's one supervisor heartbeat row: written as, and read by, this primary key."""

    return f"runtime:{watch_id}"
# The Agent turn a ``--on-failure agent`` command fire queues to REPORT its failure.
# It carries the failing definition's own ``definition_id`` -- that link is how the
# Harness shows the turn beside the task -- and it settles ``succeeded`` whenever the
# Agent answers, because answering is all it was asked to do.
_TASK_ESCALATION_RUN_TYPE = "task_escalation"
EXECUTION_RUN_TYPES = frozenset(
    {
        "task_run",
        "hook_send",
        "agent_run",
        "scheduled",
        "watch",
        "webhook",
        _TASK_ESCALATION_RUN_TYPE,
    }
)
# Rows that carry a definition's id but are NOT a verdict on that definition. Both
# members present as the newest row for the definition and both settle ``succeeded``
# on their own schedule, so counted as verdicts they make a broken definition read
# healthy: the watch heartbeat on every service restart, the escalation turn on the
# very failure it exists to report.
_NON_VERDICT_RUN_TYPES = (_WATCH_RUNTIME_RUN_TYPE, _TASK_ESCALATION_RUN_TYPE)
# SQLite caps how many parameters one statement may bind (999 on builds before
# 3.32). Paged lookups stay far under it, but the unpaged harness lists resolve
# every row in the store at once, so batch resolvers chunk their id lists: a few
# queries on a large store instead of one that fails.
#
# The cap counts *bound parameters*, not values. A resolver that binds one
# parameter per value can take 400 of them; one that matches on a three-column
# tuple binds three, so 400 values would be 1200 parameters and the same "too
# many SQL variables" error the batching exists to prevent. Callers declare
# their cost via ``params_per_value`` and the chunk size follows from it.
_MAX_BOUND_PARAMS = 400
# Ids here are usually strings, but a resolver keyed on a composite (platform,
# scope_type, native_id) batches tuples through the same helper.
_BatchValue = TypeVar("_BatchValue")


def _id_batches(values: Iterable[_BatchValue], *, params_per_value: int = 1) -> list[list[_BatchValue]]:
    """De-duplicated, non-empty ids in chunks small enough to bind."""

    size = max(1, _MAX_BOUND_PARAMS // max(1, params_per_value))
    ids = [value for value in dict.fromkeys(values) if value]
    return [ids[start : start + size] for start in range(0, len(ids), size)]


def _present_harness_agents(conn, rows, *, definition_type=None):
    """Label only returned targets, never the caller, callback or delivery scope."""
    from storage.assistant_history import assistant_route, saved_label, session_label
    from storage.configured_assistants import configured_id, display_names

    # Definitions store the selected Agent's name; Runs have their own historical
    # backend column and must not have it inferred from today's catalog.
    by_name = {}
    if definition_type:
        for batch in _id_batches(row.get("agent_name") for row in rows if not configured_id(row.get("agent_name"))):
            query = select(agents.c.name, agents.c.backend).where(agents.c.name.in_(batch))
            by_name.update(conn.execute(query).tuples().all())

    routes = []
    for row in rows:
        name = row.get("agent_name")
        backend = row.get("agent_backend") or by_name.get(name) or assistant_route(row)
        if configured_id(backend):
            routes.append((row, backend))
    live = {}
    for batch in _id_batches(backend for _, backend in routes):
        live.update(display_names(conn, set(batch)))
    # A definition that inherits its pinned Session has no direct name. Do not
    # resolve it through today's default, or use a callback/creator in its place.
    inherited = [
        row for row in rows
        if definition_type and not row.get("agent_name") and row.get("session_id")
        and row.get("session_policy") != "create_per_run"
        and not (definition_type == "scheduled" and (row.get("shell_command") or row.get("command")))
        and not (definition_type == "watch" and watch_job_target(row.get("metadata")))
    ]
    session_ids = [row["session_id"] for row in inherited]
    session_ids.extend(row.get("session_id") for row, backend in routes if backend not in live)
    bindings = {}
    c = agent_sessions.c
    for batch in _id_batches(session_ids):
        for binding in conn.execute(
            select(c.id, c.agent_id, c.agent_name, c.agent_backend, c.metadata_json).where(c.id.in_(batch))
        ).mappings():
            bindings[binding["id"]] = binding
    inherited_ids = set()
    for row in inherited:
        binding = bindings.get(row["session_id"])
        if binding is not None:
            backend = assistant_route(binding) or binding["agent_backend"]
            if configured_id(backend):
                inherited_ids.add(backend)
    for batch in _id_batches(inherited_ids - live.keys()):
        live.update(display_names(conn, set(batch)))
    for row in inherited:
        binding = bindings.get(row["session_id"])
        if binding is not None and (assistant_route(binding) or binding["agent_backend"]) in inherited_ids:
            row.update(session_label(binding, _json_loads(binding["metadata_json"], {}), live))
    for row, backend in routes:
        binding = bindings.get(row.get("session_id"))
        saved = None
        if binding is not None and (assistant_route(binding) or binding["agent_backend"]) == backend:
            same_agent = all(not row.get(key) or row[key] == binding[key] for key in ("agent_id", "agent_name"))
            if same_agent:
                saved = saved_label(_json_loads(binding["metadata_json"], {}), binding["id"], backend)
        label = live.get(backend) or saved
        row["backend_display_name"] = label
        if backend not in live:
            row["backend_display_state"] = "removed"
        if assistant_route(row) == backend:
            row["agent_display_name"] = label
            if backend not in live:
                row["agent_display_state"] = "removed"
        else:
            row["agent_display_name"] = row.get("agent_name")

    # A named Agent's archive key is a routing reference, not its title.
    # Inherited definitions use only their target Session, never a callback.
    targets = [(row, row) for row in rows if row.get("agent_name")]
    targets.extend((row, bindings[row["session_id"]]) for row in inherited if row["session_id"] in bindings)
    _present_archived_agent_titles(conn, targets)


def _present_archived_agent_titles(conn, targets):
    from core.vibe_agents import AGENT_ARCHIVE_METADATA_KEY, ARCHIVED_AGENT_NAME_PREFIX

    candidates = [(row, target) for row, target in targets
                  if (target.get("agent_name") or "").startswith(ARCHIVED_AGENT_NAME_PREFIX)]
    archived = {}
    c = agents.c
    for batch in _id_batches(target["agent_name"] for _, target in candidates):
        for agent_id, name, metadata in conn.execute(
            select(c.id, c.name, c.metadata_json).where(c.name.in_(batch), c.archived_at.is_not(None),
                                                       c.source != "configured")
        ):
            archive = _json_loads(metadata, {}).get(AGENT_ARCHIVE_METADATA_KEY)
            title = archive.get("original_name") if isinstance(archive, dict) else None
            if isinstance(title, str) and title.strip():
                archived[name] = agent_id, title
    for row, target in candidates:
        match = archived.get(target["agent_name"])
        if match and target.get("agent_id") in (None, "", match[0]):
            row["agent_display_name"] = match[1]


class CallbackWriterBusy(RuntimeError):
    """No callback admission began. The parent still owns the pending answer."""


class DefinitionWriteConflict(RuntimeError):
    """A full-row definition write lost to a concurrent lifecycle/binding change.

    Raised by the callers that OWN a user action (``vibe task update``,
    ``vibe watch update``, pause/resume), never swallowed: the write did not
    happen, so reporting the mutated in-memory task back to the user would claim
    an edit the database refused.
    """

    def __init__(self, definition_id: str, *, definition_type: str = "definition") -> None:
        super().__init__(
            f"{definition_type} {definition_id} changed underneath this update "
            "(its Session binding, enabled state, deletion or reclaim snapshot moved); "
            "nothing was written"
        )
        self.definition_id = str(definition_id)
        self.definition_type = str(definition_type)


class TaskResumeBlocked(RuntimeError):
    """A paused Task has neither a surviving owner nor an execution target."""

    code = TASK_OWNER_UNAVAILABLE_REASON_CODE

    def __init__(self, definition_id: str, owner_session_id: str) -> None:
        super().__init__(
            f"task {definition_id} cannot be resumed because its owner Session "
            f"{owner_session_id} is unavailable and it has no execution target"
        )
        self.definition_id = str(definition_id)
        self.owner_session_id = str(owner_session_id)


class TaskScheduleRetired(RuntimeError):
    """A consumed or missed one-shot needs a new schedule before re-enabling."""

    code = "task_schedule_retired"

    def __init__(self, definition_id: str) -> None:
        super().__init__(
            f"task {definition_id} cannot be resumed because its one-shot schedule "
            "has already retired"
        )
        self.definition_id = str(definition_id)


def require_task_resumable(
    definition_id: str,
    *,
    metadata: Any,
    session_id: Any,
    schedule_type: Any = None,
    retired_at: Any = None,
) -> None:
    if str(schedule_type or "") == "at" and retired_at:
        raise TaskScheduleRetired(definition_id)
    blocked = task_resume_block(metadata, session_id)
    if blocked is not None:
        raise TaskResumeBlocked(definition_id, blocked["owner_session_id"])


def clear_task_resume_blocks_for_available_owner(
    conn: Any,
    owner_session_id: str,
) -> int:
    """Clear stale orphan markers when a refused teardown leaves the owner live."""

    sid = str(owner_session_id or "").strip()
    if not sid:
        return 0
    owner_is_live = conn.execute(
        select(literal(1))
        .select_from(agent_sessions)
        .where(agent_sessions.c.id == sid, agent_sessions.c.status != "archived")
        .limit(1)
    ).first()
    if owner_is_live is None:
        return 0

    rows = (
        conn.execute(
            select(
                run_definitions.c.id,
                definition_binding_column(run_definitions.c.session_id).label("session_id"),
                run_definitions.c.metadata_json,
            )
            .where(run_definitions.c.definition_type == "scheduled")
            .where(run_definitions.c.deleted_at.is_(None))
        )
        .mappings()
        .all()
    )
    cleared = 0
    now = _utc_now_iso()
    for row in rows:
        metadata = _json_loads(row["metadata_json"], {})
        if definition_owner_session_id(metadata) != sid:
            continue
        blocked = task_resume_block(metadata, row["session_id"])
        if blocked is None or blocked["owner_session_id"] != sid:
            continue
        metadata = dict(metadata)
        metadata.pop(ORPHANED_TASK_OWNER_METADATA_KEY, None)
        result = conn.execute(
            update(run_definitions)
            .where(run_definitions.c.id == row["id"])
            .where(run_definitions.c.deleted_at.is_(None))
            .where(run_definitions.c.metadata_json == row["metadata_json"])
            .values(metadata_json=_json_dumps(metadata), updated_at=now)
        )
        cleared += int(result.rowcount or 0)
    return cleared


@dataclass(frozen=True)
class DefinitionWriteExpectation:
    """The definition state a FULL-ROW payload was derived from.

    ``upsert_scheduled_task`` / ``upsert_watch`` write EVERY column of
    ``run_definitions``, from a payload a caller built out of a read that happened
    somewhere else entirely -- ``vibe task update`` reads the definition, resolves
    Agents and Sessions, prompts for nothing, and only then writes the whole row
    back. Between that read and this write, ``reclaim_bound_definitions`` (``/new``
    or the archive dialog) can pause or soft-delete the very same row and stamp its
    ``session_settings_snapshot`` on it. A write keyed on ``id`` alone then RESTORES
    the pre-teardown ``session_id`` / ``enabled`` / ``deleted_at`` / metadata: the
    reclaim's compare-and-set succeeded, the counters and the teardown ledger told
    the user "1 task paused", and the row is enabled again and pointing at a session
    that no longer exists.

    So the write must re-assert the state it was decided from -- the same idiom the
    session writers use (``storage.agent_session_rows.unchanged_text``), applied to
    a payload whose read is one layer up instead of one statement up.

    THE PREDICATE SET IS THE STATE TEARDOWN OWNS, and nothing else:

    * ``session_id`` -- the binding the payload's fields were resolved against.
    * ``enabled`` -- the pause half of a ``pause``-mode reclaim.
    * ``deleted_at`` -- the soft-delete half of a ``delete``-mode reclaim, and the
      one that lets a full-row write RESURRECT a removed task, since no in-memory
      definition even carries the column (it is always written back as ``NULL``).
    * the reclaim snapshot's ``captured_at`` -- the third reclaim shape: for an
      ALREADY-paused definition the reclaim changes neither ``enabled`` nor
      ``deleted_at``, it only refreshes ``session_settings_snapshot``. That
      snapshot is what a later ``create_once`` rebind reads to carry the old
      workdir / agent / model forward, so restoring the pre-teardown metadata sends
      the task back on the wrong route (D3) with every other guard satisfied.
    * the Agent binding revision -- rename/archive stamps this dedicated marker
      whenever it rewrites either the direct Agent or the reclaim snapshot. It
      catches stale pre-rewrite payloads without treating ordinary internal
      rebinds or run-result stamps as conflicts.

    DELIBERATELY NOT ``updated_at``, and not the whole row. A row-version guard
    would refuse every benign concurrent write -- a run result landing while the
    user renames a task -- and turn a working edit into an error. What is guarded is
    the lifecycle and binding state a teardown decides, which is exactly what a
    stale full-row payload must not be allowed to undo.
    """

    session_id: Optional[str] = None
    enabled: bool = True
    deleted_at: Optional[str] = None
    #: ``session_settings_snapshot.captured_at`` as read, ``None``/"" when the
    #: definition carried no reclaim snapshot.
    snapshot_captured_at: Optional[str] = None
    agent_binding_revision: Optional[str] = None
    paused_after_consumption: Optional[str] = None
    bot_pause: Optional[str] = None
    bot_cron_resumed: Optional[str] = None

    def preserve_bot_state(self, metadata: dict) -> None:
        """An edit may replace the payload, not grant or revoke a removal pause."""
        for key, value in ((BOT_PAUSE, self.bot_pause), (BOT_CRON_RESUMED, self.bot_cron_resumed)):
            if value is None:
                metadata.pop(key, None)
            else:
                metadata[key] = value

    @classmethod
    def from_read(
        cls,
        *,
        session_id: Any = None,
        enabled: Any = True,
        deleted_at: Any = None,
        metadata: Any = None,
    ) -> "DefinitionWriteExpectation":
        """Build the expectation from the definition row/dataclass just read."""

        return cls(
            session_id=str(session_id) if session_id else None,
            enabled=bool(enabled),
            deleted_at=str(deleted_at) if deleted_at else None,
            snapshot_captured_at=reclaim_snapshot_marker(metadata),
            agent_binding_revision=definition_agent_binding_revision(metadata),
            bot_pause=metadata.get(BOT_PAUSE) if isinstance(metadata, dict) else None,
            bot_cron_resumed=metadata.get(BOT_CRON_RESUMED) if isinstance(metadata, dict) else None,
            paused_after_consumption=(metadata.get(TASK_PAUSED_AFTER_CONSUMPTION) if isinstance(metadata, dict) else None),
        )


def reclaim_snapshot_marker(metadata: Any) -> Optional[str]:
    """``session_settings_snapshot.captured_at`` from definition metadata, if any.

    Never raises: the marker is JSON on rows that predate it, so anything
    unparseable reads as "this definition carries no snapshot", which is what the
    SQL side of the guard also computes for a malformed blob.
    """

    if not isinstance(metadata, dict):
        return None
    snapshot = metadata.get(SESSION_SETTINGS_SNAPSHOT_KEY)
    if not isinstance(snapshot, dict):
        return None
    captured_at = snapshot.get("captured_at")
    return str(captured_at) if captured_at else None


def definition_agent_binding_revision(metadata: Any) -> Optional[str]:
    """Rename/archive revision carried by definition metadata, if present."""

    if not isinstance(metadata, dict):
        return None
    revision = metadata.get(DEFINITION_AGENT_BINDING_REVISION_KEY)
    return str(revision) if revision else None


#: ``captured_at`` of the reclaim snapshot, read in SQL. Guarded by ``json_valid``
#: because ``metadata_json`` is user-visible text on legacy rows: a bare
#: ``json_extract`` over a malformed blob raises, which would turn "this row has no
#: snapshot" into a failed write.
_RECLAIM_SNAPSHOT_MARKER_SQL = case(
    (
        func.json_valid(run_definitions.c.metadata_json) == 1,
        func.json_extract(
            run_definitions.c.metadata_json,
            f"$.{SESSION_SETTINGS_SNAPSHOT_KEY}.captured_at",
        ),
    ),
    else_=None,
)

_AGENT_BINDING_REVISION_SQL = case(
    (
        func.json_valid(run_definitions.c.metadata_json) == 1,
        func.json_extract(
            run_definitions.c.metadata_json,
            f"$.{DEFINITION_AGENT_BINDING_REVISION_KEY}",
        ),
    ),
    else_=None,
)


def definition_state_unchanged(expect: DefinitionWriteExpectation) -> list[Any]:
    """Predicates re-asserting the state a full-row payload was derived from.

    Shares ``unchanged_text`` with the session writers rather than restating its
    NULL handling: these are nullable TEXT columns and a bare ``col == value`` over
    a NULL evaluates to NULL, not false, so without ``COALESCE`` the guard stops
    guarding exactly the rows most likely to be raced on (an unbound definition, a
    row with no snapshot). Compare the effective binding so a per-run row with
    obsolete binding columns can still be edited. ``enabled`` is ``NOT NULL
    INTEGER`` and needs none.
    """

    return [
        unchanged_text(definition_binding_column(run_definitions.c.session_id), expect.session_id),
        unchanged_text(
            case((func.json_valid(run_definitions.c.metadata_json) == 1,
                  func.json_extract(run_definitions.c.metadata_json, f"$.{TASK_PAUSED_AFTER_CONSUMPTION}"))),
            expect.paused_after_consumption,
        ),
        unchanged_text(
            case((func.json_valid(run_definitions.c.metadata_json) == 1,
                  func.json_extract(run_definitions.c.metadata_json, f"$.{BOT_PAUSE}"))),
            expect.bot_pause,
        ),
        unchanged_text(
            case((func.json_valid(run_definitions.c.metadata_json) == 1,
                  func.json_extract(run_definitions.c.metadata_json, f"$.{BOT_CRON_RESUMED}"))),
            expect.bot_cron_resumed,
        ),
        run_definitions.c.enabled == (1 if expect.enabled else 0),
        unchanged_text(run_definitions.c.deleted_at, expect.deleted_at),
        unchanged_text(_RECLAIM_SNAPSHOT_MARKER_SQL, expect.snapshot_captured_at),
        unchanged_text(_AGENT_BINDING_REVISION_SQL, expect.agent_binding_revision),
    ]


def definition_binding_authority_unchanged(
    expect: DefinitionWriteExpectation,
) -> list[Any]:
    """Predicates proving a definition still grants the same delivery authority.

    Unlike a full-row write, an outbox-only enqueue does not own the definition's
    enabled switch. It still must refuse deletion, rebinding, reclaim snapshot
    replacement, and Agent rename/archive so an old fire cannot start a turn under
    authority the definition no longer grants.
    """

    return [
        unchanged_text(definition_binding_column(run_definitions.c.session_id), expect.session_id),
        unchanged_text(run_definitions.c.deleted_at, expect.deleted_at),
        unchanged_text(_RECLAIM_SNAPSHOT_MARKER_SQL, expect.snapshot_captured_at),
        unchanged_text(_AGENT_BINDING_REVISION_SQL, expect.agent_binding_revision),
    ]


def task_schedule_owner_unchanged(
    generation: dict[str, str], run_id: str
) -> list[Any]:
    """Predicates proving a result still owns the consumed one-shot row."""

    marker_path = f"$.{TASK_SCHEDULE_CONSUMED_METADATA_KEY}"
    exact_owner_run = (
        select(agent_runs.c.id)
        .where(agent_runs.c.id == run_id)
        .where(agent_runs.c.definition_id == run_definitions.c.id)
        .where(agent_runs.c.source_kind == "scheduler")
        .where(func.json_valid(agent_runs.c.metadata_json) == 1)
        .where(func.json_type(agent_runs.c.metadata_json, marker_path) == "object")
        .where(
            func.json_extract(agent_runs.c.metadata_json, f"{marker_path}.run_at")
            == generation["run_at"]
        )
        .where(
            func.json_extract(agent_runs.c.metadata_json, f"{marker_path}.timezone")
            == generation["timezone"]
        )
        .where(
            func.json_extract(agent_runs.c.metadata_json, f"{marker_path}.updated_at")
            == generation["updated_at"]
        )
        .where(
            func.json_extract(agent_runs.c.metadata_json, f"{marker_path}.job_id")
            == generation["job_id"]
        )
        .where(
            func.json_extract(agent_runs.c.metadata_json, f"{marker_path}.retired_at")
            == generation["retired_at"]
        )
        .exists()
    )
    return [
        run_definitions.c.definition_type == "scheduled",
        run_definitions.c.schedule_type == "at",
        run_definitions.c.enabled == 0,
        unchanged_text(run_definitions.c.run_at, generation["run_at"]),
        unchanged_text(run_definitions.c.timezone, generation["timezone"]),
        unchanged_text(run_definitions.c.retired_at, generation["retired_at"]),
        run_definitions.c.retirement_reason == TASK_RETIREMENT_SCHEDULE_CONSUMED,
        run_definitions.c.last_run_id == run_id,
        exact_owner_run,
    ]


def task_schedule_generation_matches_definition() -> list[Any]:
    """SQL predicates accepting only a complete owner marker for this row."""

    marker_path = f"$.{TASK_SCHEDULE_CONSUMED_METADATA_KEY}"
    return [
        func.json_type(agent_runs.c.metadata_json, marker_path) == "object",
        func.json_extract(agent_runs.c.metadata_json, f"{marker_path}.run_at")
        == run_definitions.c.run_at,
        func.json_extract(agent_runs.c.metadata_json, f"{marker_path}.timezone")
        == run_definitions.c.timezone,
        func.json_extract(agent_runs.c.metadata_json, f"{marker_path}.retired_at")
        == run_definitions.c.retired_at,
        func.trim(
            func.coalesce(
                func.json_extract(
                    agent_runs.c.metadata_json, f"{marker_path}.updated_at"
                ),
                "",
            )
        )
        != "",
        func.trim(
            func.coalesce(
                func.json_extract(
                    agent_runs.c.metadata_json, f"{marker_path}.job_id"
                ),
                "",
            )
        )
        != "",
    ]


@contextmanager
def _sqlite_read_snapshot(conn: Any):
    """Pin one SQLite WAL read snapshot across multiple SELECTs on ``conn``.

    Python's ``sqlite3`` driver leaves plain ``SELECT`` statements in autocommit
    mode under its default ``isolation_level``, so separate reads on the same
    connection can observe different committed states. Issuing a deferred
    ``BEGIN`` and closing it with ``ROLLBACK`` directly on the DBAPI connection
    holds one consistent read snapshot without taking a write lock or tripping
    ``CensusConnection``'s write-transaction accounting.
    """

    raw = getattr(conn.connection, "driver_connection", None)
    if raw is None or getattr(raw, "in_transaction", False):
        yield
        return
    raw.execute("BEGIN")
    try:
        yield
    finally:
        if getattr(raw, "in_transaction", False):
            raw.execute("ROLLBACK")


def _in_flight_definition_ids(conn: Any) -> Optional[tuple[str, ...]]:
    """Return all definition IDs holding a live non-runtime Run, or ``None`` if oversized.

    Scans only the small live-run set via ``ix_agent_runs_status_created`` /
    ``ix_background_runs_status`` once per read instead of firing a correlated
    ``EXISTS`` subquery per ``run_definitions`` row. Returns ``None`` when the
    live set exceeds ``_MAX_BOUND_PARAMS`` so callers fall back to the
    correlated ``EXISTS`` predicate without overflowing SQLite bound parameters.
    """

    rows = conn.execute(
        select(agent_runs.c.definition_id)
        .distinct()
        .where(agent_runs.c.definition_id.is_not(None))
        .where(
            or_(
                agent_runs.c.run_type.is_(None),
                agent_runs.c.run_type != _WATCH_RUNTIME_RUN_TYPE,
            )
        )
        .where(
            agent_runs.c.status.in_(
                [*_status_query_values("queued"), *_status_query_values("running")]
            )
        )
        .limit(_MAX_BOUND_PARAMS + 1)
    ).scalars().all()
    if len(rows) > _MAX_BOUND_PARAMS:
        return None
    return tuple(rows)


def _live_in_flight_definitions(
    conn: Any, definition_type: str
) -> Optional[list[tuple[str, int, Any]]]:
    """Return ``(id, enabled, retired_at)`` for live definitions of ``definition_type`` in flight.

    First fetches the tiny active-run ``definition_id`` set from ``agent_runs``,
    then resolves those exact IDs by primary key on ``run_definitions`` (filtering
    ``definition_type`` and ``deleted_at`` in Python so SQLite never abandons the
    primary key for ``ix_run_definitions_live``). Returns ``None`` only when the
    live-run set exceeds ``_MAX_BOUND_PARAMS``.
    """

    raw_ids = _in_flight_definition_ids(conn)
    if raw_ids is None:
        return None
    if not raw_ids:
        return []
    rows = conn.execute(
        select(
            run_definitions.c.id,
            run_definitions.c.definition_type,
            run_definitions.c.deleted_at,
            run_definitions.c.enabled,
            run_definitions.c.retired_at,
        ).where(run_definitions.c.id.in_(raw_ids))
    ).all()
    return [
        (row[0], int(row[3] or 0), row[4])
        for row in rows
        if row[1] == definition_type and row[2] is None
    ]


def _in_flight_definition_id_set(conn: Any, definition_ids: Iterable[str]) -> set[str]:
    """Return the subset of ``definition_ids`` with a live non-runtime Run."""

    in_flight = _in_flight_definition_ids(conn)
    if in_flight is not None:
        return set(in_flight)
    found: set[str] = set()
    active_statuses = [*_status_query_values("queued"), *_status_query_values("running")]
    for batch in _id_batches(definition_ids):
        rows = conn.execute(
            select(agent_runs.c.definition_id)
            .distinct()
            .where(agent_runs.c.definition_id.in_(batch))
            .where(
                or_(
                    agent_runs.c.run_type.is_(None),
                    agent_runs.c.run_type != _WATCH_RUNTIME_RUN_TYPE,
                )
            )
            .where(agent_runs.c.status.in_(active_statuses))
        ).scalars()
        found.update(rows)
    return found


def _derive_definition_lifecycle_state(
    definition_type: str,
    *,
    in_flight: bool,
    enabled: bool,
    retired_at: Any,
    schedule_type: Any = None,
    deleted_at: Any = None,
) -> str:
    """Derive ``definition_lifecycle_expression`` for one fetched row."""

    if deleted_at is not None:
        return "removed"
    if in_flight:
        return "running"
    if definition_type == "watch":
        ended = (not enabled) and (retired_at is not None)
    else:
        ended = (schedule_type == "at") and (retired_at is not None)
    if ended:
        return "finished"
    return "waiting" if enabled else "paused"


def definition_lifecycle_expression(
    definition_type: str,
    *,
    in_flight_ids: Optional[Sequence[str]] = None,
):
    """The single declaration of a task/watch lifecycle state, as SQL.

    The row select and the filter counts both read this expression, so a row can
    never land in a bucket its own chip did not count. That is why it is SQL and
    not Python: counts are a ``GROUP BY`` over the whole table while rows are one
    page of it, and a Python twin of this rule would have to be kept in step by
    hand — the same shape of drift ``_RunProjection`` exists to prevent.

    Branch order is the priority: an execution in flight outranks everything,
    then a definition that can never fire again, then the switch. ``finished``
    has to outrank ``waiting`` because ``enabled`` is not a promise of a future
    fire — re-enabling a one-shot that already fired flips the switch back on
    without giving it anything left to do, and reading the switch first parked
    such a row in the default Active view forever.

    Both ``ended`` branches read ``retired_at``, the fact written by whoever
    ends the definition. A history column or a deadline whose clock passed can
    look like retirement, but neither proves that the schedule was consumed.

    When ``in_flight_ids`` is pre-fetched from the small live-run set, the
    in-flight branch uses a direct primary-key membership test (or ``FALSE``
    when empty) instead of a per-row correlated ``EXISTS`` subquery.
    """

    if in_flight_ids is None:
        in_flight = (
            select(agent_runs.c.id)
            .where(agent_runs.c.definition_id == run_definitions.c.id)
            .where(
                or_(
                    agent_runs.c.run_type.is_(None),
                    agent_runs.c.run_type != _WATCH_RUNTIME_RUN_TYPE,
                )
            )
            .where(agent_runs.c.status.in_([*_status_query_values("queued"), *_status_query_values("running")]))
            .exists()
        )
    elif in_flight_ids:
        in_flight = run_definitions.c.id.in_(in_flight_ids)
    else:
        in_flight = literal(False)
    if definition_type == "watch":
        # Retirement is persisted only by the supervisor branch that switches
        # the watch off. Legacy rows have no marker and therefore read paused:
        # their history cannot prove whether the old writer retired them or a
        # user paused them after a cycle.
        ended = and_(
            run_definitions.c.enabled == 0,
            run_definitions.c.retired_at.is_not(None),
        )
    else:
        # A cron task cannot retire itself, so a disabled one without this marker
        # is paused. For a one-shot, the scheduler stamps the marker either in the
        # same transaction that queues its Run or from a real APScheduler misfire
        # event. A manual early run writes only history and cannot consume the
        # future schedule; wall-clock passage alone proves no outcome at all.
        ended = and_(
            run_definitions.c.schedule_type == "at",
            run_definitions.c.retired_at.is_not(None),
        )
    return case(
        (in_flight, "running"),
        (ended, "finished"),
        (run_definitions.c.enabled != 0, "waiting"),
        else_="paused",
    )


def _definition_status_predicate(
    definition_type: str,
    status: str,
    *,
    in_flight_ids: Sequence[str],
    include_removed: bool = False,
) -> Any:
    """Index-friendly SQL predicate equivalent to ``lifecycle IN states``.

    Expanding the ``CASE`` expression lets SQLite use ``ix_run_definitions_live``
    (for ``waiting``/``active``), ``sqlite_autoindex_run_definitions_1`` (for
    ``running`` and the in-flight arm of ``active``), and
    ``ix_definitions_armed_kind`` (for ``paused`` watches) instead of scanning
    every non-deleted definition row.
    """

    in_flight = run_definitions.c.id.in_(in_flight_ids) if in_flight_ids else literal(False)
    not_in_flight = (
        run_definitions.c.id.not_in(in_flight_ids) if in_flight_ids else literal(True)
    )
    if status == "running":
        return in_flight
    base_live = [run_definitions.c.definition_type == definition_type]
    if not include_removed:
        base_live.append(run_definitions.c.deleted_at.is_(None))
    if definition_type == "watch":
        if status == "waiting":
            return and_(run_definitions.c.enabled > 0, not_in_flight)
        if status == "paused":
            return and_(
                run_definitions.c.enabled == 0,
                run_definitions.c.retired_at.is_(None),
                not_in_flight,
            )
        if status == "finished":
            return and_(
                run_definitions.c.enabled == 0,
                run_definitions.c.retired_at.is_not(None),
                not_in_flight,
            )
        if status == "active":
            if not in_flight_ids:
                return run_definitions.c.enabled > 0
            if len(in_flight_ids) <= 32:
                return or_(
                    and_(*base_live, run_definitions.c.enabled > 0),
                    *(and_(*base_live, run_definitions.c.id == rid) for rid in in_flight_ids),
                )
            return or_(
                and_(*base_live, run_definitions.c.enabled > 0),
                and_(*base_live, in_flight),
            )
    else:
        not_ended = or_(
            run_definitions.c.schedule_type.is_distinct_from("at"),
            run_definitions.c.retired_at.is_(None),
        )
        ended = and_(
            run_definitions.c.schedule_type == "at",
            run_definitions.c.retired_at.is_not(None),
        )
        if status == "waiting":
            return and_(run_definitions.c.enabled > 0, not_ended, not_in_flight)
        if status == "paused":
            return and_(run_definitions.c.enabled == 0, not_ended, not_in_flight)
        if status == "finished":
            return and_(ended, not_in_flight)
        if status == "active":
            if not in_flight_ids:
                return and_(run_definitions.c.enabled > 0, not_ended)
            if len(in_flight_ids) <= 32:
                return or_(
                    and_(*base_live, run_definitions.c.enabled > 0, not_ended),
                    *(and_(*base_live, run_definitions.c.id == rid) for rid in in_flight_ids),
                )
            return or_(
                and_(*base_live, run_definitions.c.enabled > 0, not_ended),
                and_(*base_live, in_flight),
            )
    raise ValueError("status must be one of: " + ", ".join(DEFINITION_STATUS_FILTERS))


def _successful_finished_definition_expression(
    definition_type: str,
    lifecycle: Any,
    *,
    in_flight_ids: Optional[Sequence[str]] = None,
    include_removed: bool = False,
):
    """Successful one-shot history hidden by the compact CLI lists.

    This predicate is deliberately anchored to the canonical lifecycle
    expression first. A queued execution therefore keeps a disabled definition
    visible as ``running`` instead of letting historical completion fields hide
    live work.
    """

    no_error = func.trim(func.coalesce(run_definitions.c.last_error, "")) == ""
    if definition_type == "watch":
        successful_one_shot = and_(
            run_definitions.c.mode == "once",
            run_definitions.c.last_finished_at.is_not(None),
            or_(
                run_definitions.c.last_exit_code.is_(None),
                run_definitions.c.last_exit_code == 0,
                # A quiet cycle is a successful one: the waiter ran, decided there
                # was nothing to report, and retired the ``once`` watch on purpose.
                run_definitions.c.last_exit_code == NO_EVENT_EXIT_CODE,
            ),
            no_error,
        )
    else:
        consumed_run_status = (
            select(agent_runs.c.status)
            .where(agent_runs.c.id == run_definitions.c.last_run_id)
            .where(agent_runs.c.definition_id == run_definitions.c.id)
            .where(agent_runs.c.source_kind == "scheduler")
            .where(func.json_valid(agent_runs.c.metadata_json) == 1)
            .where(*task_schedule_generation_matches_definition())
            .limit(1)
            .scalar_subquery()
        )
        successful_one_shot = and_(
            run_definitions.c.schedule_type == "at",
            run_definitions.c.retired_at.is_not(None),
            run_definitions.c.retirement_reason
            == TASK_RETIREMENT_SCHEDULE_CONSUMED,
            run_definitions.c.last_run_id.is_not(None),
            func.coalesce(
                consumed_run_status.in_(_status_query_values("succeeded")),
                False,
            ),
        )
    is_finished = (
        _definition_status_predicate(
            definition_type,
            "finished",
            in_flight_ids=in_flight_ids,
            include_removed=include_removed,
        )
        if in_flight_ids is not None
        else (lifecycle == "finished")
    )
    return and_(is_finished, successful_one_shot)


# One completed cycle's worth of state: when the row last ran, how that ending
# went, and what it caught.
DEFINITION_RETIREMENT_COLUMNS = (
    "retired_at",
    "retirement_reason",
    "last_finished_at",
    "last_exit_code",
    "last_error",
)
DEFINITION_CYCLE_COLUMNS = (
    "retired_at",
    "retirement_reason",
    "last_started_at",
    "last_finished_at",
    "last_event_at",
    "last_exit_code",
    "last_error",
)


def definition_resume_clear_columns(
    definition_type: Optional[str], mode: Optional[str]
) -> tuple[str, ...]:
    """Which lifecycle fields switching this definition back on clears.

    Retirement is state, not history: every resumed watch clears the finish,
    exit, and error that described its previous retirement. A one-shot also
    clears its prior start/event history because it begins a distinct cycle.

    A ``forever`` watch keeps continuous history: "last fired 2h ago" is
    precisely what its row exists to show, and a pause does not make it untrue.
    Scheduled tasks keep all history because a fired one-shot has no future fire
    to protect, and a cron task still needs to report its last run.

    Lives here, next to the single UPDATE, because two doorways must agree on
    it: the Harness UI writes through ``set_definition_enabled`` while the CLI
    and supervisor write through ``core/watches.py``.

    Anything a resume must NOT rewrite therefore cannot be one of these columns.
    ``core.watches.DELIVERY_ACK_METADATA_KEY`` is the case in point: a waiter's
    proof that its last report reached the user has to outlive the cycle history
    that this clears.
    """

    if definition_type != "watch":
        return ()
    return DEFINITION_RETIREMENT_COLUMNS if mode == "forever" else DEFINITION_CYCLE_COLUMNS


def _row_lifecycle_state(row: Any) -> Optional[str]:
    """The state the query resolved for this row, if the query selected it.

    Every harness read path goes through ``_definitions_query`` and so carries
    the column. Importers and other direct ``select(run_definitions)`` readers do
    not, and get ``None`` — an absent state, which the UI renders as unknown
    rather than as a wrong one.
    """

    try:
        return row["lifecycle_state"]
    except (KeyError, IndexError):
        return None


def _removed_at_field(row: Any) -> dict[str, Any]:
    """``removed_at`` for a removed definition; nothing for a live one.

    Only by-id reads admit removed rows, so list and Workbench payloads keep
    their shape.
    """

    return {"removed_at": row["deleted_at"]} if row["deleted_at"] else {}


def _definition_timed_out(metadata: Any) -> Optional[bool]:
    """Whether the scheduler stopped this definition's last fire, or ``None`` if unknown.

    Anything other than a real boolean reads as unknown: an absent key is a row from
    before the fact was recorded, and a corrupted one must not be trusted to overrule
    the exit code either way.
    """

    if not isinstance(metadata, dict):
        return None
    value = metadata.get(COMMAND_TIMED_OUT_METADATA_KEY)
    return value if isinstance(value, bool) else None


def definition_lifecycle_detail(
    *,
    lifecycle_state: Optional[str],
    definition_type: Optional[str] = None,
    last_run_at: Any = None,
    last_exit_code: Any = None,
    last_error: Any = None,
    timed_out: Optional[bool] = None,
    retirement_reason: Optional[str] = None,
    terminal_run_status: Optional[str] = None,
    terminal_run_exit_code: Any = None,
    terminal_run_timed_out: Optional[bool] = None,
) -> Optional[str]:
    """How a finished task/watch ended.

    Non-null only for ``finished``; the other three states are still in play and
    have no ending to report yet. Python rather than SQL because it has exactly
    one consumer — the row — and never a ``GROUP BY``: the filter groups by
    state, and the row alone says how the definition ended.

    ``timed_out`` is THE ANSWER for scheduled tasks when the row has one. 124 is
    the code the runner synthesizes for a limit it enforced itself, but it is also
    an exit status a command is free to return — ``timeout 5 ...`` inside a
    ``--shell`` script returns exactly that. Inferring a Task timeout from the
    code therefore mislabels rows written before the explicit fact existed. Watch
    rows retain their legacy code inference because their waiter contract owns
    that exit code; ``False`` suppresses it when the scheduler explicitly records
    that its limit was not reached.
    """

    if lifecycle_state != "finished":
        return None
    if definition_type == "scheduled":
        if retirement_reason == TASK_RETIREMENT_SCHEDULE_MISSED:
            return "missed"
        if retirement_reason != TASK_RETIREMENT_SCHEDULE_CONSUMED:
            # A legacy retirement has no owner. Prior manual history cannot prove
            # what consumed this schedule or how that terminal execution ended.
            return None
        status = normalize_run_status(terminal_run_status)
        if status == "succeeded":
            return "normal"
        if status == "canceled":
            return "canceled"
        if status != "failed":
            return None
        if terminal_run_timed_out:
            return "timeout"
        if terminal_run_timed_out is None and terminal_run_exit_code == _TIMEOUT_EXIT_CODE:
            return "timeout"
        # The owning Run's terminal status is the outcome even when a damaged or
        # legacy writer omitted its human-readable error text.
        return "error"
    if timed_out:
        return "timeout"
    if definition_type != "scheduled" and timed_out is None and last_exit_code == _TIMEOUT_EXIT_CODE:
        return "timeout"
    # 64 is a completion, not a failure: the waiter finished its cycle and decided
    # it had nothing worth an Agent turn. Reading it as an ending that "went wrong"
    # made a quiet watch — the whole point of the code — look broken in
    # ``vibe watch show/list`` and in the Harness UI.
    if last_exit_code not in (None, 0, NO_EVENT_EXIT_CODE, DONE_EXIT_CODE):
        return "error"
    # Scheduled tasks never write an exit code, so the code alone would report
    # every failed one as a normal ending; ``last_error`` is where their failure
    # lands. Same pair ``vibe/cli.py`` already reads to call a watch clean.
    if str(last_error or "").strip():
        return "error"
    return "normal"


def definition_status_total(counts: dict[str, int], status: Optional[str]) -> int:
    """How many rows a status filter selects, from the per-state counts.

    The API's ``total`` used to be ``counts[status]``, which only worked while
    every filter was also a count key. ``active`` spans two states, so the sum
    is declared here — beside the filter table it sums — instead of being
    re-derived by each caller.
    """

    states = DEFINITION_STATUS_FILTERS.get(status or "all")
    if not states:
        return int(counts.get("total", 0))
    return sum(int(counts.get(state, 0)) for state in states)


def definition_counts_from_rows(rows: Sequence[dict[str, Any]]) -> dict[str, int]:
    """Derive per-lifecycle-state counts from an already-loaded live definition list."""

    counts = {key: 0 for key in DEFINITION_STATUS_COUNTS}
    for row in rows:
        state = row.get("lifecycle_state")
        if state in counts:
            counts[state] += 1
        counts["total"] += 1
    return counts


@dataclass(frozen=True)
class _RunProjection:
    """One place ``_enrich_runs`` writes resolved, user-visible text onto a run.

    Two consumers have to agree on this list, and kept not agreeing: the
    enrichment that *fills* a projected field, and the search predicate that has
    to *find* what it filled in. Review caught the mismatch one field at a time
    — first the definition name, then the session label — because the list only
    existed as parallel code in two functions, so each fix closed one field and
    left the next one open.

    It exists once now. ``_enrich_runs`` and ``_run_search_predicates`` both
    read it, so a projection added here is searchable by construction rather
    than by remembering, and one added *without* coming through here fails
    ``test_every_projected_label_is_searchable`` instead of costing a review
    round.
    """

    source: str
    """Which batch resolver fills it. Sites sharing a source resolve together in
    one query — that is what keeps a page at a fixed number of round trips
    however many sites there are."""

    payload_key: Optional[str]
    """Where the resolved summary lands. ``None`` merges it into the run row
    itself; a key nests it under that name, and nests ``None`` when the run has
    nothing to resolve there."""

    id_field: str
    id_column: Any
    """The run column naming the row to resolve — payload name and SQL column,
    which differ for the legacy key below."""

    key_fields: tuple[str, ...] = ()
    key_columns: tuple[str, ...] = ()
    """Scope-key fallbacks in precedence order, consulted only when ``id_field``
    resolves to nothing. Column names rather than columns: ``session_key`` is
    stored as ``legacy_session_key``."""


_RUN_PROJECTIONS: tuple[_RunProjection, ...] = (
    _RunProjection(
        source="session",
        payload_key=None,
        id_field="session_id",
        id_column="session_id",
        key_fields=("session_key", "deliver_key"),
        key_columns=("legacy_session_key", "deliver_key"),
    ),
    _RunProjection(
        source="session",
        payload_key="callback_session",
        id_field="callback_session_id",
        id_column="callback_session_id",
    ),
    # The run's 来源. Its payload field reads a *derived* id (agent-sourced runs
    # only) while its SQL column is the raw ``source_actor`` — the projection's
    # two-name design exists for exactly this.
    _RunProjection(
        source="session",
        payload_key="source_session",
        id_field="source_session_id",
        id_column="source_actor",
    ),
    _RunProjection(
        source="definition",
        payload_key=None,
        id_field="definition_id",
        id_column="definition_id",
    ),
)
_TERMINAL_STATUS_PRIORITY = {
    "succeeded": 0,
    "canceled": 1,
    "failed": 2,
}
# The closed set of terminal run statuses. Shared so guarded writers and reconcile
# paths cannot drift apart (this file previously spelled the set inline).
TERMINAL_RUN_STATUSES = frozenset(_TERMINAL_STATUS_PRIORITY)
DEFERRED_TERMINAL_METADATA_KEY = "deferred_terminal_metadata"
TURN_PARTICIPANT_RUN_IDS_METADATA_KEY = "turn_participant_run_ids"


def _parse_iso_instant(value: Any) -> Optional[datetime]:
    """Parse a stored ISO timestamp, or ``None`` if it is absent/unusable.

    Callers deciding whether a row is stale must treat ``None`` as "not old enough".
    A row we cannot date is a row we must not sweep.
    """

    text = str(value or "").strip()
    if not text:
        return None
    try:
        instant = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if instant.tzinfo is None:
        instant = instant.replace(tzinfo=timezone.utc)
    return instant


@dataclass(frozen=True)
class SweptRun:
    """One run the staleness sweep terminalized, plus who it belonged to.

    The identity fields are the sweep's report, not its repair: an honest DB row is
    not enough if the session stays undispatchable, but the in-memory wedge is
    released from the recorded lock owner (``ScheduledTaskService.
    _release_leaked_session_locks``) rather than reconstructed from these fields —
    a lock key is per-conversation, so freeing it from a swept run's identity could
    free one a different live execution still holds. These fields exist so the
    caller can log, notify, and test what was swept.
    """

    run_id: str
    status: str
    interrupt_reason: str
    run_type: Optional[str] = None
    task_id: Optional[str] = None
    session_id: Optional[str] = None
    session_key: Optional[str] = None


#: ``metadata.last_skip_reason`` values written by the drain when it defers a queued
#: run. The sweep requires this recorded evidence rather than re-deriving readiness, so
#: a run deferred for a reason that still represents progress is never swept.
#:
#: Only ``transport_unavailable`` makes a row sweepable. ``session_busy`` is recorded
#: precisely so it can OVERWRITE a stale ``transport_unavailable``: without it, a run
#: that was once blocked on a dead transport and is now merely queued behind its own
#: session's active turn would still look sweepable. Capacity skips are deliberately
#: not recorded — the drain ``break``s at capacity without examining the remaining
#: rows, and an unstamped row is never swept, which is the safe direction.
SKIP_REASON_TRANSPORT_UNAVAILABLE = "transport_unavailable"
SKIP_REASON_SESSION_BUSY = "session_busy"

#: ``metadata.interrupt_reason`` values the sweep writes. Kept beside the sweep so
#: the query and the reason cannot drift.
SWEEP_REASON_ORPHANED = "orphaned"
SWEEP_REASON_TRANSPORT_UNAVAILABLE = "transport_unavailable"
SWEEP_REASON_QUEUE_HOLD_EXPIRED = "queue_hold_expired"

#: Where a command run records WHAT IT RAN, inside the run's own ``metadata``.
#: Entry: ``{"shell": str | None, "argv": list[str], "cron": str | None}``. Read by
#: ``core.scheduled_tasks.command_snapshot_of_run`` and by the Workbench run detail.
COMMAND_SNAPSHOT_METADATA_KEY = "command"

#: Where a command run records the ISOLATED SUPERVISOR it spawned, so a service that
#: dies without unwinding can still find and kill the orphan on the next start.
#: Entry: the ``core.process_isolation.serialize_process_identity`` payload. Distinct
#: from the ``pid`` column, which holds the SERVICE pid and gates startup recovery.
COMMAND_WORKER_METADATA_KEY = "command_worker"

#: How many starts have tried and failed to kill that supervisor, inside the same
#: payload. Entry: a positive ``int``, absent until a teardown comes back unconfirmed.
#: It is what keeps "retry the orphan next start" from holding a run ``running``
#: forever when the process genuinely never exits.
COMMAND_WORKER_REAP_ATTEMPTS_KEY = "reap_attempts"

#: Whether the SCHEDULER stopped the DEFINITION's last command fire, on the definition's
#: own ``metadata``. Entry: ``True``/``False``, written by every command stamp and
#: absent on every row that predates it -- see ``definition_lifecycle_detail``, which
#: needs those three states apart.
COMMAND_TIMED_OUT_METADATA_KEY = "last_command_timed_out"

#: The terminal Run status most recently projected onto a scheduled definition.
#: This reuses the Run ledger's existing status vocabulary; it lets read surfaces
#: distinguish a user-canceled fire from an arbitrary ``last_error`` without parsing
#: localized diagnostic text.
TASK_LAST_RESULT_STATUS_METADATA_KEY = "last_result_status"


def command_snapshot_from_definition_row(row: Any) -> Optional[dict[str, Any]]:
    """The command and cron cadence a scheduled definition row would run.

    ``None`` for anything that is not a command *task*: a message task has both
    columns NULL, and a watch fills them with its WAITER command, which is not the
    work a watch run performs.
    """

    if str(row["definition_type"] or "") != "scheduled":
        return None
    shell_command = row["shell_command"] or None
    argv = _json_loads(row["command_json"], None)
    argv = [str(part) for part in argv] if isinstance(argv, (list, tuple)) else []
    if not shell_command and not argv:
        return None
    return {
        "shell": str(shell_command) if shell_command else None,
        "argv": argv,
        "cron": row["cron"] if row["schedule_type"] == "cron" else None,
    }


def normalize_run_status(status: Any) -> str:
    return RUN_STATUS_ALIASES.get(str(status or "").strip(), str(status or "").strip() or "queued")


def _stronger_terminal_status(current: Any, incoming: Any) -> str:
    current_status = normalize_run_status(current)
    incoming_status = normalize_run_status(incoming)
    if _TERMINAL_STATUS_PRIORITY.get(current_status, -1) >= _TERMINAL_STATUS_PRIORITY.get(
        incoming_status,
        -1,
    ):
        return current_status
    return incoming_status


#: When a run SETTLED, as one expression shared by every read that orders a
#: definition's history by it — the health window and the last-success seek.
#:
#: ``COALESCE`` rather than bare ``completed_at``: master does not treat terminal and
#: ``completed_at IS NOT NULL`` as the same condition (``list_pending_callbacks`` tests
#: them separately), and ordering must not silently reorder a row on the day one
#: terminal writer stops stamping it.
#:
#: ONE OBJECT, not two spellings, for the reason ``INTERRUPT_REASON_SQL`` is also
#: shared by name: this is the second key of ``ix_agent_runs_definition_settled``
#: (migration ``20260728_0039``), and a retyped copy that drifts is one the planner
#: silently stops matching while the results stay correct.
_SETTLED_AT = func.coalesce(agent_runs.c.completed_at, agent_runs.c.created_at)


def _run_metadata_object():
    raw = agent_runs.c.metadata_json
    valid = case((func.json_valid(raw), raw), else_="{}")
    return case((func.json_type(valid) == "object", raw), else_="{}")


def _set_run_metadata(document, fields: dict[str, Any]):
    """Shallow dict.update on the current row, including explicit JSON nulls."""
    args = []
    for key, value in fields.items():
        args.extend(("$." + _json_dumps(key), func.json(_json_dumps(value))))
    return func.json_set(document, *args) if args else document


def _status_query_values(status: str) -> list[str]:
    normalized = normalize_run_status(status)
    values = [raw for raw, public in RUN_STATUS_ALIASES.items() if public == normalized]
    return values or [normalized]


_UNSTARTED_DELIVERY_STATES = tuple(
    state for state, policy in DELIVERY_STATE_MATRIX.items() if policy.ordering != "terminal"
)
_SKIP_SAMPLE_SIZE = 4  # At each end of a potentially indefinite hold.
_CRON_BLOCKER_BUSY_MS = 20


def _cron_tick_time(due_at: Optional[str], created_at: str) -> str:
    from storage.harness_delivery import due_time

    instant = _parse_iso_instant(due_at) or due_time({}, created_at)
    return instant.astimezone(timezone.utc).isoformat()


def _reserve_cron_writer(conn, definition_id: str, due_at: Optional[str], created_at: str) -> bool:
    # Retry only a failed BEGIN IMMEDIATE. No definition read, skip, enqueue
    # or possibly committed transaction may run a second time.
    raw = conn.connection.dbapi_connection
    if raw.in_transaction:
        reserve_write_lock(conn)
        return True
    for delay in (*SQLITE_WRITE_RETRY_DELAYS, None):
        try:
            reserve_write_lock(conn)
            return True
        except Exception as exc:
            if not _is_sqlite_busy(exc) or conn.closed or conn.invalidated or raw.in_transaction:
                raise
        if delay is None:
            break
        time.sleep(delay)
    logger.error("Missed cron firing: writer busy for definition_id=%s due_at=%s",
                 definition_id, _cron_tick_time(due_at, created_at))
    return False


def _read_cron_blocker(conn, statement):
    # Already holding the writer. Bound busy waits on both reads, not on the
    # subsequent skip or enqueue. Never give the pool a shortened timeout.
    previous = int(conn.exec_driver_sql("PRAGMA busy_timeout").scalar_one())
    try:
        if previous > _CRON_BLOCKER_BUSY_MS:
            conn.exec_driver_sql(f"PRAGMA busy_timeout = {_CRON_BLOCKER_BUSY_MS}")
        try:
            return conn.execute(statement).first()
        except Exception:
            # Some SQLite errors implicitly roll back the transaction. Never
            # retry under a new snapshot or without the original writer.
            if conn.invalidated or not conn.connection.dbapi_connection.in_transaction:
                raise
        time.sleep(0.005)
        return conn.execute(statement).first()
    finally:
        if previous > _CRON_BLOCKER_BUSY_MS and not conn.invalidated:
            try:
                conn.exec_driver_sql(f"PRAGMA busy_timeout = {previous}")
            except Exception:
                conn.invalidate()
                raise


def _skip_unstarted_cron(conn, definition, values, due_at: Optional[str], resting_sessions: Collection[str] = ()) -> bool:
    """The writer serializes automatic Agent ticks with Turn acceptance and rebinding."""
    r, d = agent_runs.c, message_deliveries.c
    unaccepted = select(d.id).where(d.id == r.delivery_id, d.state.in_(_UNSTARTED_DELIVERY_STATES)).exists()
    statement = select(r.id, r.metadata_json).where(
        r.definition_id == values["definition_id"], literal_column("+agent_runs.source_kind") == "scheduler",
        literal_column("+agent_runs.run_type") == "scheduled",
        func.unlikely(r.status.in_(_status_query_values("queued") + _status_query_values("running"))),
        # A Turn that only waits for its engine has begun nothing either.
        or_(r.delivery_id.is_(None), unaccepted, *([r.session_id.in_(resting_sessions)] if resting_sessions else [])),
    ).limit(1)
    try:
        blocker = _read_cron_blocker(conn, statement)
    except Exception:
        logger.error("Missed cron firing: blocker read failed for definition_id=%s due_at=%s",
                     values["definition_id"], _cron_tick_time(due_at, values["created_at"]))
        return True
    if blocker is None:
        return False
    metadata = _json_loads(blocker.metadata_json, {})
    if not isinstance(metadata, dict):
        return True
    tick = {"due_at": _cron_tick_time(due_at, values["created_at"]), "cron": definition["cron"],
            "timezone": definition["timezone"], "generation": definition["updated_at"]}
    history = metadata.get("quota_skipped_ticks")
    samples = history.get("samples") if isinstance(history, dict) else None
    if not (isinstance(samples, list) and isinstance(history.get("count"), int)
            and all(isinstance(item, dict) and isinstance(item.get("due_at"), str) for item in samples)):
        history = {"count": 0, "samples": []}
        samples = history["samples"]
    # Cron submissions advance in due order within a generation. The tail
    # also fences a retry whose original sample has rolled out of the middle.
    if samples and samples[-1].get("generation") == tick["generation"] and samples[-1]["due_at"] >= tick["due_at"]:
        return True
    if tick in samples:
        return True
    samples.append(tick)
    if len(samples) > 2 * _SKIP_SAMPLE_SIZE:
        samples = samples[:_SKIP_SAMPLE_SIZE] + samples[-_SKIP_SAMPLE_SIZE:]
    metadata["quota_skipped_ticks"] = {
        "count": history["count"] + 1, "samples": samples,
        "first_due_at": samples[0]["due_at"], "last_due_at": tick["due_at"],
    }
    if due_at:
        task_clock.record_fire(conn, definition, values["definition_id"], tick["due_at"], metadata, blocked=True)
    conn.execute(update(agent_runs).where(r.id == blocker.id).values(metadata_json=_json_dumps(metadata)))
    return True


def _like_contains_pattern(value: str) -> str:
    """A contains-match pattern that tolerates whatever whitespace the row shows.

    Rows do not display stored text verbatim: a run title is the message's first
    non-empty line with whitespace runs collapsed, and HTML collapses the rest
    anyway. So the phrase a user reads — and types, or pastes — can differ from
    the column by exactly its spacing, and a literal LIKE finds nothing.

    Each whitespace run in the term becomes a wildcard, which makes the search
    match what is on screen. A single-token term is unchanged.
    """
    def escape(part: str) -> str:
        return (
            part.replace(_LIKE_ESCAPE, _LIKE_ESCAPE + _LIKE_ESCAPE)
            .replace("%", _LIKE_ESCAPE + "%")
            .replace("_", _LIKE_ESCAPE + "_")
        )

    parts = value.split() or [value]
    return "%" + "%".join(escape(part) for part in parts) + "%"


# Unary + disqualifies SQLite's type and chronological index alternatives:
# seek (definition_id, status), then rank only unsettled candidates. These
# comparisons are all text-to-text, independent of column affinity.
_UNSETTLED_TYPE = literal_column("+agent_runs.run_type")
_UNSETTLED_ORDER = (literal_column("+agent_runs.created_at"), literal_column("+agent_runs.id"))


class SQLiteBackgroundTaskStore(_BackgroundDefinitionsMixin, _BackgroundFailureNoticeMixin):
    def __init__(
        self, db_path: Optional[Path] = None, *, include_private_metadata: bool = True, read_only: bool = False,
        track_changes: bool = True, present_harness_agents: bool = False, job_reader=None,
    ):
        self._job_reader = job_reader
        self._idle_scheduled: dict[str, tuple[str | None, datetime]] = {}
        self._present_harness_agents = present_harness_agents
        self._include_private_metadata = include_private_metadata
        self.db_path = db_path or paths.get_sqlite_state_path()
        if not read_only:
            guard_source_checkout_default_state_migration(self.db_path)
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            if db_path is None:
                from storage.importer import ensure_sqlite_state, resolve_primary_platform_from_config

                ensure_sqlite_state(primary_platform=resolve_primary_platform_from_config(paths.get_state_dir()))
            if not background_store_current(self.db_path):
                if not background_tables_ready(self.db_path):
                    initialize_background_tables(self.db_path)
                ensure_background_indexes(self.db_path)
        self._owns_engine = is_migration_lock_held_by_current_thread(self.db_path)
        self.engine = (
            create_sqlite_engine(self.db_path, read_only=read_only, synchronous_full=not read_only)
            if self._owns_engine
            else get_cached_sqlite_engine(self.db_path, read_only=read_only)
        )
        try:
            self._probe = SqliteInvalidationProbe(self.engine) if track_changes else None
        except BaseException:
            if self._owns_engine:
                self.engine.dispose()
            raise

    def close(self) -> None:
        if self._probe is not None:
            self._probe.close()
        if self._owns_engine:
            self.engine.dispose()

    def track_definition_changes(self) -> None:
        """Only definition mirrors can ignore unrelated local commits; Run stores cannot."""
        if self._probe is not None:
            self._probe.track_definitions(self.engine)

    def maybe_reload(self) -> bool:
        return self._probe is None or self._probe.has_external_write()

    def resident_changed(self, kind: str, baseline: list[tuple] | None) -> bool:
        keys = self._probe.changed_keys() if self._probe is not None else None
        if keys is not None and not keys:
            return False
        # Unknown or incomplete publications cannot prove equality.
        if baseline is None:
            return True
        # An unknown writer may have changed just an unindexed field. When the
        # trigger-maintained ``definition_revisions`` counter is available and
        # unchanged for ``kind``, no resident row changed and we skip the full
        # scan in one 4 KiB page read; otherwise compare ordered resident rows
        # exactly, stopping at the first difference.
        from storage.background_definitions import ResidentRows, read_definition_revision

        stmt = self._definitions_query(kind, include_retired=False, columns=(run_definitions,)).order_by(
            run_definitions.c.created_at, run_definitions.c.id
        )
        if keys is not None:
            # Only exact local PK writes since this mirror's last observation.
            # Even a receipt may belong to another mirror; compare the complete
            # ordered post-images, including disappearance and type changes.
            ident = run_definitions.c.keys().index("id")
            expected_rows = [row for row in baseline if row[ident] in keys]
            stmt = select(run_definitions).where(
                run_definitions.c.id.in_(keys), literal_column("+run_definitions.definition_type") == kind,
                run_definitions.c.deleted_at.is_(None), run_definitions.c.retired_at.is_(None),
            ).order_by(run_definitions.c.created_at, run_definitions.c.id)
        else:
            expected_rows = baseline
        try:
            with track_read_op("definition_compare"), self.engine.connect() as conn, _sqlite_read_snapshot(conn):
                baseline_rev = baseline.revision if isinstance(baseline, ResidentRows) else None
                current_rev: int | None = None
                if keys is None and baseline_rev is not None:
                    current_rev = read_definition_revision(conn, kind)
                    if current_rev is not None and current_rev == baseline_rev:
                        count_logical("definition_compare", compares=1, matches=1, mismatches=0)
                        return False
                with conn.execute(stmt) as result:
                    changed = any(result.fetchone() != row for row in expected_rows) or result.fetchone() is not None
                if not changed and keys is None and isinstance(baseline, ResidentRows):
                    # Only a full resident comparison proves no sibling row changed
                    # in this snapshot. Never advance the shared kind revision after
                    # a partial key check, or an unseen external edit to another
                    # key that entered before this snapshot would be masked (#7121).
                    if current_rev is None:
                        current_rev = read_definition_revision(conn, kind)
                    if current_rev is not None:
                        baseline.revision = current_rev
            count_logical("definition_compare", compares=1, matches=int(not changed), mismatches=int(changed))
            return changed
        except Exception:
            # The probe has advanced. Let load() retry and own HFR-277 repair.
            return True

    def get_definition_record(self, definition_type: str, definition_id: str) -> Optional[dict[str, Any]]:
        """One definition and, for a consumed Task, its exact owning Run.

        Historical misses in the runtime mirrors use this bounded primary-key
        read, including on the controller loop. No lifecycle, health, session or
        runtime enrichment runs here. Public responses use the enriched readers.
        """
        decode = {"scheduled": self._scheduled_task_from_row, "watch": self._watch_from_row}[definition_type]
        stmt = select(run_definitions)
        if definition_type == "scheduled":
            # Preserve the core getter's terminal fields without a history scan
            # or a second read: the consuming Run is named by its primary key.
            stmt = stmt.add_columns(
                agent_runs.c.completed_at.label("consumed_completed_at"),
                agent_runs.c.exit_code.label("consumed_exit_code"),
                agent_runs.c.error.label("consumed_error"),
            ).select_from(run_definitions.outerjoin(agent_runs, and_(
                agent_runs.c.id == run_definitions.c.last_run_id,
                agent_runs.c.definition_id == run_definitions.c.id,
                agent_runs.c.source_kind == "scheduler",
                func.json_valid(agent_runs.c.metadata_json) == 1,
                *task_schedule_generation_matches_definition(),
            )))
        stmt = (
            stmt.where(run_definitions.c.id == definition_id)
            .where(run_definitions.c.definition_type == definition_type)
            .where(run_definitions.c.deleted_at.is_(None))
        )
        with self.engine.connect() as conn:
            row = conn.execute(stmt).mappings().first()
            if row is None:
                return None
            record = decode(row)
            if definition_type == "scheduled" and record["retirement_reason"] == TASK_RETIREMENT_SCHEDULE_CONSUMED:
                record.update(
                    last_run_at=row["consumed_completed_at"],
                    last_exit_code=row["consumed_exit_code"],
                    last_error=row["consumed_error"],
                )
            return record

    def existing_live_watch_ids(self, watch_ids: Iterable[str]) -> set[str]:
        """Check only runtime keys, including retired but not deleted watches."""
        ids = list(watch_ids)
        found: set[str] = set()
        # Larger IN lists can tip analyzed databases into a table scan.
        batch_size = 64
        with self.engine.connect() as conn, _sqlite_read_snapshot(conn):
            for start in range(0, len(ids), batch_size):
                # Keep the type index from competing with the primary key.
                stmt = (
                    select(run_definitions.c.id)
                    .where(run_definitions.c.id.in_(ids[start:start + batch_size]))
                    .where(literal_column("+run_definitions.definition_type") == "watch")
                    .where(run_definitions.c.deleted_at.is_(None))
                )
                found.update(conn.execute(stmt).scalars().all())
        return found

    def resident_definition(self, row: Any, converter: Callable[[Any], dict[str, Any]]) -> dict[str, Any]:
        item = converter(row)
        if not self._include_private_metadata:
            from storage.message_deliveries import public_message_metadata

            meta = item.get("metadata")
            item["metadata"] = public_message_metadata(meta) if meta else {}
        return item

    def _list_definitions(
        self,
        definition_type: str,
        *,
        converter: Callable[[Any], dict[str, Any]],
        include_retired: bool = True,
        enrich: bool = True,
        resident_rows: list[tuple] | None = None,
    ) -> list[dict[str, Any]]:
        # Keep the primary resident/live SELECT first without correlated
        # subqueries so SQLite scans ``ix_run_definitions_resident`` in index
        # order when ``include_retired=False``; for ``include_retired=True``
        # ``ix_run_definitions_live`` is not ordered by ``(created_at, id)``,
        # so sorting in Python avoids copying tens of megabytes of wide rows
        # into a SQLite temp B-tree.
        stmt = self._definitions_query(
            definition_type,
            include_retired=include_retired,
            columns=(run_definitions,),
        )
        if not include_retired:
            stmt = stmt.order_by(run_definitions.c.created_at, run_definitions.c.id)
        with self.engine.connect() as conn, _sqlite_read_snapshot(conn):
            raw_rows = list(conn.execute(stmt).mappings())
            if resident_rows is not None:
                from storage.background_definitions import ResidentRows, read_definition_revision

                resident_rows.extend(tuple(row.values()) for row in raw_rows)
                if isinstance(resident_rows, ResidentRows):
                    resident_rows.revision = read_definition_revision(conn, definition_type)
            if not raw_rows:
                return []
            if not enrich:
                rows = [self.resident_definition(row, converter) for row in raw_rows]
                if include_retired:
                    rows.sort(key=lambda item: (item.get("created_at") or "", item.get("id") or ""))
                return rows
            in_flight_set = _in_flight_definition_id_set(
                conn, (row["id"] for row in raw_rows)
            )
            rows = []
            for row in raw_rows:
                item = converter(row)
                item["lifecycle_state"] = _derive_definition_lifecycle_state(
                    definition_type,
                    in_flight=item["id"] in in_flight_set,
                    enabled=bool(row["enabled"]),
                    retired_at=row["retired_at"],
                    schedule_type=row["schedule_type"],
                    deleted_at=row["deleted_at"],
                )
                rows.append(item)
            if include_retired:
                rows.sort(key=lambda item: (item.get("created_at") or "", item.get("id") or ""))
            return self._enrich_definitions(rows, conn, definition_type=definition_type)

    def _list_definitions_page(
        self,
        definition_type: str,
        *,
        activity: Any,
        converter: Callable[[Any], dict[str, Any]],
        status: Optional[str] = None,
        query: Optional[str] = None,
        session_id: Optional[str] = None,
        page_request: PageRequest | None,
        newest_first: bool = True,
        include_successful_finished: bool = True,
        enabled_first: bool = False,
    ) -> PageResult[dict[str, Any]]:
        if status and status != "all" and not DEFINITION_STATUS_FILTERS.get(status):
            raise ValueError("status must be one of: " + ", ".join(DEFINITION_STATUS_FILTERS))
        with self.engine.connect() as conn, _sqlite_read_snapshot(conn):
            # Resolve live in-flight IDs lazily: queries whose WHERE clause does
            # not depend on lifecycle (such as default/unfiltered pages or the
            # enabled partition of ``watch``) only evaluate ``lifecycle_state``
            # for the <= (limit + 1) winning rows inside the outer PK join, so
            # they need no upfront ``agent_runs`` query at all.
            live_in_flight_loaded = False
            in_flight_ids: Optional[tuple[str, ...]] = None
            disabled_in_flight_ids: Optional[tuple[str, ...]] = None

            def _ensure_live_in_flight() -> tuple[Optional[tuple[str, ...]], Optional[tuple[str, ...]]]:
                nonlocal live_in_flight_loaded, in_flight_ids, disabled_in_flight_ids
                if not live_in_flight_loaded:
                    live_in_flight = _live_in_flight_definitions(conn, definition_type)
                    if live_in_flight is not None:
                        in_flight_ids = tuple(row[0] for row in live_in_flight)
                        disabled_in_flight_ids = tuple(
                            row[0] for row in live_in_flight if row[1] == 0
                        )
                    live_in_flight_loaded = True
                return in_flight_ids, disabled_in_flight_ids

            def _filter_params(
                *,
                partition_status: Optional[str],
                partition_include_successful_finished: bool,
                force_live_ids: Optional[Sequence[str]] = None,
            ) -> tuple[Optional[str], Optional[Sequence[str]], Optional[Sequence[str]], Optional[Sequence[str]]]:
                if force_live_ids is not None:
                    cur_in_flight, _ = _ensure_live_in_flight()
                    return None, cur_in_flight, cur_in_flight, force_live_ids
                needs_lifecycle_filter = bool(
                    (partition_status and partition_status != "all")
                    or not partition_include_successful_finished
                )
                if not needs_lifecycle_filter:
                    return partition_status, None, None, None
                cur_in_flight, cur_disabled = _ensure_live_in_flight()
                if partition_status == "running" and cur_in_flight is not None:
                    return None, cur_in_flight, cur_in_flight, cur_in_flight
                if partition_status == "active" and cur_in_flight is not None:
                    active_ids = (
                        cur_disabled if definition_type == "watch" else cur_in_flight
                    )
                    return "active", cur_in_flight, active_ids, None
                return partition_status, cur_in_flight, cur_in_flight, None

            if status == "running":
                cur_in_flight, _ = _ensure_live_in_flight()
                if cur_in_flight == ():
                    return page_result_from_limit_plus_one([], page_request)

            if page_request is None:
                cur_in_flight, _ = _ensure_live_in_flight()
                eff_status, q_in_flight, q_status_in_flight, q_match_ids = _filter_params(
                    partition_status=status,
                    partition_include_successful_finished=include_successful_finished,
                )
                stmt = self._definitions_query(
                    definition_type,
                    status=eff_status,
                    query=query,
                    session_id=session_id,
                    include_successful_finished=include_successful_finished,
                    in_flight_ids=cur_in_flight if q_in_flight is None else q_in_flight,
                    status_in_flight_ids=q_status_in_flight,
                    match_live_ids=q_match_ids,
                )
                if enabled_first:
                    enabled_rank = case((run_definitions.c.enabled != 0, 0), else_=1)
                    stmt = stmt.order_by(enabled_rank, activity.desc(), run_definitions.c.id.desc())
                elif newest_first:
                    stmt = stmt.order_by(activity.desc(), run_definitions.c.id.desc())
                else:
                    stmt = stmt.order_by(activity, run_definitions.c.id)
                rows = [converter(row) for row in conn.execute(stmt).mappings()]
                self._enrich_definitions(rows, conn, definition_type=definition_type)
                return page_result_from_limit_plus_one(rows, None)

            offset = page_request.offset
            needed = page_request.limit + 1

            def _fetch_page_slice(
                *,
                partition_status: Optional[str] = status,
                partition_include_successful_finished: bool = include_successful_finished,
                force_live_ids: Optional[Sequence[str]] = None,
                extra_where: Sequence[Any] = (),
                order_by: Sequence[Any],
                slice_offset: int,
                slice_limit: int,
            ) -> list[dict[str, Any]]:
                eff_status, q_in_flight, q_status_in_flight, q_match_ids = _filter_params(
                    partition_status=partition_status,
                    partition_include_successful_finished=partition_include_successful_finished,
                    force_live_ids=force_live_ids,
                )
                # Inner subquery sorts only ``id`` in the temp B-tree before
                # applying OFFSET/LIMIT so wide text/JSON columns never enter
                # the sorter; outer PK join fetches full rows and evaluates
                # ``lifecycle_state`` only for the <= (limit + 1) winners in one
                # statement.
                id_stmt = self._definitions_query(
                    definition_type,
                    status=eff_status,
                    query=query,
                    session_id=session_id,
                    include_successful_finished=partition_include_successful_finished,
                    columns=(run_definitions.c.id,),
                    in_flight_ids=q_in_flight,
                    status_in_flight_ids=q_status_in_flight,
                    match_live_ids=q_match_ids,
                )
                for predicate in extra_where:
                    id_stmt = id_stmt.where(predicate)
                page_ids_subq = (
                    id_stmt.order_by(*order_by)
                    .offset(slice_offset)
                    .limit(slice_limit)
                    .subquery("page_ids")
                )
                lifecycle = definition_lifecycle_expression(
                    definition_type, in_flight_ids=q_in_flight
                )
                fetch_stmt = (
                    select(run_definitions, lifecycle.label("lifecycle_state"))
                    .select_from(
                        page_ids_subq.join(
                            run_definitions,
                            run_definitions.c.id == page_ids_subq.c.id,
                        )
                    )
                    .order_by(*order_by)
                )
                return [converter(row) for row in conn.execute(fetch_stmt).mappings()]

            def _count_partition(
                *,
                partition_status: Optional[str] = status,
                partition_include_successful_finished: bool = include_successful_finished,
                extra_where: Sequence[Any] = (),
            ) -> int:
                eff_status, q_in_flight, q_status_in_flight, q_match_ids = _filter_params(
                    partition_status=partition_status,
                    partition_include_successful_finished=partition_include_successful_finished,
                )
                count_stmt = self._definitions_query(
                    definition_type,
                    status=eff_status,
                    query=query,
                    session_id=session_id,
                    include_successful_finished=partition_include_successful_finished,
                    columns=(func.count(),),
                    in_flight_ids=q_in_flight,
                    status_in_flight_ids=q_status_in_flight,
                    match_live_ids=q_match_ids,
                )
                for predicate in extra_where:
                    count_stmt = count_stmt.where(predicate)
                return int(conn.execute(count_stmt).scalar() or 0)

            # Enabled rows lead, each group newest activity first, so the rows an
            # Agent most likely means sit on page 1. Both keys are stored columns:
            # lifecycle is derived and can change when the clock crosses run_at
            # between page requests. Splitting into enabled (>0) then disabled (==0)
            # lets page 1..N stay inside the tiny enabled index slice without
            # scanning retired history until the enabled partition is exhausted.
            if enabled_first and status != "running":
                desc_order = (activity.desc(), run_definitions.c.id.desc())
                if status == "paused" or (
                    definition_type == "watch" and status == "finished"
                ):
                    rows = _fetch_page_slice(
                        extra_where=(run_definitions.c.enabled == 0,),
                        order_by=desc_order,
                        slice_offset=offset,
                        slice_limit=needed,
                    )
                else:
                    # For watches, enabled>0 rows are never paused or finished, so
                    # status="active" and include_successful_finished=False simplify
                    # directly to the indexed enabled>0 slice without touching agent_runs.
                    enabled_status = (
                        None
                        if (definition_type == "watch" and status == "active")
                        else status
                    )
                    enabled_include_succ = (
                        True
                        if definition_type == "watch"
                        else include_successful_finished
                    )
                    rows_enabled = _fetch_page_slice(
                        partition_status=enabled_status,
                        partition_include_successful_finished=enabled_include_succ,
                        extra_where=(run_definitions.c.enabled > 0,),
                        order_by=desc_order,
                        slice_offset=offset,
                        slice_limit=needed,
                    )
                    if len(rows_enabled) == needed or status == "waiting":
                        rows = rows_enabled
                    else:
                        # Disabled rows can never be "waiting", so under status="active"
                        # only in-flight ("running") disabled rows qualify.
                        disabled_status = "running" if status == "active" else status
                        disabled_match_ids: Optional[tuple[str, ...]] = None
                        if disabled_status == "running":
                            _, cur_disabled = _ensure_live_in_flight()
                            if cur_disabled is not None:
                                disabled_match_ids = cur_disabled
                        if disabled_match_ids == ():
                            rows = rows_enabled
                        elif rows_enabled:
                            rows_disabled = _fetch_page_slice(
                                partition_status=disabled_status,
                                force_live_ids=disabled_match_ids,
                                extra_where=(
                                    ()
                                    if disabled_match_ids is not None
                                    else (run_definitions.c.enabled == 0,)
                                ),
                                order_by=desc_order,
                                slice_offset=0,
                                slice_limit=needed - len(rows_enabled),
                            )
                            rows = rows_enabled + rows_disabled
                        else:
                            enabled_count = (
                                0
                                if offset == 0
                                else _count_partition(
                                    partition_status=enabled_status,
                                    partition_include_successful_finished=enabled_include_succ,
                                    extra_where=(run_definitions.c.enabled > 0,),
                                )
                            )
                            rows = _fetch_page_slice(
                                partition_status=disabled_status,
                                force_live_ids=disabled_match_ids,
                                extra_where=(
                                    ()
                                    if disabled_match_ids is not None
                                    else (run_definitions.c.enabled == 0,)
                                ),
                                order_by=desc_order,
                                slice_offset=max(0, offset - enabled_count),
                                slice_limit=needed,
                            )
            else:
                if enabled_first:
                    enabled_rank = case((run_definitions.c.enabled != 0, 0), else_=1)
                    order_by = (enabled_rank, activity.desc(), run_definitions.c.id.desc())
                elif newest_first:
                    order_by = (activity.desc(), run_definitions.c.id.desc())
                else:
                    order_by = (activity, run_definitions.c.id)
                rows = _fetch_page_slice(
                    order_by=order_by,
                    slice_offset=offset,
                    slice_limit=needed,
                )

            if not rows:
                return page_result_from_limit_plus_one([], page_request)
            self._enrich_definitions(rows, conn, definition_type=definition_type)
        return page_result_from_limit_plus_one(rows, page_request)

    def enqueue_task_escalation_without_definition_write(
        self,
        definition_id: str,
        *,
        expect: DefinitionWriteExpectation,
        expected_session_key: str,
        run_payload: dict[str, Any],
        expected_uncanceled_run_id: str,
    ) -> bool:
        """Atomically enqueue a non-owner failure escalation, never its definition.

        A manual or legacy Run of a retired one-shot owns its Run history and this
        outbox decision, but owns no definition projection. The write lock makes the
        authority check and enqueue one decision while allowing a concurrent schedule
        replacement to survive byte-for-byte.
        """

        parent_run_id = str(expected_uncanceled_run_id or "").strip()
        if not parent_run_id:
            return False

        def write(conn: Any) -> bool:
            run_values = self._run_values(run_payload)
            reserve_write_lock(conn)
            parent = conn.execute(
                select(agent_runs.c.status, agent_runs.c.cancel_requested)
                .where(agent_runs.c.id == parent_run_id)
                .limit(1)
            ).mappings().first()
            if parent is None or bool(parent["cancel_requested"]) or normalize_run_status(
                parent["status"]
            ) == "canceled":
                return False
            definition = conn.execute(
                select(run_definitions.c.agent_name)
                .where(run_definitions.c.id == definition_id)
                .where(run_definitions.c.definition_type == "scheduled")
                .where(
                    unchanged_text(
                        definition_binding_column(run_definitions.c.legacy_session_key),
                        expected_session_key,
                    )
                )
                .where(*definition_binding_authority_unchanged(expect))
                .limit(1)
            ).mappings().first()
            if definition is None:
                return False
            _pin_run_to_definition_agent(
                conn,
                run_values,
                agent_name=definition["agent_name"],
            )
            pinned_agent_id = str(run_values.get("agent_id") or "").strip()
            current_agent_name = str(definition["agent_name"] or "").strip()
            if current_agent_name and not pinned_agent_id:
                return False
            if pinned_agent_id:
                try:
                    identity = _require_agent_reference_identity(
                        conn,
                        expected_agent_id=pinned_agent_id,
                    )
                except ValueError:
                    return False
                if current_agent_name and identity["name"] != current_agent_name:
                    return False
                run_values["agent_id"] = identity["id"]
                run_values["agent_name"] = identity["name"]
            enqueue_run_in_connection(conn, run_values)
            return True

        return _retry_run_update_write(self.engine, write)

    @staticmethod
    def admit_callback_run(conn, payload):
        """Insert once in the caller's registry writer, never requeue an existing Run."""
        values = SQLiteBackgroundTaskStore._run_values(payload)
        prior = conn.execute(select(agent_runs.c.session_id, agent_runs.c.source_actor).where(
            agent_runs.c.id == values['id'])).first()
        if prior is not None:
            if tuple(prior) != (values['session_id'], values['source_actor']):
                raise ValueError('callback_run_conflict')
            return
        enqueue_run_in_connection(conn, values)

    def enqueue_run(
        self,
        payload: dict[str, Any],
        *,
        expected_enabled_agent_id: Optional[str] = None,
        expected_reference_agent_id: Optional[str] = None,
        if_absent: bool = False,
    ) -> int | None:
        from storage.agent_messages import enqueue_message_run

        values = self._run_values(payload)
        with run_update_event_transaction(self.engine) as conn:
            if if_absent or expected_enabled_agent_id is not None or expected_reference_agent_id is not None:
                reserve_write_lock(conn)
            if if_absent and conn.execute(
                select(agent_runs.c.id).where(agent_runs.c.id == values["id"])
            ).scalar_one_or_none() is not None:
                # A caller-fixed identity is insert-only. The ordinary enqueue helper
                # upserts, which would reset a concurrently started/completed Run to queued.
                return
            if expected_enabled_agent_id is not None:
                _require_enabled_agent_identity(
                    conn,
                    agent_name=values.get("agent_name"),
                    expected_agent_id=expected_enabled_agent_id,
                )
            elif expected_reference_agent_id is not None:
                identity = _require_agent_reference_identity(
                    conn,
                    expected_agent_id=expected_reference_agent_id,
                )
                values["agent_id"] = identity["id"]
                values["agent_name"] = identity["name"]
                values["agent_backend"] = identity["backend"]
            if values['source_kind'] == 'agent' and values.get('source_actor') and values['run_type'] == 'agent_run':
                reserve_write_lock(conn)  # First: so the times of letters stand in the order of their numbers.
                return enqueue_message_run(conn, values, admitted_at=_utc_now_iso())
            return enqueue_message_run(conn, values)

    def enqueue_callback_run(
        self,
        payload: dict[str, Any],
        *,
        parent_run_id: str,
        source_actor: str,
    ) -> Optional[str]:
        """Find-or-enqueue a callback child and arm its live parent atomically."""

        values = self._run_values(payload)
        now = str(values.get("updated_at") or _utc_now_iso())
        with run_update_event_transaction(self.engine) as conn:
            if not try_reserve_write_lock(conn, busy_only=True):
                raise CallbackWriterBusy
            parent = conn.execute(
                select(agent_runs.c.status, agent_runs.c.cancel_requested, agent_runs.c.id, agent_runs.c.source_kind,
                       agent_runs.c.source_actor, agent_runs.c.session_id, agent_runs.c.metadata_json)
                .where(agent_runs.c.id == parent_run_id)
                .limit(1)
            ).mappings().first()
            if parent is None:
                raise ValueError(f"callback parent Run not found: {parent_run_id}")
            from storage.quota_callers import superseded_return

            if superseded_return(conn, parent):
                return None
            terminal_turn_id = str(values.get("callback_terminal_turn_id") or "").strip()
            callback_session_id = str(values.get("session_id") or "").strip()
            callback_run_id = None
            if terminal_turn_id and callback_session_id:
                callback_run_id = conn.execute(
                    select(agent_runs.c.id)
                    .where(agent_runs.c.run_type == "agent_run")
                    .where(agent_runs.c.source_kind == "callback")
                    .where(agent_runs.c.callback_terminal_turn_id == terminal_turn_id)
                    .where(agent_runs.c.session_id == callback_session_id)
                    .order_by(agent_runs.c.created_at, agent_runs.c.id)
                    .limit(1)
                ).scalar_one_or_none()
            if callback_run_id is None:
                callback_run_id = conn.execute(
                    select(agent_runs.c.id)
                    .where(agent_runs.c.run_type == "agent_run")
                    .where(agent_runs.c.source_kind == "callback")
                    .where(agent_runs.c.parent_run_id == parent_run_id)
                    .where(agent_runs.c.source_actor == source_actor)
                    .order_by(agent_runs.c.created_at, agent_runs.c.id)
                    .limit(1)
                ).scalar_one_or_none()
            parent_status = normalize_run_status(parent["status"])
            parent_refuses_new_child = bool(parent["cancel_requested"]) and (
                parent_status != "canceled"
            )
            if callback_run_id is None and parent_refuses_new_child:
                return None
            if callback_run_id is None:
                enqueue_run_in_connection(conn, values)
                callback_run_id = str(values["id"])
            parent_update = conn.execute(
                update(agent_runs)
                .where(agent_runs.c.id == parent_run_id)
                .values(
                    callback_status="sent",
                    callback_error=None,
                    callback_run_id=callback_run_id,
                    callback_completed_at=now,
                    updated_at=now,
                )
            )
            if not parent_update.rowcount:
                raise ValueError(f"callback parent Run not found: {parent_run_id}")
            _defer_run_ids_updated_from_connection(conn, [parent_run_id])
        return str(callback_run_id)

    def resolve_cron_run(self, run_id, facts):
        # A skipped tick may have extended through_utc since claim. Patch only the count.
        r = agent_runs.c
        patch = {name: facts[name] for name in ('notice', 'first_due', 'latest_due', 'missed_count')}
        with self.engine.begin() as conn:
            conn.execute(update(agent_runs).where(r.id == run_id, r.status.in_(_status_query_values('running'))).values(
                metadata_json=func.json_patch(r.metadata_json, _json_dumps({task_clock.CLOCK_KEY: patch})),
            ))

    def record_cron_miss(self, payload, miss):
        with run_update_event_transaction(self.engine) as conn:
            reserve_write_lock(conn)
            if not conn.scalar(select(agent_runs.c.id).where(agent_runs.c.id == miss['id'])):
                self._record_command_miss(conn, self._run_values(payload), miss)

    def _record_command_miss(self, conn, values, miss):
        """A terminal failure, its incident and any report share one writer."""
        metadata = _json_loads(values["metadata_json"], {})
        metadata.pop("held_for_restart", None)
        metadata[task_clock.CLOCK_KEY] = miss['facts']
        run_id = miss['id']
        metadata[TASK_FAILURE_OWNER_KEY] = snapshot_task_failure_owner(
            metadata, values["session_id"], values["session_policy"], run_id,
        )
        report = miss.get("report")
        if miss.get("fingerprint") and not record_command_failure(
            conn, values["definition_id"], run_id, miss["fingerprint"],
        ):
            report = None
            metadata["quiet_command_run_id"] = run_id
        if report:
            metadata["escalation_run_id"] = report["id"]
        now = values["created_at"]
        failed = dict(values, id=run_id, status="failed", completed_at=now, updated_at=now,
                      error=miss["error"], metadata_json=_json_dumps(metadata))
        _merge_owed_failure_notice(
            failed, conn=conn, run_id=run_id, run_type="scheduled", status="failed", source_kind="scheduler",
            parent_run_id=None, row_metadata_json=failed["metadata_json"], now=now,
        )
        enqueue_run_in_connection(conn, failed)
        if report:
            child = self._run_values(report)
            _pin_run_to_definition_agent(conn, child, agent_name=values["agent_name"])
            enqueue_run_in_connection(conn, child)

    @track_read_op("scheduler_enqueue")
    def enqueue_definition_run(
        self,
        payload: dict[str, Any],
        *,
        cron_due_at: Optional[str] = None,
        cron_fire: task_recovery.CronFire | None = None,
        resting_sessions: Collection[str] = (),
        paced: bool = False,
        command_miss: dict[str, Any] | None = None,
        suppress_scheduler_successor: bool = False,
        expected_run_at: Optional[str] = None,
        expected_timezone: Optional[str] = None,
        expected_updated_at: Optional[str] = None,
        expected_job_id: Optional[str] = None,
        terminal_error: Optional[str] = None,
        schedule_missed: bool = False,
        drop_definition_resource_context: bool = False,
    ) -> Optional[dict[str, Any]]:
        """Enqueue one internally consistent snapshot of a live definition."""

        if (expected_run_at is None) != (expected_timezone is None):
            raise ValueError("expected run_at and timezone must be supplied together")
        if (expected_run_at is None) != (expected_updated_at is None):
            raise ValueError(
                "expected run_at and definition updated_at must be supplied together"
            )
        if (expected_run_at is None) != (expected_job_id is None):
            raise ValueError(
                "expected run_at and scheduler job id must be supplied together"
            )
        if schedule_missed and terminal_error is None:
            raise ValueError("a missed schedule requires a terminal error")
        if terminal_error is not None and expected_run_at is None:
            raise ValueError("a terminal enqueue error requires a one-shot identity")
        values = self._run_values(payload)
        definition_id = str(values.get("definition_id") or "").strip()
        if not definition_id:
            raise ValueError("definition id is required")
        cron_due = None
        fire = None
        if (cron_fire and cron_due_at and cron_fire.clock.definition_id == definition_id
                and cron_fire.due == _cron_tick_time(cron_due_at, values["created_at"])
                and suppress_scheduler_successor and expected_run_at is None
                and values["source_kind"] == "scheduler" and values["run_type"] == "scheduled"):
            fire = cron_fire
        with run_update_event_transaction(self.engine) as conn:
            # Cron callbacks carry no one-shot identity. Recheck the current
            # definition below only after obtaining the writer, as before.
            if (suppress_scheduler_successor and expected_run_at is None
                    and values["source_kind"] == "scheduler" and values["run_type"] == "scheduled"):
                if not _reserve_cron_writer(conn, definition_id, cron_due_at, values["created_at"]):
                    return None
            else:
                reserve_write_lock(conn)
            definition = conn.execute(
                select(
                    run_definitions.c.definition_type,
                    run_definitions.c.agent_name,
                    run_definitions.c.session_policy,
                    run_definitions.c.session_id,
                    run_definitions.c.legacy_session_key,
                    run_definitions.c.post_to,
                    run_definitions.c.deliver_key,
                    run_definitions.c.prompt,
                    run_definitions.c.message,
                    run_definitions.c.message_payload_json,
                    run_definitions.c.metadata_json,
                    run_definitions.c.command_json,
                    run_definitions.c.shell_command,
                    run_definitions.c.schedule_type,
                    run_definitions.c.cron,
                    run_definitions.c.run_at,
                    run_definitions.c.timezone,
                    run_definitions.c.updated_at,
                    run_definitions.c.retired_at,
                    run_definitions.c.enabled,
                    run_definitions.c.deleted_at,
                )
                .where(run_definitions.c.id == definition_id)
                .limit(1)
            ).mappings().first()
            if (fire or paced) and (not definition or definition["deleted_at"] or not definition["enabled"]):
                return None
            if definition is not None:
                if definition["deleted_at"] is not None:
                    raise ValueError(f"definition '{definition_id}' not found")
                scheduled_one_shot = bool(
                    values.get("source_kind") == "scheduler"
                    and definition["definition_type"] == "scheduled"
                    and definition["schedule_type"] == "at"
                )
                expects_one_shot = expected_run_at is not None
                if expects_one_shot and not scheduled_one_shot:
                    # The caller is an APScheduler DateTrigger generation. If the
                    # definition now names cron (or another kind), that generation
                    # is stale and owns no enqueue at all.
                    return None
                if scheduled_one_shot and expected_run_at is None:
                    # The mirror image of the branch above: an APScheduler cron
                    # generation whose definition has since become a one-shot. It
                    # carries no schedule identity, so nothing here could retire
                    # the replacement -- enqueueing would spend a fire the new
                    # run_at has not reached and leave that one-shot still armed.
                    # A stale generation owns no enqueue, so reject rather than
                    # raise: the only caller is a scheduler callback, where an
                    # exception is swallowed by the executor and the definition
                    # keeps no record of the fire at all.
                    return None
                if (
                    scheduled_one_shot and definition["retired_at"] is not None
                ):
                    return None
                manual_retired_one_shot = bool(
                    values.get("source_kind") in {"cli", "manual"}
                    and definition["definition_type"] == "scheduled"
                    and definition["schedule_type"] == "at"
                    and definition["retired_at"] is not None
                )
                if not bool(definition["enabled"]) and not manual_retired_one_shot:
                    raise ValueError(f"definition '{definition_id}' is disabled")
                if (
                    scheduled_one_shot
                    and expected_run_at is not None
                    and (
                        definition["run_at"] != expected_run_at
                        or definition["timezone"] != expected_timezone
                        or definition["updated_at"] != expected_updated_at
                    )
                ):
                    return None
                if fire and ((definition["cron"], definition["timezone"]) != (fire.clock.cron, fire.clock.timezone)
                             or definition["retired_at"] is not None):
                    return None
                current_name = str(definition["agent_name"] or "").strip() or None
                identity = _resolve_agent_identity_by_name(conn, current_name)
                message = definition["message"] or definition["prompt"]
                metadata = _json_loads(definition["metadata_json"], {})
                if not isinstance(metadata, dict):
                    metadata = {}
                if cron_due_at and definition["schedule_type"] == "cron":
                    # A scheduler callback submitted while the Bot was away can arrive after its return.
                    # A cutoff still ahead of us came from a wrong clock and must not silence the Task.
                    resumed = _parse_iso_instant(metadata.get(BOT_CRON_RESUMED))
                    if resumed and (due := _parse_iso_instant(cron_due_at)) and due <= resumed <= datetime.now(timezone.utc):
                        return None
                if (
                    drop_definition_resource_context
                    and values.get("run_type") == "scheduled"
                    and definition["definition_type"] == "scheduled"
                ):
                    from storage.resource_access_service import RESOURCE_USER_CONTEXT_METADATA_KEY

                    metadata[TASK_FAILURE_OWNER_KEY] = snapshot_task_failure_owner(
                        metadata, definition["session_id"], definition["session_policy"], values["id"]
                    )
                    metadata.pop(RESOURCE_USER_CONTEXT_METADATA_KEY, None)
                # Internal Run provenance: a definition's free-form metadata
                # cannot claim that this enqueue owned the lifecycle transition.
                metadata.pop(TASK_SCHEDULE_CONSUMED_METADATA_KEY, None)
                metadata.pop("held_for_restart", None)
                metadata.pop(task_clock.CLOCK_KEY, None)
                metadata.pop("scheduled_recovery", None)
                metadata.pop("task_delivery_claim", None)
                metadata.pop(task_clock.SKIP_KEY, None)
                if values.get("source_kind") == "scheduler" and (payload.get("metadata") or {}).get("held_for_restart") is True:
                    metadata["held_for_restart"] = True
                # A run is an immutable record of one execution, so WHAT it executed
                # belongs on it -- the definition it came from is editable and
                # deletable, and the failure-notice drain reads long after the fire.
                # Taken here rather than trusted from the caller because this method
                # replaces the caller's metadata wholesale with the authoritative row,
                # and a snapshot a caller can forget to pass is a snapshot production
                # will be missing.
                snapshot = command_snapshot_from_definition_row(definition)
                if fire and fire.command != (snapshot is not None):
                    return None
                if paced:
                    if snapshot is not None or not (scheduled_one_shot or (fire and fire.paced)):
                        return None
                    metadata["scheduled_recovery"] = True
                    if scheduled_one_shot:
                        due = resolve_run_at(expected_run_at, expected_timezone).astimezone(timezone.utc).isoformat()
                        metadata[task_clock.CLOCK_KEY] = dict(first_due=due, latest_due=due, missed_count=1,
                                                            timezone=expected_timezone, live_due=None, notice=True)
                if snapshot is not None:
                    metadata[COMMAND_SNAPSHOT_METADATA_KEY] = snapshot
                    # Also of a Run whose command never begins: nothing else would say it then.
                    metadata["on_failure"] = command_failure_policy(metadata)
                else:
                    metadata.pop(COMMAND_SNAPSHOT_METADATA_KEY, None)
                if (cron_due_at and suppress_scheduler_successor and values["source_kind"] == "scheduler"
                        and values["run_type"] == definition["definition_type"] == "scheduled"
                        and definition["schedule_type"] == "cron"):
                    cron_due = _cron_tick_time(cron_due_at, values['created_at'])
                    if conn.scalar(select(agent_runs.c.id).where(agent_runs.c.id == values['id'])):
                        # A repeated UTC instant may belong to an older generation.
                        # Repair coverage without admitting a second Run.
                        task_clock.record_fire(conn, definition, definition_id, cron_due, {})
                        return None
                    if fire and conn.execute(task_recovery.clock_row(definition_id)).first() != fire.clock:
                        return None
                if (suppress_scheduler_successor and values["source_kind"] == "scheduler"
                        and values["run_type"] == definition["definition_type"] == "scheduled"
                        and definition["schedule_type"] == "cron" and snapshot is None):
                    metadata.pop("quota_skipped_ticks", None)
                    # This extends, rather than replaces, the scheduler guard below.
                    if _skip_unstarted_cron(conn, definition, values, cron_due_at, resting_sessions):
                        return None
                run_prompt = definition["prompt"] or message
                session_policy = definition["session_policy"]
                values.update(
                    agent_name=identity["name"] if identity else current_name,
                    agent_id=identity["id"] if identity else None,
                    agent_backend=identity["backend"] if identity else None,
                    session_policy=session_policy,
                    session_id=_definition_binding_value(session_policy, definition["session_id"]),
                    legacy_session_key=_definition_binding_value(session_policy, definition["legacy_session_key"]),
                    post_to=definition["post_to"],
                    deliver_key=definition["deliver_key"],
                    prompt=run_prompt,
                    # ``prompt`` is canonical when both fields carry the same text.
                    # Keep a distinct message snapshot for definitions that
                    # intentionally use different values.
                    message=None if message == run_prompt else message,
                    message_payload_json=definition["message_payload_json"],
                    metadata_json=_json_dumps(metadata),
                )
            if suppress_scheduler_successor:
                unstarted_stmt = (
                    select(agent_runs.c.id)
                    .where(agent_runs.c.definition_id == definition_id)
                    # Under the writer lock, seek (definition_id, status). The OR
                    # alone hides the common status key; a bare source_kind
                    # lets SQLite probe every scheduler Run instead.
                    .where(literal_column("+agent_runs.source_kind") == "scheduler")
                    .where(func.unlikely(agent_runs.c.status.in_(
                        _status_query_values("queued") + _status_query_values("running")
                    )))
                    .where(
                        or_(
                            agent_runs.c.status.in_(_status_query_values("queued")),
                            and_(
                                agent_runs.c.status.in_(_status_query_values("running")),
                                agent_runs.c.delivery_id.is_(None),
                                agent_runs.c.pid.is_(None),
                                func.json_extract(
                                    agent_runs.c.metadata_json,
                                    f"$.{COMMAND_WORKER_METADATA_KEY}",
                                ).is_(None),
                            ),
                        )
                    )
                )
                if expected_run_at is not None:
                    marker_path = f"$.{TASK_SCHEDULE_CONSUMED_METADATA_KEY}"
                    unstarted_stmt = (
                        unstarted_stmt.where(func.json_valid(agent_runs.c.metadata_json) == 1)
                        .where(func.json_type(agent_runs.c.metadata_json, marker_path) == "object")
                        .where(
                            func.json_extract(
                                agent_runs.c.metadata_json, f"{marker_path}.run_at"
                            )
                            == expected_run_at
                        )
                        .where(
                            func.json_extract(
                                agent_runs.c.metadata_json, f"{marker_path}.timezone"
                            )
                            == expected_timezone
                        )
                        .where(
                            func.json_extract(
                                agent_runs.c.metadata_json, f"{marker_path}.updated_at"
                            )
                            == expected_updated_at
                        )
                        .where(
                            func.json_extract(
                                agent_runs.c.metadata_json, f"{marker_path}.job_id"
                            )
                            == expected_job_id
                        )
                    )
                blocker = conn.execute(unstarted_stmt.limit(1)).scalar_one_or_none()
                if blocker is not None:
                    if cron_due:
                        if snapshot is not None:
                            logger.info('Cron command interval blocked definition_id=%s due=%s', definition_id, cron_due)
                        task_clock.cover_blocker(
                            conn, definition, definition_id, cron_due, blocker, command=snapshot is not None,
                        )
                    return None
            schedule_consumed = bool(
                definition is not None
                and scheduled_one_shot
                and expected_run_at is not None
            )
            if schedule_consumed:
                now = _utc_now_iso()
                retirement_values = {
                    "enabled": 0,
                    "retired_at": now,
                    "retirement_reason": (
                        TASK_RETIREMENT_SCHEDULE_MISSED
                        if schedule_missed else TASK_RETIREMENT_SCHEDULE_CONSUMED
                    ),
                    "last_run_id": values["id"],
                    "updated_at": now,
                }
                if schedule_missed:
                    # An earlier manual execution is not the result of this fire.
                    definition_metadata = _json_loads(definition["metadata_json"], {})
                    if not isinstance(definition_metadata, dict):
                        definition_metadata = {}
                    definition_metadata.pop(COMMAND_TIMED_OUT_METADATA_KEY, None)
                    definition_metadata.pop(TASK_LAST_RESULT_STATUS_METADATA_KEY, None)
                    retirement_values.update(
                        last_run_at=None, last_error=None, last_exit_code=None,
                        metadata_json=_json_dumps(definition_metadata),
                    )
                consumed = conn.execute(
                    update(run_definitions)
                    .where(run_definitions.c.id == definition_id)
                    .where(run_definitions.c.enabled != 0)
                    .where(run_definitions.c.definition_type == "scheduled")
                    .where(run_definitions.c.schedule_type == "at")
                    .where(run_definitions.c.deleted_at.is_(None))
                    .where(run_definitions.c.retired_at.is_(None))
                    .where(
                        and_(
                            run_definitions.c.run_at == expected_run_at,
                            run_definitions.c.timezone == expected_timezone,
                            run_definitions.c.updated_at == expected_updated_at,
                        )
                    )
                    .values(**retirement_values)
                )
                if not consumed.rowcount:
                    return None
                run_metadata = _json_loads(values["metadata_json"], {})
                if not isinstance(run_metadata, dict):
                    run_metadata = {}
                run_metadata[TASK_SCHEDULE_CONSUMED_METADATA_KEY] = {
                    "run_at": expected_run_at,
                    "timezone": expected_timezone,
                    "updated_at": expected_updated_at,
                    "job_id": expected_job_id,
                    "retired_at": now,
                }
                values["metadata_json"] = _json_dumps(run_metadata)
                if terminal_error is not None:
                    values.update(
                        status="failed",
                        error=terminal_error,
                        completed_at=now,
                        updated_at=now,
                    )
                    _merge_owed_failure_notice(
                        values,
                        conn=conn,
                        run_id=str(values["id"]),
                        run_type=values["run_type"],
                        status=values["status"],
                        source_kind=values.get("source_kind"),
                        parent_run_id=values.get("parent_run_id"),
                        row_metadata_json=values["metadata_json"],
                        now=now,
                    )
                    if schedule_missed:
                        # A missed fire is its own bounded event, not another failed
                        # execution in a streak of earlier manual runs.
                        notice_metadata = _json_loads(values["metadata_json"], {})
                        if notice_metadata.get(OWED_FAILURE_NOTICE_KEY):
                            notice_metadata[OWED_FAILURE_NOTICE_KEY]["schedule_missed"] = True
                            values["metadata_json"] = _json_dumps(notice_metadata)
            if cron_due:
                facts = task_recovery.admit(conn, definition, definition_id, cron_due, values['created_at'], fire)
                if facts is None:
                    return None
                if fire and fire.command and not facts['live_due']:
                    if command_miss:
                        self._record_command_miss(conn, values, command_miss)
                    return {'metadata': metadata}  # Never enqueue an expired command, even on resolver fault.
                metadata[task_clock.CLOCK_KEY] = facts
                values['metadata_json'] = _json_dumps(metadata)
            enqueue_run_in_connection(conn, values)
        return {
            "agent_name": values["agent_name"],
            "agent_id": values["agent_id"],
            "agent_backend": values["agent_backend"],
            "session_policy": values["session_policy"],
            "session_id": values["session_id"],
            "session_key": values["legacy_session_key"],
            "post_to": values["post_to"],
            "deliver_key": values["deliver_key"],
            "prompt": values["prompt"],
            "message": values["message"],
            "message_payload": _json_loads(values["message_payload_json"], None),
            "metadata": _json_loads(values["metadata_json"], {}),
        }

    def refresh_run_agent_reference(self, run_id: str) -> Optional[dict[str, Any]]:
        """Pin a claimed run to an Agent id while serialized with archive/rename."""

        cleaned_run_id = str(run_id or "").strip()
        if not cleaned_run_id:
            return None
        with run_update_event_transaction(self.engine) as conn:
            reserve_write_lock(conn)
            run = conn.execute(
                select(agent_runs.c.agent_id, agent_runs.c.agent_name)
                .where(agent_runs.c.id == cleaned_run_id)
                .limit(1)
            ).mappings().first()
            if run is None:
                return None
            agent_id = str(run["agent_id"] or "").strip()
            agent_name = str(run["agent_name"] or "").strip()
            agent = None
            if agent_id:
                agent = conn.execute(
                    select(agents.c.id, agents.c.name)
                    .where(agents.c.id == agent_id)
                    .limit(1)
                ).mappings().first()
            elif agent_name:
                agent = _resolve_agent_identity_by_name(conn, agent_name)
            if agent is None:
                return {"agent_id": agent_id or None, "agent_name": agent_name or None}
            canonical_id = str(agent["id"])
            canonical_name = str(agent["name"])
            if canonical_id != agent_id or canonical_name != agent_name:
                conn.execute(
                    update(agent_runs)
                    .where(agent_runs.c.id == cleaned_run_id)
                    .values(agent_id=canonical_id, agent_name=canonical_name)
                )
                _defer_run_ids_updated_from_connection(conn, [cleaned_run_id])
            return {"agent_id": canonical_id, "agent_name": canonical_name}

    @track_read_op("session_runs_list")
    def list_runs(
        self,
        *,
        status: Optional[str] = None,
        run_types: Optional[Sequence[str]] = None,
        after: tuple[str, str] | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        if limit is not None:
            limit = max(0, int(limit))
            if not limit:
                return []
        # Even a status equality can lose to a scan in (created_at, id) order
        # after ANALYZE. Pin each spelling to the status index; SQLite sorts
        # ties within each timestamp by id *before* taking the arm's limit.
        sql = "SELECT * FROM agent_runs"
        params: dict[str, Any] = {}
        if status:
            sql += " INDEXED BY ix_agent_runs_status_created WHERE status = :status"
        else:
            sql += " WHERE 1"
        included = [value for value in (run_types or ()) if value]
        if included:
            sql += " AND run_type IN :types"
        if after is not None:
            sql += " AND created_at >= :created AND (created_at, id) > (:created, :id)"
            params.update(created=str(after[0]), id=str(after[1]))
        sql += " ORDER BY created_at, id"
        if limit is not None:
            sql += " LIMIT :limit"
            params["limit"] = limit
        stmt = text(sql)
        if included:
            stmt = stmt.bindparams(bindparam("types", value=included, expanding=True))
        with self.engine.connect() as conn:
            if not status:
                return [self._run_from_row(row) for row in conn.execute(stmt, params).mappings()]
            # Stream the ordered arms so an unbounded listing doesn't retain a
            # second copy of every wide row. Close both cursors before rollback.
            with _sqlite_read_snapshot(conn), ExitStack() as stack:
                arms = [
                    stack.enter_context(conn.execute(stmt, {**params, "status": raw})).mappings()
                    for raw in _status_query_values(status)
                ]
                rows = heapq.merge(*arms, key=lambda row: (row["created_at"], row["id"]))
                return [self._run_from_row(row) for row in islice(rows, limit)]

    @staticmethod
    def _distinct_statuses_for_run_type(conn: Any, run_type: str) -> list[str]:
        """Loose index skip-scan for distinct raw statuses of one ``run_type``."""

        rows = conn.execute(
            text(
                "WITH RECURSIVE st(v) AS ("
                "  SELECT min(status) FROM agent_runs WHERE run_type = :rt AND status IS NOT NULL"
                "  UNION ALL"
                "  SELECT (SELECT min(status) FROM agent_runs WHERE run_type = :rt AND status > st.v)"
                "  FROM st WHERE st.v IS NOT NULL"
                ") "
                "SELECT v FROM st WHERE v IS NOT NULL"
            ),
            {"rt": run_type},
        ).all()
        return [value for (value,) in rows if value is not None]

    @track_read_op("session_runs_list")
    def list_runs_page(
        self,
        *,
        status: Optional[str] = None,
        run_type: Optional[str] = None,
        exclude_run_type: Optional[Sequence[str]] = None,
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
        status = status or None
        run_type = run_type or None
        excluded = [value for value in (exclude_run_type or []) if value]
        if run_type and run_type in excluded:
            return page_result_from_limit_plus_one([], page_request)

        order_by = (
            (agent_runs.c.created_at.desc(), agent_runs.c.id.desc())
            if newest_first
            else (agent_runs.c.created_at, agent_runs.c.id)
        )
        # SQLite cannot preserve ``created_at`` index order across ``status IN (a, b)``
        # or across ``run_type = ?`` without a ``status`` equality (since
        # ``ix_agent_runs_type_status_created`` is ``(run_type, status, created_at)``),
        # causing multi-second full scans + wide-row temp B-trees on large ledgers.
        # Taking ``LIMIT (offset + limit + 1)`` per concrete status arm lets every
        # arm early-exit in index order and merges at most a handful of small slices.
        can_use_status_union = (
            page_request is not None
            and (page_request.offset + page_request.limit + 1) <= 2000
            and not agent_name
            and not agent_backend
            and not session_id
            and not definition_id
            and not query
            and (run_type is not None or status is not None)
        )
        if can_use_status_union:
            assert page_request is not None
            top_k = page_request.offset + page_request.limit + 1
            with self.engine.connect() as conn, _sqlite_read_snapshot(conn):
                if run_type is not None:
                    raw_statuses = (
                        _status_query_values(status)
                        if status
                        else self._distinct_statuses_for_run_type(conn, run_type)
                    )
                else:
                    assert status is not None
                    raw_statuses = _status_query_values(status)
                if not raw_statuses:
                    return page_result_from_limit_plus_one([], page_request)
                # Use the union top-K path whenever we need multiple status arms
                # (e.g., status alias pairs like succeeded/completed, or run_type
                # spanning multiple statuses) or when run_type with a single
                # discovered status can pin ``status = ?`` onto the composite index.
                if len(raw_statuses) <= 16 and (len(raw_statuses) > 1 or (run_type is not None and not status)):
                    if len(raw_statuses) == 1:
                        arm_stmt = select(agent_runs).where(agent_runs.c.status == raw_statuses[0])
                        if run_type is not None:
                            arm_stmt = arm_stmt.where(agent_runs.c.run_type == run_type)
                        elif excluded:
                            arm_stmt = arm_stmt.where(
                                or_(agent_runs.c.run_type.is_(None), agent_runs.c.run_type.notin_(excluded))
                            )
                        if created_after:
                            arm_stmt = arm_stmt.where(agent_runs.c.created_at >= created_after)
                        if created_before:
                            arm_stmt = arm_stmt.where(agent_runs.c.created_at <= created_before)
                        arm_stmt = (
                            arm_stmt.order_by(*order_by)
                            .offset(page_request.offset)
                            .limit(page_request.limit + 1)
                        )
                        rows = self._enrich_runs(
                            [self._run_from_row(row) for row in conn.execute(arm_stmt).mappings()],
                            conn,
                        )
                        return page_result_from_limit_plus_one(rows, page_request)

                    wrapped_arms = []
                    for raw_status in raw_statuses:
                        arm = select(agent_runs.c.id, agent_runs.c.created_at).where(
                            agent_runs.c.status == raw_status
                        )
                        if run_type is not None:
                            arm = arm.where(agent_runs.c.run_type == run_type)
                        elif excluded:
                            arm = arm.where(
                                or_(agent_runs.c.run_type.is_(None), agent_runs.c.run_type.notin_(excluded))
                            )
                        if created_after:
                            arm = arm.where(agent_runs.c.created_at >= created_after)
                        if created_before:
                            arm = arm.where(agent_runs.c.created_at <= created_before)
                        arm_subq = arm.order_by(*order_by).limit(top_k).subquery()
                        wrapped_arms.append(select(arm_subq.c.id, arm_subq.c.created_at))
                    merged = union_all(*wrapped_arms).subquery("merged_runs")
                    merged_order = (
                        (merged.c.created_at.desc(), merged.c.id.desc())
                        if newest_first
                        else (merged.c.created_at, merged.c.id)
                    )
                    ordered_ids = [
                        row[0]
                        for row in conn.execute(
                            select(merged.c.id)
                            .order_by(*merged_order)
                            .offset(page_request.offset)
                            .limit(page_request.limit + 1)
                        ).all()
                    ]
                    if not ordered_ids:
                        return page_result_from_limit_plus_one([], page_request)
                    by_id = {
                        row["id"]: self._run_from_row(row)
                        for row in conn.execute(
                            select(agent_runs).where(agent_runs.c.id.in_(ordered_ids))
                        ).mappings()
                    }
                    rows = self._enrich_runs(
                        [by_id[rid] for rid in ordered_ids if rid in by_id],
                        conn,
                    )
                    return page_result_from_limit_plus_one(rows, page_request)

        stmt = self._runs_query(
            status=status,
            run_type=run_type,
            exclude_run_type=exclude_run_type,
            agent_name=agent_name,
            agent_backend=agent_backend,
            session_id=session_id,
            definition_id=definition_id,
            created_after=created_after,
            created_before=created_before,
            query=query,
        ).order_by(*order_by)
        if page_request is not None:
            stmt = stmt.offset(page_request.offset).limit(page_request.limit + 1)
        with self.engine.connect() as conn:
            rows = self._enrich_runs(
                [self._run_from_row(row) for row in conn.execute(stmt).mappings()], conn
            )
        return page_result_from_limit_plus_one(rows, page_request)

    def list_active_runs(self, *, limit: int, session_id: Optional[str] = None) -> list[dict[str, Any]]:
        """Return a bounded anomaly-first snapshot of operator-visible Runs.

        ``session_id`` narrows it to one Session's Runs; ``None`` reads every Session.
        """

        stmt = (
            self._runs_query(exclude_run_type=(_WATCH_RUNTIME_RUN_TYPE,), session_id=session_id)
            .where(
                agent_runs.c.status.in_(
                    _status_query_values("queued") + _status_query_values("running")
                )
            )
            .order_by(
                case(
                    (
                        agent_runs.c.status.in_(_status_query_values("running")),
                        0,
                    ),
                    else_=1,
                ),
                agent_runs.c.updated_at.desc(),
                agent_runs.c.id.desc(),
            )
            .limit(max(0, int(limit)))
        )
        with self.engine.connect() as conn:
            return self._enrich_runs(
                [self._run_from_row(row) for row in conn.execute(stmt).mappings()], conn
            )

    def active_run_ids(self, run_ids: Iterable[str]) -> set[str]:
        """Revalidate a bounded Run snapshot without admitting newer rows."""

        normalized = {str(run_id) for run_id in run_ids if str(run_id or "").strip()}
        if not normalized:
            return set()
        stmt = (
            select(agent_runs.c.id)
            .where(agent_runs.c.id.in_(normalized))
            .where(
                agent_runs.c.status.in_(
                    _status_query_values("queued") + _status_query_values("running")
                )
            )
        )
        with self.engine.connect() as conn:
            return {str(run_id) for run_id in conn.execute(stmt).scalars()}

    def list_enabled_definitions(
        self,
        definition_type: str,
        *,
        limit: int,
        session_id: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        """Return a bounded snapshot of armed Tasks or Watches.

        ``session_id`` narrows it with the same Session ownership the Workbench
        "this Session" filter uses; ``None`` reads every Session.
        """

        if definition_type not in {"scheduled", "watch"}:
            raise ValueError("definition_type must be scheduled or watch")
        row_limit = max(0, int(limit))
        converter = (
            self._scheduled_task_from_row
            if definition_type == "scheduled"
            else self._watch_from_row
        )
        with self.engine.connect() as conn:
            in_flight_ids = _in_flight_definition_ids(conn)
            stmt = self._definitions_query(
                definition_type,
                session_id=session_id,
                in_flight_ids=in_flight_ids,
            ).where(run_definitions.c.enabled > 0)
            if definition_type == "scheduled":
                # Cron next-fire instants are computed by APScheduler, so SQLite
                # cannot order them correctly. Keep the response/enrichment bounded
                # while selecting the true earliest rows from the enabled live set.
                rows = heapq.nsmallest(
                    row_limit,
                    (converter(row) for row in conn.execute(stmt).mappings()),
                    key=_scheduled_next_fire_sort_key,
                )
            else:
                runtime_status = (
                    select(agent_runs.c.status)
                    .where(agent_runs.c.run_type == _WATCH_RUNTIME_RUN_TYPE)
                    .where(agent_runs.c.definition_id == run_definitions.c.id)
                    .order_by(agent_runs.c.updated_at.desc(), agent_runs.c.id.desc())
                    .limit(1)
                    .scalar_subquery()
                )
                dead_waiter_rank = case(
                    (
                        runtime_status.is_not(None)
                        & ~runtime_status.in_(_status_query_values("running")),
                        0,
                    ),
                    else_=1,
                )
                stmt = stmt.order_by(
                    dead_waiter_rank,
                    run_definitions.c.updated_at.desc(),
                    run_definitions.c.id.desc(),
                ).limit(row_limit)
                rows = [converter(row) for row in conn.execute(stmt).mappings()]
            return self._enrich_definitions(
                rows,
                conn,
                definition_type=definition_type,
            )

    def count_runs(
        self,
        *,
        status: Optional[str] = None,
        run_type: Optional[str] = None,
        exclude_run_type: Optional[Sequence[str]] = None,
        agent_name: Optional[str] = None,
        agent_backend: Optional[str] = None,
        session_id: Optional[str] = None,
        definition_id: Optional[str] = None,
        created_after: Optional[str] = None,
        created_before: Optional[str] = None,
        query: Optional[str] = None,
    ) -> int:
        status = status or None
        run_type = run_type or None
        excluded = [value for value in (exclude_run_type or []) if value]
        if run_type and run_type in excluded:
            return 0
        # When filtering by ``status`` + ``exclude_run_type`` without non-covered
        # columns, delegating to ``count_runs_by_status`` avoids passing
        # ``status IN (...)`` into SQL ``WHERE``, which otherwise steers SQLite
        # onto the non-covering ``ix_background_runs_status`` index with full
        # table lookups instead of covering ``ix_agent_runs_type_status_created``.
        # ``status="all"`` collides with the aggregate ``counts["all"]`` key, so
        # let it fall through to ``_runs_query`` for exact SQL parity.
        if (
            excluded
            and status
            and normalize_run_status(status) != "all"
            and run_type is None
            and not agent_name
            and not agent_backend
            and not session_id
            and not definition_id
            and not query
        ):
            counts = self.count_runs_by_status(
                exclude_run_type=excluded,
                created_after=created_after,
                created_before=created_before,
            )
            return int(counts.get(normalize_run_status(status), 0))
        stmt = self._runs_query(
            status=status,
            run_type=run_type,
            exclude_run_type=exclude_run_type,
            agent_name=agent_name,
            agent_backend=agent_backend,
            session_id=session_id,
            definition_id=definition_id,
            created_after=created_after,
            created_before=created_before,
            query=query,
            count=True,
        )
        with self.engine.connect() as conn, track_read_op("session_runs_count"):
            return int(conn.execute(stmt).scalar_one() or 0)

    @track_read_op("session_runs_count")
    def count_runs_by_status(
        self,
        *,
        run_type: Optional[str] = None,
        exclude_run_type: Optional[Sequence[str]] = None,
        agent_name: Optional[str] = None,
        agent_backend: Optional[str] = None,
        session_id: Optional[str] = None,
        definition_id: Optional[str] = None,
        created_after: Optional[str] = None,
        created_before: Optional[str] = None,
        query: Optional[str] = None,
    ) -> dict[str, int]:
        run_type = run_type or None
        counts = {key: 0 for key in RUN_STATUS_COUNTS}
        excluded = [value for value in (exclude_run_type or []) if value]
        if run_type and run_type in excluded:
            return counts
        # ``GROUP BY status`` with ``exclude_run_type`` tricks SQLite into
        # scanning the non-covering ``ix_background_runs_status`` index and
        # doing a table lookup per row to test ``run_type``. Grouping by
        # ``(run_type, status)`` lets SQLite satisfy the entire aggregation
        # from the covering ``ix_agent_runs_type_status_created`` index.
        use_covering_type_status = (
            bool(excluded)
            and run_type is None
            and not agent_name
            and not agent_backend
            and not session_id
            and not definition_id
            and not query
        )
        if use_covering_type_status:
            stmt = self._runs_query(
                exclude_run_type=excluded,
                created_after=created_after,
                created_before=created_before,
                columns=(agent_runs.c.run_type, agent_runs.c.status, func.count()),
            ).group_by(agent_runs.c.run_type, agent_runs.c.status)
            with self.engine.connect() as conn:
                for _raw_type, raw_status, count in conn.execute(stmt).all():
                    public_status = normalize_run_status(raw_status)
                    if public_status not in counts:
                        counts[public_status] = 0
                    value = int(count or 0)
                    counts[public_status] += value
                    counts["all"] += value
            return counts

        stmt = self._runs_query(
            run_type=run_type,
            exclude_run_type=exclude_run_type,
            agent_name=agent_name,
            agent_backend=agent_backend,
            session_id=session_id,
            definition_id=definition_id,
            created_after=created_after,
            created_before=created_before,
            query=query,
            columns=(agent_runs.c.status, func.count()),
        ).group_by(agent_runs.c.status)
        with self.engine.connect() as conn:
            for raw_status, count in conn.execute(stmt).all():
                public_status = normalize_run_status(raw_status)
                if public_status not in counts:
                    counts[public_status] = 0
                value = int(count or 0)
                counts[public_status] += value
                counts["all"] += value
        return counts

    def list_run_types(self) -> list[str]:
        """The run types actually present in the ledger, for the type selector.

        The UI knows the types it has words for, but not the ones it does not:
        ``webhook`` is written by the scheduler and preserved by the
        compatibility importer, yet a hardcoded option list omits it, and search
        deliberately skips ``run_type`` because it is a translated chip. Between
        them a row was visible under All and unreachable by any filter.

        Reading the distinct values closes that by construction. Unfiltered on
        purpose — a facet that narrows to the current filter would delete the
        option the user needs to switch to — and uses a recursive CTE loose
        index skip-scan over ``ix_agent_runs_type_status_created`` so it runs in
        O(K log N) across the distinct types instead of scanning the full index.
        """
        stmt = text(
            "WITH RECURSIVE rt(v) AS ("
            "  SELECT min(run_type) FROM agent_runs WHERE run_type IS NOT NULL"
            "  UNION ALL"
            "  SELECT (SELECT min(run_type) FROM agent_runs WHERE run_type > rt.v)"
            "  FROM rt WHERE rt.v IS NOT NULL"
            ") "
            "SELECT v FROM rt WHERE v IS NOT NULL"
        )
        with self.engine.connect() as conn:
            return [value for (value,) in conn.execute(stmt).all() if value]

    def _runs_query(
        self,
        *,
        status: Optional[str] = None,
        run_type: Optional[str] = None,
        exclude_run_type: Optional[Sequence[str]] = None,
        agent_name: Optional[str] = None,
        agent_backend: Optional[str] = None,
        session_id: Optional[str] = None,
        definition_id: Optional[str] = None,
        created_after: Optional[str] = None,
        created_before: Optional[str] = None,
        query: Optional[str] = None,
        count: bool = False,
        columns: Any = None,
    ):
        if columns is not None:
            stmt = select(*columns) if isinstance(columns, tuple) else select(columns)
        elif count:
            stmt = select(func.count()).select_from(agent_runs)
        else:
            stmt = select(agent_runs)
        if status:
            stmt = stmt.where(agent_runs.c.status.in_(_status_query_values(status)))
        if run_type:
            stmt = stmt.where(agent_runs.c.run_type == run_type)
        # Exclusion, not an include-list: the Runs tab hides watcher heartbeats by
        # default, and a run type added later must still show up by default rather
        # than silently vanish. Every count path takes the same argument so the
        # status badges never disagree with the rows on screen.
        excluded = [value for value in (exclude_run_type or []) if value]
        if excluded:
            stmt = stmt.where(
                or_(agent_runs.c.run_type.is_(None), agent_runs.c.run_type.notin_(excluded))
            )
        if agent_name:
            stmt = stmt.where(agent_runs.c.agent_name == agent_name)
        if agent_backend:
            stmt = stmt.where(agent_runs.c.agent_backend == agent_backend)
        if session_id:
            # A Run belongs to the Session it runs in, the Session its result
            # returns to, and the Session whose Agent dispatched it: a delegated
            # Run is the dispatching Session's work as much as its target's.
            stmt = stmt.where(
                or_(
                    agent_runs.c.session_id == session_id,
                    agent_runs.c.callback_session_id == session_id,
                    and_(
                        agent_runs.c.source_kind == "agent",
                        agent_runs.c.source_actor == session_id,
                    ),
                )
            )
        if definition_id:
            stmt = stmt.where(agent_runs.c.definition_id == definition_id)
        if created_after:
            stmt = stmt.where(agent_runs.c.created_at >= created_after)
        if created_before:
            stmt = stmt.where(agent_runs.c.created_at <= created_before)
        if query:
            stmt = stmt.where(or_(*self._run_search_predicates(_like_contains_pattern(query))))
        return stmt

    @staticmethod
    def _run_search_predicates(pattern: str) -> list[Any]:
        """Everything the Runs search can match, in one place.

        The rule: **a run is findable by every value its row displays.** The
        list projects more than it stores (plan §3) — the originating task/watch
        name and the resolved session labels are joins, not columns — and a list
        that cannot find what it shows on screen is worse than no search at all.

        The projected half is generated from ``_RUN_PROJECTIONS`` rather than
        listed here, so it cannot fall behind the enrichment that produces it:
        a new projection site is matched the moment it is declared. All of it is
        semi-joins/EXISTS inside the one statement — no extra round trip, no
        N+1 — and the count paths inherit it because every caller goes through
        ``_runs_query``.

        Deliberately *not* matched: values that are translated UI labels rather
        than data — the run-type chip ("Agent run"), the status chip, and the
        platform/scope-kind of a session. Each has its own selector, and a
        search box that matched English label text would find nothing for a user
        reading the UI in Chinese.
        """
        def like(column: Any) -> Any:
            return column.like(pattern, escape=_LIKE_ESCAPE)

        # The scope key an IM binding is stored under, rebuilt from the scope row
        # so a resolved channel name can be matched back to the key naming it.
        scope_key = scopes.c.platform + "::" + scopes.c.scope_type + "::" + scopes.c.native_id

        def bound_to_named_scope(key_column: Any) -> Any:
            """Runs whose scope key belongs to a scope whose display name matches.

            Not equality: a threaded key appends "::thread::<id>", which is the
            common shape, not the exception. Not a bare prefix either — Telegram
            "-100123" is a prefix of "-1001234", so the "::" boundary has to be
            part of the comparison or one channel's name finds another's runs.
            """
            return (
                select(1)
                .select_from(scopes)
                .where(like(scopes.c.display_name))
                .where(
                    or_(
                        key_column == scope_key,
                        func.substr(key_column, 1, func.length(scope_key) + 2) == scope_key + "::",
                    )
                )
                .correlate(agent_runs)
                .exists()
            )

        # Ids of rows whose own user-visible text matches, per projection source.
        # A workbench session shows its title; an IM one shows the channel's
        # display name, falling back to the native id. Soft-deleted definitions
        # match for the same reason _definition_summaries returns them — the run
        # still displays the name.
        matching_ids = {
            "session": select(agent_sessions.c.id)
            .select_from(SQLiteBackgroundTaskStore._session_scope_join())
            .where(
                or_(
                    like(agent_sessions.c.title),
                    like(scopes.c.display_name),
                    like(scopes.c.native_id),
                )
            ),
            "definition": select(run_definitions.c.id).where(like(run_definitions.c.name)),
        }

        predicates = [
            # Text stored on the run itself.
            like(agent_runs.c.id),
            like(agent_runs.c.agent_name),
            like(agent_runs.c.prompt),
            like(agent_runs.c.message),
            like(agent_runs.c.result_text),
            like(agent_runs.c.error),
            like(agent_runs.c.stdout),
            like(agent_runs.c.stderr),
        ]
        for site in _RUN_PROJECTIONS:
            # The raw id, so pasting one still works, and the projected text it
            # resolves to. Both read ``id_column``: ``id_field`` is the payload
            # name, which for a derived site is not a column at all.
            predicates.append(like(agent_runs.c[site.id_column]))
            projected_text = agent_runs.c[site.id_column].in_(matching_ids[site.source])
            if site.payload_key == "source_session":
                projected_text = and_(agent_runs.c.source_kind == "agent", projected_text)
            predicates.append(projected_text)
            for column in site.key_columns:
                # An IM binding stores "<platform>::<kind>::<native_id>", so the
                # raw match covers typing the platform or channel id, and the
                # scope match covers the display name the row actually shows.
                predicates.append(like(agent_runs.c[column]))
                predicates.append(bound_to_named_scope(agent_runs.c[column]))
        return predicates

    def _definitions_query(
        self,
        definition_type: str,
        *,
        status: Optional[str] = None,
        query: Optional[str] = None,
        session_id: Optional[str] = None,
        include_successful_finished: bool = True,
        include_removed: bool = False,
        include_retired: bool = True,
        columns: Any = None,
        in_flight_ids: Optional[Sequence[str]] = None,
        status_in_flight_ids: Optional[Sequence[str]] = None,
        match_live_ids: Optional[Sequence[str]] = None,
    ):
        lifecycle = definition_lifecycle_expression(
            definition_type, in_flight_ids=in_flight_ids
        )
        if columns is not None:
            stmt = select(*columns) if isinstance(columns, tuple) else select(columns)
        else:
            # Every row carries its state, resolved by the same expression the
            # counts group by.
            state = lifecycle
            if include_removed:
                # Only a by-id read admits removed rows, so ``removed`` never reaches
                # a list or a count. Removal outranks every live fact: the switch, a
                # retirement, and even a Run still in flight no longer describe what
                # the definition will do.
                state = case(
                    (run_definitions.c.deleted_at.is_not(None), "removed"),
                    else_=lifecycle,
                )
            stmt = select(run_definitions, state.label("lifecycle_state"))
        effective_status_in_flight = (
            in_flight_ids if status_in_flight_ids is None else status_in_flight_ids
        )
        # When ``status="active"`` uses pre-validated live in-flight IDs for this
        # ``definition_type``, ``_definition_status_predicate`` embeds ``definition_type``
        # and ``deleted_at IS NULL`` inside its enabled arm while the in-flight arm
        # seeks the primary key directly. Omitting the duplicate outer prefix lets
        # SQLite execute a ``MULTI-INDEX OR`` instead of scanning all live rows.
        active_multi_index_or = (
            match_live_ids is None
            and status == "active"
            and bool(effective_status_in_flight)
            and not include_removed
        )
        if match_live_ids is not None:
            # Callers pass pre-validated live IDs of ``definition_type`` here so
            # SQLite uses primary-key lookup ``id IN (...)`` rather than scanning
            # ``ix_run_definitions_live (definition_type=?)`` across all rows.
            stmt = stmt.where(run_definitions.c.id.in_(match_live_ids))
        elif not active_multi_index_or:
            stmt = stmt.where(run_definitions.c.definition_type == definition_type)
            if not include_removed:
                stmt = stmt.where(run_definitions.c.deleted_at.is_(None))
        if not include_retired:
            # Resident scheduler/supervisor mirrors need paused definitions too,
            # but not retirement history. The partial resident index bounds this
            # read before lifecycle projection and enrichment touch any Run rows.
            stmt = stmt.where(run_definitions.c.retired_at.is_(None))
        # This Session filter powers the Harness "只看本会话" chip that the
        # background-work banner navigates into. Scheduled Tasks use creation
        # provenance as the authoritative owner: a create-per-run or pure command
        # definition may have no bound execution Session at all. Legacy Task rows
        # without provenance retain the historical bound-session behavior.
        if session_id:
            if definition_type == "scheduled":
                stmt = stmt.where(
                    scheduled_definition_owned_by_session_expression(session_id)
                )
            else:
                # A Watch is an event callback surface: its callback target, not
                # the Session that created the definition, owns its banner row.
                stmt = stmt.where(definition_bound_to_session_expression(session_id))
        if status and status != "all":
            states = DEFINITION_STATUS_FILTERS.get(status)
            if not states:
                raise ValueError("status must be one of: " + ", ".join(DEFINITION_STATUS_FILTERS))
            if effective_status_in_flight is not None:
                stmt = stmt.where(
                    _definition_status_predicate(
                        definition_type,
                        status,
                        in_flight_ids=effective_status_in_flight,
                        include_removed=include_removed,
                    )
                )
            else:
                stmt = stmt.where(lifecycle.in_(states))
        if not include_successful_finished:
            stmt = stmt.where(
                ~_successful_finished_definition_expression(
                    definition_type,
                    lifecycle,
                    in_flight_ids=in_flight_ids,
                    include_removed=include_removed,
                )
            )
        if query:
            pattern = _like_contains_pattern(query)
            fields = [
                run_definitions.c.id,
                run_definitions.c.name,
                run_definitions.c.agent_name,
                definition_binding_column(run_definitions.c.session_id),
                definition_binding_column(run_definitions.c.legacy_session_key),
                run_definitions.c.message,
            ]
            if definition_type == "scheduled":
                fields.extend(
                    [
                        run_definitions.c.prompt,
                        run_definitions.c.schedule_type,
                        run_definitions.c.cron,
                        run_definitions.c.run_at,
                        # A command task's instruction lives here, not in
                        # ``message``/``prompt`` -- which it may leave empty, since
                        # nothing is being said to an Agent. Without these two the only
                        # text that distinguishes such a row is the one text search
                        # would not read. ``cwd`` stays out on purpose (the ``watch``
                        # branch keeps it): task rows overwhelmingly share one working
                        # directory, so matching on it returns almost everything.
                        run_definitions.c.command_json,
                        run_definitions.c.shell_command,
                    ]
                )
            elif definition_type == "watch":
                fields.extend(
                    [
                        run_definitions.c.command_json,
                        run_definitions.c.shell_command,
                        # A job Watch's command lives in its target, not the waiter columns.
                        _watch_target_sql("command"),
                        run_definitions.c.prefix,
                        run_definitions.c.cwd,
                    ]
                )
            stmt = stmt.where(or_(*(field.like(pattern, escape=_LIKE_ESCAPE) for field in fields)))
        return stmt

    @staticmethod
    def _schedule_consuming_runs(
        conn: Any,
        definition_ids: Iterable[str],
    ) -> dict[str, dict[str, Any]]:
        """Exact Run that atomically consumed each one-shot schedule generation."""

        ids = [str(value or "").strip() for value in dict.fromkeys(definition_ids)]
        ids = [value for value in ids if value]
        if not ids:
            return {}
        owners: dict[str, dict[str, Any]] = {}
        id_list = func.json_each(_json_dumps(ids)).table_valued("value").alias("def_ids")
        # Filter ``source_kind`` in Python rather than SQL: a SQL equality on
        # ``agent_runs.source_kind`` lets SQLite drive the join from
        # ``ix_who_runs_outgoing`` (scanning every scheduler Run in history)
        # instead of seeking ``run_definitions.id`` and joining to
        # ``agent_runs.id`` by primary key.
        rows = conn.execute(
            select(
                agent_runs.c.id,
                run_definitions.c.id.label("definition_id"),
                agent_runs.c.source_kind,
                agent_runs.c.status,
                agent_runs.c.completed_at,
                agent_runs.c.exit_code,
                agent_runs.c.error,
                agent_runs.c.metadata_json,
            )
            .select_from(
                id_list.join(
                    run_definitions,
                    run_definitions.c.id == id_list.c.value,
                ).join(
                    agent_runs,
                    agent_runs.c.id == run_definitions.c.last_run_id,
                )
            )
            .where(agent_runs.c.definition_id == run_definitions.c.id)
            .where(func.json_valid(agent_runs.c.metadata_json) == 1)
            .where(*task_schedule_generation_matches_definition())
        ).all()
        for (
            run_id,
            definition_id,
            source_kind,
            status,
            completed_at,
            exit_code,
            error,
            metadata_json,
        ) in rows:
            if source_kind != "scheduler":
                continue
            metadata = _json_loads(metadata_json, {})
            owners[str(definition_id or "")] = {
                "id": run_id,
                "status": normalize_run_status(status),
                "completed_at": completed_at,
                "exit_code": exit_code,
                "error": error,
                "timed_out": _definition_timed_out(metadata),
            }
        return owners

    def _definition_counts(
        self,
        definition_type: str,
        *,
        query: Optional[str] = None,
        session_id: Optional[str] = None,
    ) -> dict[str, int]:
        counts = {key: 0 for key in DEFINITION_STATUS_COUNTS}
        with self.engine.connect() as conn, _sqlite_read_snapshot(conn):
            live_in_flight = _live_in_flight_definitions(conn, definition_type)
            in_flight_ids: Optional[tuple[str, ...]] = (
                None
                if live_in_flight is None
                else tuple(row[0] for row in live_in_flight)
            )
            if (
                definition_type == "watch"
                and not query
                and not session_id
                and live_in_flight is not None
            ):
                # Count watch buckets directly from ``ix_run_definitions_live`` and
                # ``ix_definitions_armed_kind`` without scanning the full table,
                # then reclassify the tiny pre-resolved in-flight set to ``running``.
                enabled_count = 0
                disabled_count = 0
                for enabled_val, cnt in conn.execute(
                    select(run_definitions.c.enabled, func.count())
                    .where(run_definitions.c.definition_type == "watch")
                    .where(run_definitions.c.deleted_at.is_(None))
                    .group_by(run_definitions.c.enabled)
                ).all():
                    value = int(cnt or 0)
                    if enabled_val:
                        enabled_count += value
                    else:
                        disabled_count += value
                paused_base = int(
                    conn.execute(
                        select(func.count())
                        .where(run_definitions.c.retired_at.is_(None))
                        .where(run_definitions.c.definition_type == "watch")
                        .where(run_definitions.c.enabled == 0)
                        .where(run_definitions.c.deleted_at.is_(None))
                    ).scalar()
                    or 0
                )
                waiting = enabled_count
                paused = paused_base
                finished = max(0, disabled_count - paused_base)
                running = 0
                for _watch_id, enabled_val, retired_at in live_in_flight:
                    running += 1
                    if enabled_val:
                        waiting = max(0, waiting - 1)
                    elif retired_at is None:
                        paused = max(0, paused - 1)
                    else:
                        finished = max(0, finished - 1)
                counts["running"] = running
                counts["waiting"] = waiting
                counts["paused"] = paused
                counts["finished"] = finished
                counts["total"] = running + waiting + paused + finished
                return counts

            lifecycle = definition_lifecycle_expression(
                definition_type, in_flight_ids=in_flight_ids
            )
            stmt = self._definitions_query(
                definition_type,
                query=query,
                session_id=session_id,
                columns=(lifecycle.label("lifecycle_state"), func.count()),
                in_flight_ids=in_flight_ids,
            ).group_by(lifecycle)
            for state, count in conn.execute(stmt).all():
                value = int(count or 0)
                if state in counts:
                    counts[state] += value
                counts["total"] += value
        return counts

    def failure_report_accepted(self, delivery_id: str) -> bool:
        """Native acceptance, unlike an outbox enqueue, proves the Agent got the report."""
        with self.engine.connect() as conn:
            return conn.execute(
                select(message_deliveries.c.state).where(message_deliveries.c.id == delivery_id)
            ).scalar_one_or_none() == "accepted"

    def requested_command_cancellations(self, run_ids: Iterable[str]) -> set[str]:
        """Check only the flags of commands the controller can still stop."""
        requested = set()
        with self.engine.connect() as conn:
            for batch in _id_batches(run_ids):
                stmt = select(agent_runs.c.id, agent_runs.c.status, agent_runs.c.cancel_requested).where(
                    agent_runs.c.id.in_(batch)
                )
                for row in conn.execute(stmt):
                    if row.cancel_requested and normalize_run_status(row.status) not in TERMINAL_RUN_STATUSES:
                        requested.add(row.id)
        return requested

    @outside_read_family("run_get")
    def get_run(self, run_id: str) -> Optional[dict[str, Any]]:
        from core.notification_categories import category_expression

        with self.engine.connect() as conn:
            row = conn.execute(
                select(agent_runs, category_expression(agent_runs.c.session_id).label("notification_category"))
                .where(agent_runs.c.id == run_id)
                .limit(1)
            ).mappings().first()
            if row is None:
                return None
            run = self._run_from_row(row)
            # The shell consumes the same registry-backed category as Inbox,
            # never a scope heuristic. No concrete Bot Session means session.
            run["notification_category"] = row["notification_category"]
            return self._enrich_runs([run], conn)[0]

    @outside_read_family("run_get")
    def watch_fence_run(self, run_id: str) -> Optional[dict[str, Any]]:
        with self.engine.connect() as conn:
            row = conn.execute(select(
                agent_runs.c.status, agent_runs.c.completed_at, agent_runs.c.updated_at,
            ).where(agent_runs.c.id == run_id)).mappings().first()
            return None if row is None else {**row, "status": normalize_run_status(row["status"])}

    def unsettled_watch_run_id(self, definition_id: str) -> Optional[str]:
        with self.engine.connect() as conn:
            return conn.execute(self._unsettled_watch_query(definition_id, agent_runs.c.id)).scalar()

    @outside_read_family("run_get")
    def get_unsettled_watch_run(self, definition_id: str) -> Optional[dict[str, Any]]:
        """Return the oldest queued/running Agent follow-up owned by one Watch."""
        with self.engine.connect() as conn:
            row = conn.execute(self._unsettled_watch_query(definition_id, agent_runs)).mappings().first()
            return self._run_from_row(row) if row is not None else None

    @staticmethod
    def _unsettled_watch_query(definition_id: str, columns: Any) -> Any:
        return (
            select(columns)
            .where(agent_runs.c.definition_id == definition_id)
            .where(_UNSETTLED_TYPE == "watch")
            # A retrying notice informs; it is not a follow-up the next cycle waits on.
            .where(_not_a_retrying_notice())
            # With very few definitions, ANALYZE otherwise prices the
            # live-status seek like the whole terminal history.
            .where(func.unlikely(agent_runs.c.status.in_(
                _status_query_values("queued") + _status_query_values("running")
            )))
            .order_by(*_UNSETTLED_ORDER)
            .limit(1)
        )

    def list_deferred_runs(self) -> list[dict[str, Any]]:
        """Return non-terminal Runs carrying a durable terminal intent."""

        with self.engine.connect() as conn:
            rows = list(
                conn.execute(
                    select(agent_runs)
                    .where(
                        agent_runs.c.status.in_(
                            _status_query_values("queued")
                            + _status_query_values("running")
                        )
                    )
                    .order_by(agent_runs.c.created_at, agent_runs.c.id)
                ).mappings()
            )
        deferred: list[dict[str, Any]] = []
        for row in rows:
            result_payload = _json_loads(row["result_payload_json"], {})
            if isinstance(result_payload, dict) and result_payload.get("deferred_terminal_status"):
                deferred.append(self._run_from_row(row))
        return deferred

    def list_pending_callbacks(
        self,
        *,
        limit: int = 20,
        after: tuple[str, str] | None = None,
    ) -> list[dict[str, Any]]:
        terminal_statuses = _status_query_values("succeeded") + _status_query_values("failed") + _status_query_values("canceled")
        stmt = (
            select(agent_runs)
            .where(agent_runs.c.callback_session_id.is_not(None))
            .where(agent_runs.c.callback_session_id != "")
            .where(agent_runs.c.callback_status == "pending")
            .where(agent_runs.c.completed_at.is_not(None))
            .where(agent_runs.c.status.in_(terminal_statuses))
        )
        if after is not None:
            stmt = stmt.where(
                tuple_(agent_runs.c.completed_at, agent_runs.c.id)
                > tuple_(str(after[0]), str(after[1]))
            )
        stmt = stmt.order_by(agent_runs.c.completed_at, agent_runs.c.id).limit(limit)
        with self.engine.connect() as conn:
            rows = list(conn.execute(stmt).mappings())
            return [self._run_from_row(row) for row in rows]

    def cancel_run(
        self,
        run_id: str,
        *,
        requested_at: Optional[str] = None,
        suppress_callback: bool = False,
        stopped_by: Optional[str] = None,
    ) -> bool:
        now = requested_at or _utc_now_iso()
        row_to_publish = None
        rows_to_publish: list[dict[str, Any]] = []
        queue_session_id = ""
        with run_update_event_transaction(self.engine) as conn:
            # Cancellation and Workbench queue retirement are one ownership
            # transition. Reserve the writer before reading so a concurrent
            # claim cannot move the Run between the decision and its row delete.
            reserve_write_lock(conn)
            row = conn.execute(
                select(agent_runs)
                .where(agent_runs.c.id == run_id)
                .limit(1)
            ).mappings().first()
            if not row:
                return False
            status = normalize_run_status(row["status"])
            values: dict[str, Any] = {
                "cancel_requested": 1,
                "cancel_requested_at": now,
                "updated_at": now,
            }
            delivery_id = str(row["delivery_id"] or "").strip()
            retired_delivery = False
            if delivery_id:
                from storage import message_deliveries
                from storage.background_turn_runs import defer_quota_stop

                retired_delivery = message_deliveries.retire_for_run_cancellation(
                    conn,
                    str(row["session_id"] or ""),
                    delivery_id,
                    inline_return=run_id if suppress_callback else None,
                    stopped_by=stopped_by,
                )
                if retired_delivery and defer_quota_stop(conn, row):
                    return True  # Group retirement also owns every terminal return.
            # Once a Delivery exists its matrix policy outranks a stale Run
            # projection. A Turn-owned Delivery may have written natively and
            # must settle through that Turn even if the Run still says queued.
            if retired_delivery or (status == "queued" and not delivery_id):
                values["status"] = "canceled"
                values["completed_at"] = now
            if suppress_callback and status not in TERMINAL_RUN_STATUSES and str(
                row["callback_session_id"] or ""
            ).strip() and str(row["callback_status"] or "").strip() not in {"sent", "skipped"}:
                values.update(
                    callback_status="skipped",
                    callback_error=None,
                    callback_completed_at=now,
                )
            result = conn.execute(
                update(agent_runs)
                .where(agent_runs.c.id == run_id)
                .values(**values)
            )
            if result.rowcount:
                row_to_publish = dict(
                    conn.execute(select(agent_runs).where(agent_runs.c.id == run_id).limit(1)).mappings().one()
                )
                if row["definition_id"]:
                    from storage.background_definitions import _reconcile_browser_successors

                    _reconcile_browser_successors(conn, row["definition_id"])
                if retired_delivery:
                    queue_session_id = str(row["session_id"] or "").strip()
        _publish_run_rows_updated(rows_to_publish or [row_to_publish])
        _publish_queue_updated(queue_session_id)
        return row_to_publish is not None

    def _escalates_a_stopped_fire(self, conn: Any, row: Any) -> bool:
        """Is this claim about to start an Agent turn for a fire the user stopped?

        A failed ``--on-failure agent`` fire commits its stamp and its escalation in ONE
        transaction guarded on the fire not being cancelled, and whoever settles that
        fire ``canceled`` takes the escalation back
        (``_retract_escalation_of_stopped_fire``). Between those two moments the
        escalation is a queued row like any other, so the dispatch loop can claim it --
        and a claim is the one transition retraction cannot undo, because
        ``cancel_run`` on a running Agent Run only writes a flag that nothing in the
        turn lane is watching. The stopped job would then answer by starting an Agent.

        So the claim asks the question itself, from the parent row, inside the
        transaction that would otherwise start the work: the escalation exists only to
        report ITS fire, and a fire the user stopped has nothing to report. Read from
        ``run_type`` plus ``parent_run_id`` -- the durable linkage the stamp wrote --
        rather than from anything the retraction has to reach first, so the ordering
        between the two lanes stops mattering.

        ``cancel_requested`` counts as well as a written ``canceled``: the flag is what
        the fire's own settlement normalizes from, and it is set the instant the user
        asks, which is earlier than any status this could wait for. A shutdown-
        interrupted fire carries no flag, so its escalation is still claimed -- there
        the report IS owed.
        """

        if str(row["run_type"] or "").strip() != "task_escalation":
            return False
        parent_run_id = str(row["parent_run_id"] or "").strip()
        if not parent_run_id:
            return False
        parent = conn.execute(
            select(agent_runs.c.status, agent_runs.c.cancel_requested)
            .where(agent_runs.c.id == parent_run_id)
            .limit(1)
        ).mappings().first()
        if parent is None:
            return False
        return bool(parent["cancel_requested"]) or normalize_run_status(parent["status"]) == "canceled"

    def claim_pending_run(self, run_id: str, *, started_at: str) -> Optional[dict[str, Any]]:
        row_to_publish = None
        payload = None
        with self.engine.begin() as conn:
            # BEFORE the reads this claim decides on, because one of them is now
            # another row: an escalation's parent fire, which a concurrent
            # ``cancel_run`` writes. Holding the writer from the start means the
            # decision cannot rest on a snapshot that goes stale before the UPDATE
            # lands -- in WAL mode that is not a lost update but an unretryable
            # ``SQLITE_BUSY_SNAPSHOT`` on the claim itself.
            reserve_write_lock(conn)
            row = conn.execute(select(agent_runs).where(agent_runs.c.id == run_id).limit(1)).mappings().first()
            if not row:
                return None
            from storage.quota_callers import stale_wait

            if (
                bool(row["cancel_requested"])
                or normalize_run_status(row["status"]) == "canceled"
                or self._escalates_a_stopped_fire(conn, row)
                or stale_wait(conn, row)
            ):
                conn.execute(
                    update(agent_runs)
                    .where(agent_runs.c.id == run_id)
                    .values(status="canceled", completed_at=started_at, updated_at=started_at)
                )
                row_to_publish = dict(
                    conn.execute(select(agent_runs).where(agent_runs.c.id == run_id).limit(1)).mappings().one()
                )
                payload = None
            else:
                # Upgrade queued failure hooks in the claim transaction, before
                # admission compares its target against this durable Session id.
                # A Delivery already attached is the owner, not work to retarget.
                route = {}
                if row["run_type"] == "task_escalation" or (
                    row["run_type"] == "watch" and is_watch_failure_report("watch", _json_loads(row["metadata_json"], {}))
                ):
                    if row["delivery_id"]:
                        return None
                    route = dict(session_policy="existing", legacy_session_key=None, post_to=None, deliver_key=None,
                                 session_id=failure_owner_session_id(row["session_id"], row["session_policy"],
                                                                     _json_loads(row["metadata_json"], {})))
                result = conn.execute(
                    update(agent_runs)
                    .where(agent_runs.c.id == run_id)
                    .where(agent_runs.c.status.in_(_status_query_values("queued")))
                    .values(
                        status="running",
                        started_at=started_at,
                        pid=None,
                        updated_at=started_at,
                        **route,
                    )
                )
                if not result.rowcount:
                    return None
                row = conn.execute(select(agent_runs).where(agent_runs.c.id == run_id).limit(1)).mappings().first()
                if row:
                    row_to_publish = dict(row)
                    payload = self._run_from_row(row)
        _publish_run_rows_updated([row_to_publish])
        return payload

    @track_read_op("run_output_tx")
    def record_run_activity(
        self,
        run_ids: Sequence[str],
        *,
        observed_at: Optional[str] = None,
    ) -> list[str]:
        """Advance the persisted activity fact for active Runs, monotonically.

        Activity is output observed at the dispatcher, not a synthetic heartbeat.
        A writer reservation keeps the read/compare/write decision atomic without
        replacing any lifecycle or ownership state. A transaction that meets
        another writer runs again whole (``retry_sqlite_write``) with the same
        observation time, re-reading status and the monotonic guards.
        """

        normalized_ids = list(
            dict.fromkeys(
                run_id
                for value in run_ids
                if (run_id := str(value or "").strip())
            )
        )
        if not normalized_ids:
            return []
        now = observed_at or _utc_now_iso()
        observed_instant = _parse_iso_instant(now)
        if observed_instant is None:
            raise ValueError("observed_at must be an ISO-8601 timestamp")

        def record() -> list[str]:
            touched: list[str] = []
            with self.engine.begin() as conn:
                reserve_write_lock(conn)
                rows = conn.execute(
                    select(
                        agent_runs.c.id,
                        agent_runs.c.status,
                        agent_runs.c.updated_at,
                        agent_runs.c.metadata_json,
                    ).where(agent_runs.c.id.in_(normalized_ids))
                ).mappings()
                for row in rows:
                    if normalize_run_status(row["status"]) != "running":
                        continue
                    try:
                        metadata = json.loads(str(row["metadata_json"] or "{}"))
                    except (TypeError, ValueError):
                        metadata = None
                    if not isinstance(metadata, dict):
                        logger.warning(
                            "Run activity metadata is unreadable; preserving Run %s unchanged",
                            row["id"],
                        )
                        continue
                    current = str(metadata.get(RUN_LAST_ACTIVITY_METADATA_KEY) or "").strip()
                    if current:
                        current_instant = _parse_iso_instant(current)
                        if current_instant is not None:
                            if current_instant >= observed_instant:
                                continue
                    updated_at = str(row["updated_at"] or "").strip()
                    if updated_at:
                        updated_instant = _parse_iso_instant(updated_at)
                        if updated_instant is not None:
                            if updated_instant > observed_instant:
                                continue
                    metadata[RUN_LAST_ACTIVITY_METADATA_KEY] = now
                    result = conn.execute(
                        update(agent_runs)
                        .where(agent_runs.c.id == row["id"])
                        .where(agent_runs.c.status.in_(_status_query_values("running")))
                        .values(metadata_json=_json_dumps(metadata), updated_at=now)
                    )
                    if result.rowcount:
                        touched.append(str(row["id"]))
            return touched

        return retry_sqlite_write(record)

    def mark_run_execution_started(
        self,
        run_id: str,
        *,
        pid: int,
        updated_at: Optional[str] = None,
        awaiting_delivery: bool = False,
    ) -> bool:
        """Fence startup recovery once the claimed request coroutine has entered."""

        now = updated_at or _utc_now_iso()
        row_to_publish = None
        values = dict(pid=pid, updated_at=now)
        if awaiting_delivery:
            # Tie the proof to this claim, never to the editable definition or an older writer.
            raw = agent_runs.c.metadata_json
            values['metadata_json'] = case((func.json_valid(raw), func.json_set(
                raw, '$.task_delivery_claim', agent_runs.c.started_at)), else_=raw)
        with self.engine.begin() as conn:
            result = conn.execute(
                update(agent_runs)
                .where(agent_runs.c.id == run_id)
                .where(agent_runs.c.status.in_(_status_query_values("running")))
                .where(agent_runs.c.pid.is_(None))
                .values(**values)
            )
            if result.rowcount:
                row_to_publish = dict(
                    conn.execute(
                        select(agent_runs)
                        .where(agent_runs.c.id == run_id)
                        .limit(1)
                    ).mappings().one()
                )
        _publish_run_rows_updated([row_to_publish])
        return row_to_publish is not None

    def merge_running_run_metadata(
        self,
        run_id: str,
        key: str,
        value: Optional[dict[str, Any]],
        *,
        also_set: Optional[dict[str, Any]] = None,
    ) -> bool:
        """Set (or drop) a key and its associated facts on a ``running`` run.

        Restricted to ``running`` rows because every caller is an in-flight execution
        describing itself: a terminal run's worker is by definition already gone, and
        re-stamping one would hand startup recovery a pid that has since been
        recycled.

        A bare SELECT reserves nothing. Apply only these fields to the document
        SQLite sees when the UPDATE takes the writer, not an earlier copy.
        """
        stmt = update(agent_runs).where(
            agent_runs.c.id == run_id, agent_runs.c.status.in_(_status_query_values("running")),
        )
        document = _run_metadata_object()
        fields = {}
        if value is None:
            path = "$." + _json_dumps(key)
            # json_type distinguishes a present JSON null from an absent key.
            stmt = stmt.where(func.json_type(document, path).is_not(None))
            document = func.json_remove(document, path)
        else:
            fields[key] = value
        fields.update(also_set or {})
        stmt = stmt.values(metadata_json=_set_run_metadata(document, fields), updated_at=_utc_now_iso())
        with self.engine.begin() as conn:
            return bool(conn.execute(stmt).rowcount)

    def record_command_worker(
        self,
        run_id: str,
        identity: Optional[dict[str, Any]],
    ) -> bool:
        """Remember (or forget) the isolated supervisor a command run has spawned.

        Written the instant the child exists and cleared the instant it is reaped, so
        the window in which a SIGKILLed service leaves an untracked orphan is the
        spawn itself.
        """

        return self.merge_running_run_metadata(
            run_id, COMMAND_WORKER_METADATA_KEY, identity
        )

    def list_running_command_workers(self) -> list[dict[str, Any]]:
        """Every ``running`` run that still names a command worker.

        Called at startup BEFORE ``recover_processing_runs`` settles these rows, which
        is the only moment the association between a run and its orphaned child is
        still on disk. A failure here is not a licence to settle them: the caller
        leaves the records untouched, and ``recover_processing_runs`` reads the record
        off each row rather than trusting this list.

        Also called per fire, to ask whether the definition about to run still has a
        worker recorded from an earlier one -- hence ``definition_id`` in each entry.
        Without it a caller can see that *some* worker survives but not whose, and "some
        command is running" is not a reason to skip a different one.
        """

        with self.engine.connect() as conn:
            rows = list(
                conn.execute(
                    select(
                        agent_runs.c.id,
                        agent_runs.c.definition_id,
                        agent_runs.c.metadata_json,
                    ).where(agent_runs.c.status.in_(_status_query_values("running")))
                ).mappings()
            )
        workers: list[dict[str, Any]] = []
        for row in rows:
            metadata = _json_loads(row["metadata_json"], {})
            if not isinstance(metadata, dict):
                continue
            identity = metadata.get(COMMAND_WORKER_METADATA_KEY)
            if isinstance(identity, dict):
                definition_id = row["definition_id"]
                workers.append(
                    {
                        "run_id": str(row["id"]),
                        "definition_id": str(definition_id) if definition_id else None,
                        "identity": identity,
                    }
                )
        return workers

    def update_run_status(
        self,
        run_id: str,
        *,
        status: str,
        updated_at: str,
        started_at: Optional[str] = None,
        completed_at: Optional[str] = None,
        exit_code: Optional[int] = None,
        error: Optional[str] = None,
        stdout: Optional[str] = None,
        stderr: Optional[str] = None,
        pid: Optional[int] = None,
        definition_id: Optional[str] = None,
        task_id: Optional[str] = None,
        session_key: Optional[str] = None,
        session_id: Optional[str] = None,
        result_text: Optional[str] = None,
        result_payload: Optional[dict[str, Any]] = None,
        message_ids: Optional[list[str]] = None,
        cancel_requested: Optional[bool] = None,
        cancel_requested_at: Optional[str] = None,
        metadata: Optional[dict[str, Any]] = None,
        callback_status: Optional[str] = None,
        callback_error: Optional[str] = None,
        callback_run_id: Optional[str] = None,
        callback_completed_at: Optional[str] = None,
    ) -> None:
        values: dict[str, Any] = {
            "status": status,
            "updated_at": updated_at,
        }
        if started_at is not None:
            values["started_at"] = started_at
        if completed_at is not None:
            values["completed_at"] = completed_at
        if exit_code is not None:
            values["exit_code"] = exit_code
        if error is not None:
            values["error"] = error
        if stdout is not None:
            values["stdout"] = stdout
        if stderr is not None:
            values["stderr"] = stderr
        if pid is not None:
            values["pid"] = pid
        resolved_definition_id = definition_id or task_id
        if resolved_definition_id is not None:
            values["definition_id"] = resolved_definition_id
        if session_key is not None:
            values["legacy_session_key"] = session_key
        if session_id is not None:
            require_runnable_session(session_id)
            values["session_id"] = session_id
        if result_text is not None:
            values["result_text"] = result_text
        if result_payload is not None:
            values["result_payload_json"] = _json_dumps(result_payload)
        if message_ids is not None:
            values["message_ids_json"] = _json_dumps(message_ids)
        if cancel_requested is not None:
            values["cancel_requested"] = 1 if cancel_requested else 0
        if cancel_requested_at is not None:
            values["cancel_requested_at"] = cancel_requested_at
        if metadata is not None:
            values["metadata_json"] = _set_run_metadata(_run_metadata_object(), metadata)
        if callback_status is not None:
            values["callback_status"] = callback_status
        if callback_error is not None:
            values["callback_error"] = callback_error
        if callback_run_id is not None:
            values["callback_run_id"] = callback_run_id
        if callback_completed_at is not None:
            values["callback_completed_at"] = callback_completed_at
        row_to_publish = None
        with self.engine.begin() as conn:
            result = conn.execute(update(agent_runs).where(agent_runs.c.id == run_id).values(**values))
            if result.rowcount:
                row_to_publish = dict(
                    conn.execute(select(agent_runs).where(agent_runs.c.id == run_id).limit(1)).mappings().one()
                )
                if row_to_publish["definition_id"] and normalize_run_status(status) in TERMINAL_RUN_STATUSES:
                    from storage.background_definitions import _reconcile_browser_successors

                    _reconcile_browser_successors(conn, row_to_publish["definition_id"])
        _publish_run_rows_updated([row_to_publish])

    def definition_lifecycle_state(
        self, definition_id: str, *, definition_type: str = "task"
    ) -> Optional[str]:
        """One definition's canonical lifecycle state, from the shared expression.

        ``definition_lifecycle_expression`` evaluated for a single row — the same
        CASE every list and count surface reads, so a consumer rendering copy
        beside the badge cannot reach a different answer by re-deriving the state
        in Python. The expression resolves an offset-free ``run_at`` in the stored
        IANA timezone through the same rule as ``compute_next_run_at``; the state
        and the displayed next fire therefore cannot disagree during the zone's
        UTC-offset interval. ``None`` when the definition row does not exist.
        """

        resolved = str(definition_id or "").strip()
        if not resolved:
            return None
        statement = (
            select(definition_lifecycle_expression(definition_type))
            .select_from(run_definitions)
            .where(run_definitions.c.id == resolved)
            .limit(1)
        )
        with self.engine.connect() as conn:
            row = conn.execute(statement).first()
        return None if row is None else str(row[0])

    def _callback_state_rows(
        self,
        *,
        run_id: Optional[str] = None,
        turn_id: Optional[str] = None,
        participant_run_ids: Sequence[str] = (),
    ) -> list[Any]:
        """Read callback delivery facts from bounded Run ownership."""

        parent = agent_runs.alias("callback_parent")
        child = agent_runs.alias("callback_child")
        callback_session = agent_sessions.alias("callback_session")
        callback_output = (
            func.json_each(child.c.result_payload_json, "$.outputs")
            .table_valued("value")
            .alias("callback_output")
        )
        linked_output_receipt = (
            select(literal(1))
            .select_from(callback_output)
            .where(func.json_valid(child.c.result_payload_json) == 1)
            .where(
                cast(func.json_extract(callback_output.c.value, "$.id"), Text)
                == cast(
                    func.json_extract(messages.c.metadata_json, "$.output_id"),
                    Text,
                )
            )
            .where(
                cast(
                    func.json_extract(
                        callback_output.c.value,
                        "$.provenance.turn_id",
                    ),
                    Text,
                )
                == cast(
                    func.json_extract(messages.c.metadata_json, "$.turn_id"),
                    Text,
                )
            )
            .where(
                func.coalesce(
                    cast(
                        func.json_extract(
                            callback_output.c.value,
                            "$.provenance.turn_id",
                        ),
                        Text,
                    ),
                    "",
                )
                != ""
            )
            .correlate(child, messages)
            .exists()
        )
        persisted_receipt = (
            select(literal(1))
            .select_from(messages)
            .where(messages.c.session_id == child.c.session_id)
            .where(messages.c.type.in_(_VISIBLE_MESSAGE_RECEIPT_TYPES))
            .where(func.json_valid(messages.c.metadata_json) == 1)
            .where(
                or_(
                    cast(
                        func.json_extract(messages.c.metadata_json, "$.run_id"),
                        Text,
                    )
                    == child.c.id,
                    linked_output_receipt,
                )
            )
            .where(
                func.coalesce(
                    cast(
                        func.json_extract(
                            messages.c.metadata_json,
                            "$.delivery_suppressed",
                        ),
                        Integer,
                    ),
                    0,
                )
                == 0
            )
            .correlate(child)
            .exists()
        )
        statement = select(
            parent.c.callback_session_id,
            parent.c.callback_status,
            parent.c.callback_run_id,
            child.c.status,
            persisted_receipt,
            callback_session.c.status,
            callback_session.c.visibility,
            child.c.legacy_session_key,
            child.c.message_ids_json,
        ).select_from(
            parent.outerjoin(child, child.c.id == parent.c.callback_run_id).outerjoin(
                callback_session,
                callback_session.c.id == child.c.session_id,
            )
        )
        live_parent = and_(
            func.coalesce(parent.c.cancel_requested, 0) == 0,
            ~parent.c.status.in_(_status_query_values("canceled")),
        )
        armed_callback = and_(
            parent.c.callback_status == "sent",
            parent.c.callback_run_id.is_not(None),
            parent.c.callback_run_id != "",
        )
        statement = statement.where(or_(live_parent, armed_callback))
        normalized_turn_id = str(turn_id or "").strip()
        if normalized_turn_id:
            normalized_participant_ids = list(
                dict.fromkeys(
                    participant_id
                    for value in participant_run_ids
                    if (participant_id := str(value or "").strip())
                )
            )
            durable_participant_ids = select(literal_column("agent_runs.id")).select_from(
                text(
                    "agent_runs JOIN message_deliveries INDEXED BY "
                    "ix_message_deliveries_turn ON message_deliveries.id = agent_runs.delivery_id"
                )
            ).where(
                text("message_deliveries.turn_id = :turn_id")
            ).where(
                text("message_deliveries.state = 'accepted'")
            ).params(turn_id=normalized_turn_id)
            membership = [parent.c.id.in_(durable_participant_ids)]
            if normalized_participant_ids:
                membership.append(parent.c.id.in_(normalized_participant_ids))
            statement = statement.where(or_(*membership))
        else:
            statement = statement.where(parent.c.id == str(run_id or ""))
        with self.engine.connect() as conn:
            return list(conn.execute(statement))

    @staticmethod
    def _callback_state_from_row(row: Any) -> Optional[str]:
        if row is None or not str(row[0] or "").strip():
            return None
        callback_status = str(row[1] or "").strip() or None
        callback_run_id = str(row[2] or "").strip()
        if callback_status != "sent" or not callback_run_id:
            return callback_status
        child_status = normalize_run_status(row[3]) if row[3] is not None else ""
        if child_status in {"queued", "running"}:
            return "pending"
        target_key_parts = SQLiteBackgroundTaskStore._parse_session_key(row[7])
        message_ids = _json_loads(row[8], [])
        descriptor = (
            PLATFORM_REGISTRY.get(target_key_parts[0])
            if target_key_parts is not None
            else None
        )
        has_native_im_receipt = (
            descriptor is not None
            and descriptor.kind == "im"
            and target_key_parts is not None
            and target_key_parts[1] in {"channel", "user"}
            and isinstance(message_ids, list)
            and any(str(message_id or "").strip() for message_id in message_ids)
        )
        target_is_visible = (
            str(row[5] or "").strip() != "archived"
            and str(row[6] or "").strip() in INBOX_SESSION_VISIBILITIES
        )
        has_visible_persisted_receipt = bool(row[4]) and target_is_visible
        if child_status == "succeeded" and (
            has_native_im_receipt or has_visible_persisted_receipt
        ):
            return "sent"
        return "failed"

    def run_callback_state(self, run_id: str) -> Optional[str]:
        """This run's effective callback delivery state, or ``None`` without one.

        Read FRESH, at decision time, rather than trusted from the drain's listing:
        the owed-notice batch is listed once per pass and each row is then decided
        one at a time, so by the time a row is reached ``_drain_callbacks`` may
        already have moved its callback from ``pending`` to ``sent`` — and the
        notice decision keyed on the stale copy would defer a row whose blocker is
        already resolved, or worse, deliver beside a callback that just landed.
        A parent marked ``sent`` only proves that ``_drain_callbacks`` enqueued the
        callback child. The user has the callback only after that child succeeds and
        records delivery evidence. A persisted result row is evidence only while its
        target Session is admitted by the Inbox; a recorded native send id for a real
        IM conversation is transport evidence in its own right because it is returned
        only after delivery. Archiving or deleting the local Session afterwards cannot
        revoke that completed send. Workbench ids are synthetic and never qualify on
        their own, while a receipt in suppressed background history proves persistence,
        not visibility. This read joins the child and target Session and projects the
        state the notice lane actually needs: queued/running is pending, succeeded with
        an inbox-preview Message receipt or native delivery evidence is sent, and every
        other terminal outcome releases the notice as failed. All three lookups are
        primary-key probes in one statement.

        ``None`` means "no callback exists for this run" (no target session), which
        is different from a callback whose status column is empty — a target with
        no recorded status has never been armed, and the caller treats both as
        no-shield.
        """

        rows = self._callback_state_rows(run_id=run_id)
        return self._callback_state_from_row(rows[0] if rows else None)

    def turn_callback_state(
        self,
        turn_id: str,
        *,
        participant_run_ids: Sequence[str] = (),
    ) -> Optional[str]:
        """Aggregate callback delivery across every failed Run in one Turn.

        A callback reports the Turn's terminal result, not only its parent Run. One
        delivered callback therefore suppresses every sibling fallback; while any
        callback is still pending, the fallback waits rather than racing it. The
        aggregation is read in one SQLite snapshot so two sibling decisions cannot
        observe a half-updated callback set.
        """

        states = [
            state
            for row in self._callback_state_rows(
                turn_id=turn_id,
                participant_run_ids=participant_run_ids,
            )
            if (state := self._callback_state_from_row(row)) is not None
        ]
        if "sent" in states:
            return "sent"
        if "pending" in states:
            return "pending"
        return "failed" if states else None

    def update_callback_status(
        self,
        run_id: str,
        *,
        status: str,
        error: Optional[str] = None,
        callback_run_id: Optional[str] = None,
        completed_at: Optional[str] = None,
    ) -> None:
        now = completed_at or _utc_now_iso()
        values: dict[str, Any] = {
            "callback_status": status,
            "callback_error": error,
            "callback_completed_at": now,
            "updated_at": now,
        }
        if callback_run_id is not None:
            values["callback_run_id"] = callback_run_id
        with run_update_event_transaction(self.engine) as conn:
            result = conn.execute(
                update(agent_runs).where(agent_runs.c.id == run_id).values(**values)
            )
            if result.rowcount:
                _defer_run_ids_updated_from_connection(conn, [run_id])

    def adopt_waited_runs(self) -> None:
        """Until 2026-12 a command could wait for a Run itself, and its caller was then told nothing else. No such command
        outlives the service it asked, so whoever gave a Run that is still live is told of its failure like anybody."""
        with run_update_event_transaction(self.engine) as conn:
            conn.execute(update(agent_runs).where(
                agent_runs.c.status.in_(_status_query_values("queued") + _status_query_values("running")),
                # ``+``: by the few that are live. Else SQLite takes the index of `callback_status` and reads every Run that never had one.
                agent_runs.c.callback_session_id != "", literal_column("+agent_runs.callback_status").is_(None),
            ).values(callback_status="pending"))

    def mark_callback_pending(
        self, run_id: str, *, updated_at: Optional[str] = None,
    ) -> None:
        now = updated_at or _utc_now_iso()
        values: dict[str, Any] = {
            "callback_status": "pending",
            "callback_error": None,
            "callback_completed_at": None,
            "updated_at": now,
        }
        with run_update_event_transaction(self.engine) as conn:
            result = conn.execute(
                update(agent_runs).where(agent_runs.c.id == run_id).values(**values)
            )
            if result.rowcount:
                _defer_run_ids_updated_from_connection(conn, [run_id])

    def mark_run_queued_from_running(
        self,
        run_id: str,
        *,
        updated_at: Optional[str] = None,
        metadata: Optional[dict[str, Any]] = None,
    ) -> bool:
        now = updated_at or _utc_now_iso()
        values: dict[str, Any] = {
            "status": "queued",
            "started_at": None,
            "pid": None,
            "updated_at": now,
        }
        if metadata is not None:
            values["metadata_json"] = _set_run_metadata(_run_metadata_object(), metadata)
        row_to_publish = None
        with self.engine.begin() as conn:
            result = conn.execute(
                update(agent_runs)
                .where(agent_runs.c.id == run_id)
                .where(agent_runs.c.status.in_(_status_query_values("running")))
                .values(**values)
            )
            if result.rowcount:
                row_to_publish = dict(
                    conn.execute(select(agent_runs).where(agent_runs.c.id == run_id).limit(1)).mappings().one()
                )
        _publish_run_rows_updated([row_to_publish])
        return row_to_publish is not None

    def scan_claimed_pre_execution_runs(
        self,
        *,
        limit: int,
        occupied: frozenset[str],
        cursor: str | None = None,
    ) -> tuple[list[dict[str, Any]], bool]:
        """Read a keyset page of fallback claims before the PID boundary."""

        page_limit = max(1, int(limit))
        query = (
            select(agent_runs)
            .where(agent_runs.c.status.in_(_status_query_values("running")))
            .where(agent_runs.c.pid.is_(None))
            .where(agent_runs.c.delivery_id.is_(None))
            .where(agent_runs.c.run_type.in_(EXECUTION_RUN_TYPES))
            .order_by(agent_runs.c.id)
            .limit(page_limit + 1)
        )
        if cursor:
            query = query.where(agent_runs.c.id > cursor)
        if occupied:
            query = query.where(~agent_runs.c.id.in_(occupied))
        with self.engine.connect() as conn:
            rows = [
                self._run_from_row(row)
                for row in conn.execute(query).mappings()
            ]
        return rows[:page_limit], len(rows) > page_limit

    def recover_claimed_pre_execution_run(
        self,
        *,
        run_id: str,
        expected_status: str,
        expected_updated_at: str,
    ) -> bool:
        """Requeue one exact fallback claim if execution still has not started."""

        now = _utc_now_iso()
        row_to_publish = None
        with self.engine.begin() as conn:
            result = conn.execute(
                update(agent_runs)
                .where(agent_runs.c.id == run_id)
                .where(agent_runs.c.status == expected_status)
                .where(agent_runs.c.updated_at == expected_updated_at)
                .where(agent_runs.c.pid.is_(None))
                .where(agent_runs.c.delivery_id.is_(None))
                .where(agent_runs.c.run_type.in_(EXECUTION_RUN_TYPES))
                .values(
                    status="queued",
                    started_at=None,
                    pid=None,
                    updated_at=now,
                )
            )
            if result.rowcount:
                row_to_publish = dict(
                    conn.execute(
                        select(agent_runs)
                        .where(agent_runs.c.id == run_id)
                        .limit(1)
                    ).mappings().one()
                )
        _publish_run_rows_updated([row_to_publish])
        return row_to_publish is not None

    def claim_agent_run_for_turn(
        self,
        run_id: str,
        *,
        started_at: Optional[str] = None,
    ) -> bool:
        return self.claim_agent_runs_for_turn([run_id], started_at=started_at) == [run_id]

    def claim_agent_runs_for_turn(
        self,
        run_ids: list[str],
        *,
        started_at: Optional[str] = None,
    ) -> list[str]:
        with run_update_event_transaction(self.engine) as conn:
            return claim_agent_runs_for_turn_in_connection(
                conn, run_ids, started_at=started_at
            )

    def inspect_agent_runs_for_turn(self, run_ids: list[str]) -> tuple[list[str], list[str]]:
        with run_update_event_transaction(self.engine) as conn:
            return inspect_agent_runs_for_turn_in_connection(conn, run_ids)

    def record_run_message(
        self,
        run_id: str,
        *,
        text: str,
        message_id: str | None = None,
        terminal_status: Optional[str] = None,
        error: Optional[str] = None,
        updated_at: Optional[str] = None,
    ) -> None:
        now = updated_at or _utc_now_iso()
        row_to_publish = None
        with self.engine.begin() as conn:
            row = conn.execute(select(agent_runs).where(agent_runs.c.id == run_id).limit(1)).mappings().first()
            if not row:
                return
            existing_text = str(row["result_text"] or "")
            incoming = str(text or "")
            if existing_text and incoming:
                result_text = f"{existing_text}\n\n{incoming}"
            else:
                result_text = existing_text or incoming
            message_ids = _json_loads(row["message_ids_json"], [])
            if message_id:
                message_ids.append(message_id)
            values: dict[str, Any] = {
                "result_text": result_text,
                "message_ids_json": _json_dumps(message_ids),
                "updated_at": now,
            }
            if terminal_status:
                values["status"] = normalize_run_status(terminal_status)
                values["completed_at"] = now
                if error is not None:
                    values["error"] = str(error)
            result = conn.execute(
                update(agent_runs)
                .where(agent_runs.c.id == run_id)
                .values(**values)
            )
            if terminal_status and result.rowcount:
                row_to_publish = dict(
                    conn.execute(select(agent_runs).where(agent_runs.c.id == run_id).limit(1)).mappings().one()
                )
        _publish_run_rows_updated([row_to_publish])

    def record_run_output(
        self,
        run_id: str,
        *,
        output_id: str,
        text: str,
        message_id: str | None = None,
        sequence: int | None = None,
        provenance: Optional[dict[str, Any]] = None,
        terminal_status: Optional[str] = None,
        error: Optional[str] = None,
        updated_at: Optional[str] = None,
        _conn: Any = None,
    ) -> dict[str, Any]:
        """Append one idempotent Run output and optionally settle the Run once."""

        now = updated_at or _utc_now_iso()
        identity = str(output_id or "").strip()
        if not identity:
            raise ValueError("output_id is required")
        recorded = False
        terminal_transition = False
        text_backfilled = False
        delivery_evidence_merged = False
        run_payload: Optional[dict[str, Any]] = None
        row_to_publish = None
        transaction = nullcontext(_conn) if _conn is not None else self.engine.begin()
        with transaction as conn:
            row = conn.execute(
                select(agent_runs).where(agent_runs.c.id == run_id).limit(1)
            ).mappings().first()
            if not row:
                return {
                    "recorded": False,
                    "terminal_transition": False,
                    "run": None,
                }

            result_payload = _json_loads(row["result_payload_json"], {})
            if not isinstance(result_payload, dict):
                result_payload = {}
            payload_changed = False
            effective_terminal_status = terminal_status
            effective_terminal_error = error
            deferred_result_text = None
            if terminal_status and "deferred_terminal_status" in result_payload:
                effective_terminal_status = _stronger_terminal_status(
                    result_payload.pop("deferred_terminal_status", None),
                    terminal_status,
                )
                deferred_error = result_payload.pop("deferred_terminal_error", None)
                deferred_result_text = result_payload.pop("deferred_terminal_result_text", None)
                if deferred_error is not None:
                    effective_terminal_error = str(deferred_error)
                payload_changed = True
            raw_outputs = result_payload.get("outputs")
            outputs = [dict(item) for item in raw_outputs if isinstance(item, dict)] if isinstance(raw_outputs, list) else []
            visible_text = str(text or "")
            if visible_text.strip() and not any(str(item.get("id") or "") == identity for item in outputs):
                output_entry: dict[str, Any] = {
                    "id": identity,
                    "text": visible_text,
                }
                if message_id:
                    output_entry["message_id"] = message_id
                if sequence is not None:
                    output_entry["sequence"] = sequence
                if provenance:
                    output_entry["provenance"] = dict(provenance)
                outputs.append(output_entry)
                result_payload["outputs"] = outputs
                recorded = True
                payload_changed = True

            message_ids = _json_loads(row["message_ids_json"], [])
            if not isinstance(message_ids, list):
                message_ids = []
            if recorded and message_id and message_id not in message_ids:
                message_ids.append(message_id)

            if payload_changed:
                values: dict[str, Any] = {
                    "result_payload_json": _json_dumps(result_payload),
                    "updated_at": now,
                }
                if recorded:
                    values["message_ids_json"] = _json_dumps(message_ids)
                conn.execute(
                    update(agent_runs)
                    .where(agent_runs.c.id == run_id)
                    .values(**values)
                )
            if effective_terminal_status:
                terminal_result_text = (
                    str(deferred_result_text)
                    if deferred_result_text is not None
                    else visible_text
                )
                base_terminal_values: dict[str, Any] = {
                    # Structured outputs remain available in result_payload, but
                    # result_text is the one terminal result used by callbacks.
                    "result_text": terminal_result_text,
                }
                if effective_terminal_error is not None:
                    base_terminal_values["error"] = str(effective_terminal_error)

                # One bounded re-read mirrors ``settle_run_terminal``. A Stop on a
                # running row changes only ``cancel_requested``; the first CAS loses,
                # then the second decision sees the flag and settles canceled.
                terminal_row = row
                for final_attempt in (False, True):
                    if normalize_run_status(terminal_row["status"]) in TERMINAL_RUN_STATUSES:
                        break
                    status, guards = _cancel_aware_terminal_status(
                        terminal_row, effective_terminal_status
                    )
                    terminal_values = {
                        **base_terminal_values,
                        "status": status,
                        "completed_at": now,
                        "updated_at": now,
                    }
                    _merge_owed_failure_notice(
                        terminal_values,
                        conn=conn,
                        run_id=run_id,
                        run_type=terminal_row["run_type"],
                        status=status,
                        source_kind=terminal_row["source_kind"],
                        parent_run_id=terminal_row["parent_run_id"],
                        row_metadata_json=terminal_row["metadata_json"],
                        extra_metadata={
                            key: value
                            for key in (
                                "turn_id",
                                "turn_failure_notification",
                                TURN_PARTICIPANT_RUN_IDS_METADATA_KEY,
                                "interrupt_reason",
                            )
                            if provenance and (value := provenance.get(key)) is not None
                        }
                        or None,
                        now=now,
                    )
                    transition = conn.execute(
                        update(agent_runs)
                        .where(agent_runs.c.id == run_id)
                        .where(*guards)
                        .values(**terminal_values)
                    )
                    if transition.rowcount:
                        terminal_transition = True
                        break
                    if final_attempt:
                        break
                    terminal_row = (
                        conn.execute(select(agent_runs).where(agent_runs.c.id == run_id).limit(1))
                        .mappings()
                        .one()
                    )
                row = terminal_row
                if not terminal_transition:
                    # The row was already terminal, so the guarded UPDATE above
                    # matched nothing and ``result_text`` -- the one terminal
                    # result callbacks read -- would stay empty forever. Harness
                    # rows reach this state routinely: the scheduler settles a
                    # scheduled/watch run at dispatch, long before the agent's
                    # result is delivered. Backfill the text (and the error where
                    # none was recorded) with its own emptiness guard so a real
                    # terminal transition's values are never overwritten, and
                    # leave ``status`` / ``completed_at`` alone so settlement
                    # timing is unchanged.
                    stored_status = normalize_run_status(row["status"])
                    incoming_status = normalize_run_status(effective_terminal_status)
                    # Backfill only when the stored outcome and the delivered
                    # outcome AGREE. This repairs the case PR1 exists for -- a row
                    # the scheduler settled at dispatch, whose text never landed
                    # because the terminal UPDATE is scoped to queued|running --
                    # and refuses every disagreement.
                    #
                    # An earlier revision enumerated which pairs were unsafe
                    # (refuse cancellations; allow error only onto ``failed``).
                    # Review found two contradictions that enumeration missed, in
                    # both directions: a late failure landing on a ``succeeded``
                    # row, then a late success body landing on a swept ``failed``
                    # row. The second is the more instructive one -- the callback
                    # would have reported "the report, actually fine" for a run
                    # recorded as failed, because ``_build_callback_message``
                    # prefers ``result_text`` over the failure fallback.
                    #
                    # Equality is used instead of a longer list because it is
                    # total: it cannot miss a pair. A genuine outcome
                    # disagreement means the stored status is wrong, and settling
                    # the real terminal result is PR7's job -- PR1 must not paper
                    # over it by writing text that contradicts the status.
                    if stored_status == incoming_status:
                        delivery_evidence_merged = (
                            _merge_replayed_turn_delivery_evidence(
                                conn,
                                run_id=run_id,
                                row=terminal_row,
                                incoming_status=incoming_status,
                                provenance=provenance,
                                now=now,
                            )
                        )
                        if terminal_result_text.strip():
                            filled = conn.execute(
                                update(agent_runs)
                                .where(agent_runs.c.id == run_id)
                                .where(func.coalesce(agent_runs.c.result_text, "") == "")
                                .values(result_text=terminal_result_text, updated_at=now)
                            )
                            text_backfilled = bool(filled.rowcount)
                        if effective_terminal_error is not None:
                            filled_error = conn.execute(
                                update(agent_runs)
                                .where(agent_runs.c.id == run_id)
                                .where(func.coalesce(agent_runs.c.error, "") == "")
                                .values(error=str(effective_terminal_error), updated_at=now)
                            )
                            text_backfilled = text_backfilled or bool(filled_error.rowcount)

            if (
                payload_changed
                or terminal_transition
                or text_backfilled
                or delivery_evidence_merged
            ):
                row_to_publish = dict(
                    conn.execute(
                        select(agent_runs).where(agent_runs.c.id == run_id).limit(1)
                    ).mappings().one()
                )
                run_payload = self._run_from_row(row_to_publish)
            else:
                run_payload = self._run_from_row(row)
        if _conn is not None:
            _defer_run_rows_updated_from_connection(_conn, [row_to_publish])
        else:
            _publish_run_rows_updated([row_to_publish])
        return {
            "recorded": recorded,
            "terminal_transition": terminal_transition,
            # True when an already-terminal row was given its missing terminal
            # text/error. Distinct from ``terminal_transition`` on purpose: no
            # status changed, so callers must not read it as a settlement.
            "text_backfilled": text_backfilled,
            "delivery_evidence_merged": delivery_evidence_merged,
            "run": run_payload,
        }

    def record_turn_terminal_outputs(
        self,
        run_ids: Sequence[str],
        *,
        activity_session_ids: Sequence[str] = (),
        **kwargs: Any,
    ) -> list[str]:
        """``record_turn_run_outputs`` for a Turn's terminal result recorded off the
        controller loop: the Runs an open Activity blocks are re-read from the durable
        Activity rows inside the write's transaction, so an Activity that started or
        ended while the write waited for SQLite's writer is seen as committed (#2706).
        Returns the Runs whose terminal intent was deferred. ``activity_session_ids``
        names the Turn's Session, read with the Runs' own."""

        deferred: set[str] = set()
        self.record_turn_run_outputs(
            run_ids,
            _durable_activity_blockers=deferred,
            _activity_session_ids=activity_session_ids,
            **kwargs,
        )
        return sorted(deferred)

    @track_read_op("run_output_tx")
    def record_turn_run_outputs(
        self,
        run_ids: Sequence[str],
        *,
        output_id: str,
        text: str,
        message_id: str | None = None,
        sequence: int | None = None,
        provenance: Optional[dict[str, Any]] = None,
        terminal_status: Optional[str] = None,
        error: Optional[str] = None,
        deferred_run_ids: Sequence[str] = (),
        updated_at: Optional[str] = None,
        _durable_activity_blockers: Optional[set[str]] = None,
        _activity_session_ids: Sequence[str] = (),
    ) -> dict[str, dict[str, Any]]:
        """Record one Turn output across all participant Runs atomically.

        The fallback owner is a property of the whole failed Turn, not of any one
        Run write. Reserve SQLite's writer slot before reading participant state so
        cancellation cannot land after owner election but before a later participant
        is written with that owner's id.
        """

        from core import failure_notices

        normalized_run_ids = list(
            dict.fromkeys(
                run_id
                for value in run_ids
                if (run_id := str(value or "").strip())
            )
        )
        if not normalized_run_ids:
            return {}
        deferred_ids = {
            run_id
            for value in deferred_run_ids
            if (run_id := str(value or "").strip())
        }
        now = updated_at or _utc_now_iso()
        results: dict[str, dict[str, Any]] = {}
        with run_update_event_transaction(self.engine) as conn:
            reserve_write_lock(conn)
            if _durable_activity_blockers is not None and terminal_status:
                run_sessions = [
                    session_id
                    for batch in _id_batches(normalized_run_ids)
                    for session_id in conn.execute(
                        select(agent_runs.c.session_id).where(agent_runs.c.id.in_(batch))
                    ).scalars()
                ]
                deferred_ids |= _runs_blocked_by_live_activities(
                    conn, normalized_run_ids, {*_activity_session_ids, *run_sessions}
                )
                _durable_activity_blockers.update(deferred_ids)
            terminal_provenance = dict(provenance or {})
            notification = terminal_provenance.get("turn_failure_notification")
            current_owner = (
                str(notification.get("fallback_run_id") or "").strip()
                if isinstance(notification, dict)
                else ""
            )
            candidate_ids = [*normalized_run_ids]
            if current_owner and current_owner not in candidate_ids:
                candidate_ids.append(current_owner)
            rows: dict[str, Any] = {}
            for batch in _id_batches(candidate_ids):
                rows.update(
                    {
                        str(row["id"]): row
                        for row in conn.execute(
                            select(agent_runs).where(agent_runs.c.id.in_(batch))
                        ).mappings()
                    }
                )
            loaded_run_ids = [
                run_id for run_id in normalized_run_ids if run_id in rows
            ]
            runs = {
                run_id: self._run_from_row(row)
                for run_id, row in rows.items()
            }
            turn_id = str(terminal_provenance.get("turn_id") or "").strip()
            settles_failed_now = normalize_run_status(terminal_status) == "failed"
            if turn_id and terminal_status:
                from storage.message_deliveries import runs_carried_from_turn

                # A Turn whose end carried an input on does not end its Run, whatever
                # its output says, a steer accepted after it ended included (#4010 review).
                carried = runs_carried_from_turn(
                    conn, turn_id, rows.values(), terminal_provenance, predict=settles_failed_now,
                )
                terminal_provenance.pop("quota_candidate", None)
                loaded_run_ids = [run_id for run_id in loaded_run_ids if run_id not in carried]
                if _durable_activity_blockers is not None:
                    _durable_activity_blockers.difference_update(carried)
            # Project notice ownership in the same order as the terminal writes below.
            # A callback child whose earlier parent will acquire a notice is removed
            # before the remaining candidates use their stable lexical tie-breaker.
            same_batch_notice_owners: set[str] = set()
            eligible_run_ids: list[str] = []
            for run_id in loaded_run_ids:
                row = rows[run_id]
                parent_id = (
                    str(row["parent_run_id"] or "").strip()
                    if str(row["source_kind"] or "").strip() == "callback"
                    else ""
                )
                can_own = (
                    failure_notices.turn_fallback_owner_eligible(runs.get(run_id))
                    and _run_can_own_failure_notice(
                        conn,
                        row,
                        turn_id=turn_id,
                        will_settle_failed=(
                            settles_failed_now
                            and run_id not in deferred_ids
                            and normalize_run_status(runs[run_id].get("status"))
                            not in TERMINAL_RUN_STATUSES
                        ),
                    )
                    and parent_id not in same_batch_notice_owners
                )
                if can_own:
                    eligible_run_ids.append(run_id)
                    same_batch_notice_owners.add(run_id)
            eligible_run_ids.sort()
            immediate_owner_ids = [
                run_id for run_id in eligible_run_ids if run_id not in deferred_ids
            ]
            if isinstance(notification, dict):
                notification = dict(notification)
                if immediate_owner_ids:
                    if current_owner not in immediate_owner_ids:
                        notification["fallback_run_id"] = immediate_owner_ids[0]
                else:
                    # A deferred Run is still mutable: Stop can cancel it before its
                    # Activity releases terminal settlement. Electing it now makes
                    # already-terminal siblings permanently stand down for an owner
                    # that may never owe a notice. When every participant is deferred,
                    # the first Run that actually settles elects and propagates the
                    # owner under the settlement writer lock instead.
                    notification.pop("fallback_run_id", None)
                terminal_provenance["turn_failure_notification"] = notification

            if isinstance(notification, dict) and str(
                notification.get("failure_id") or ""
            ).strip():
                terminal_provenance[TURN_PARTICIPANT_RUN_IDS_METADATA_KEY] = list(
                    loaded_run_ids
                )

            deferred_metadata = {
                key: value
                for key in (
                    "turn_id",
                    "turn_failure_notification",
                    TURN_PARTICIPANT_RUN_IDS_METADATA_KEY,
                    "interrupt_reason",
                )
                if (value := terminal_provenance.get(key)) is not None
            }
            for run_id in loaded_run_ids:
                run = runs.get(run_id)
                if run is None or normalize_run_status(run.get("status")) == "canceled":
                    continue
                run_terminal_status = terminal_status
                if run_terminal_status and run_id in deferred_ids:
                    defer_kwargs: dict[str, Any] = {
                        "terminal_status": run_terminal_status,
                        "result_text": text,
                        "updated_at": now,
                        "_conn": conn,
                    }
                    if error is not None:
                        defer_kwargs["error"] = error
                    if deferred_metadata:
                        defer_kwargs["metadata"] = deferred_metadata
                    self.defer_run_terminal(run_id, **defer_kwargs)
                    run_terminal_status = None
                results[run_id] = self.record_run_output(
                    run_id,
                    output_id=output_id,
                    text=text,
                    message_id=message_id,
                    sequence=sequence,
                    provenance=terminal_provenance,
                    terminal_status=run_terminal_status,
                    error=error,
                    updated_at=now,
                    _conn=conn,
                )
        return results

    def reconcile_resultless_turn_failure_notices(
        self,
        run_ids: Sequence[str],
        *,
        turn_id: str,
        settled_by: str,
        updated_at: Optional[str] = None,
    ) -> list[str]:
        """Attach one exact Turn owner to legacy per-Run interruption notices.

        Releases before HFR-474 lost the notification contract from Run metadata,
        but accepted Delivery ownership still retained the exact Turn. Startup calls
        this before the notice lane activates. A sent notice is authoritative;
        otherwise one pending participant is elected deterministically. Notice state,
        attempts, errors, and retry timing remain unchanged.
        """

        from core import failure_notices

        normalized_turn_id = str(turn_id or "").strip()
        normalized_reason = str(settled_by or "").strip()
        normalized_run_ids = list(
            dict.fromkeys(
                run_id
                for value in run_ids
                if (run_id := str(value or "").strip())
            )
        )
        if not normalized_turn_id or not normalized_reason or not normalized_run_ids:
            return []

        now = updated_at or _utc_now_iso()
        changed_ids: list[str] = []
        with run_update_event_transaction(self.engine) as conn:
            reserve_write_lock(conn)
            rows: dict[str, Any] = {}
            for batch in _id_batches(normalized_run_ids):
                rows.update(
                    {
                        str(row["id"]): row
                        for row in conn.execute(
                            select(agent_runs).where(agent_runs.c.id.in_(batch))
                        ).mappings()
                    }
                )
            participant_ids = [
                run_id for run_id in normalized_run_ids if run_id in rows
            ]
            notice_rows: dict[str, tuple[Any, dict[str, Any], dict[str, Any]]] = {}
            for run_id in participant_ids:
                row = rows[run_id]
                if normalize_run_status(row["status"]) != "failed":
                    continue
                metadata = _decoded_failure_notice_metadata(row["metadata_json"])
                if metadata is None:
                    continue
                notice = metadata.get(OWED_FAILURE_NOTICE_KEY)
                if not isinstance(notice, dict) or notice.get("state") not in {
                    NOTICE_PENDING,
                    NOTICE_SENT,
                }:
                    continue
                notice_turn_id = failure_notices.notice_turn_id(notice)
                if notice_turn_id and notice_turn_id != normalized_turn_id:
                    continue
                reason = str(
                    notice.get("interrupt_reason")
                    or metadata.get("interrupt_reason")
                    or ""
                ).strip()
                if reason != normalized_reason:
                    continue
                notice_rows[run_id] = (row, metadata, dict(notice))
            if not notice_rows:
                return []

            ordered_ids = sorted(
                notice_rows,
                key=lambda run_id: (
                    str(notice_rows[run_id][0]["created_at"] or ""),
                    run_id,
                ),
            )
            sent_ids = [
                run_id
                for run_id in ordered_ids
                if notice_rows[run_id][2].get("state") == NOTICE_SENT
            ]
            pending_ids = [
                run_id
                for run_id in ordered_ids
                if notice_rows[run_id][2].get("state") == NOTICE_PENDING
            ]
            existing_owner = ""
            for run_id in ordered_ids:
                _row, metadata, notice = notice_rows[run_id]
                notification = metadata.get("turn_failure_notification")
                notification = notification if isinstance(notification, dict) else {}
                candidate = str(
                    notification.get("fallback_run_id")
                    or notice.get("turn_fallback_run_id")
                    or ""
                ).strip()
                if candidate in notice_rows:
                    existing_owner = candidate
                    break

            if sent_ids:
                owner_id = sent_ids[0]
            elif existing_owner in pending_ids:
                owner_id = existing_owner
            else:
                owner_id = next(
                    (
                        run_id
                        for run_id in pending_ids
                        if not _callback_parent_owns_failure_notice(
                            conn,
                            source_kind=notice_rows[run_id][0]["source_kind"],
                            parent_run_id=notice_rows[run_id][0]["parent_run_id"],
                        )
                    ),
                    pending_ids[0] if pending_ids else "",
                )
            if not owner_id:
                return []

            delivered = bool(sent_ids)
            ack_evidence = None
            if sent_ids:
                evidence_values = [
                    str(notice_rows[run_id][2].get("ack_evidence") or "")
                    for run_id in sent_ids
                ]
                ack_evidence = max(
                    evidence_values,
                    key=lambda value: _ACK_EVIDENCE_PRIORITY.get(value, 0),
                ) or None
            failure_id = f"turn:{normalized_turn_id}"
            notification: dict[str, Any] = {
                "failure_id": failure_id,
                "delivered": delivered,
                "fallback_run_id": owner_id,
            }
            if ack_evidence:
                notification["ack_evidence"] = ack_evidence

            for run_id in ordered_ids:
                _row, metadata, notice = notice_rows[run_id]
                updated_metadata = dict(metadata)
                updated_notice = dict(notice)
                updated_metadata["turn_id"] = normalized_turn_id
                updated_metadata["turn_failure_notification"] = dict(notification)
                updated_notice.update(
                    {
                        "failure_id": failure_id,
                        "turn_id": normalized_turn_id,
                        "turn_notification_delivered": delivered,
                        "turn_notification_ack_evidence": ack_evidence,
                        "turn_fallback_run_id": owner_id,
                        TURN_PARTICIPANT_RUN_IDS_METADATA_KEY: participant_ids,
                    }
                )
                updated_metadata[OWED_FAILURE_NOTICE_KEY] = updated_notice
                if updated_metadata == metadata:
                    continue
                conn.execute(
                    update(agent_runs)
                    .where(agent_runs.c.id == run_id)
                    .values(
                        metadata_json=_json_dumps(updated_metadata),
                        updated_at=now,
                    )
                )
                changed_ids.append(run_id)
            _defer_run_ids_updated_from_connection(conn, changed_ids)
        return changed_ids

    def settle_run_terminal(
        self,
        run_id: str,
        *,
        terminal_status: str,
        error: Optional[str] = None,
        result_text: Optional[str] = None,
        metadata: Optional[dict[str, Any]] = None,
        updated_at: Optional[str] = None,
        task_id: Optional[str] = None,
        session_key: Optional[str] = None,
        session_id: Optional[str] = None,
        exit_code: Optional[int] = None,
        stdout: Optional[str] = None,
        stderr: Optional[str] = None,
        retry_busy: bool = False,
    ) -> Optional[str]:
        """Terminalize a non-terminal run in one guarded write.

        This is the settlement writer for a turn that ended WITHOUT the backend
        emitting a terminal result (see ``docs/plans/agent-run-zombie-settlement.md``).
        Unlike ``update_run_status`` — whose UPDATE has no status predicate and would
        clobber a row another actor already settled — the UPDATE here is scoped to
        ``queued|running``, so a concurrent ``vibe runs cancel`` that lands first wins
        and this call becomes a no-op.

        ``cancel_requested`` is read inside the same transaction: a run the user asked
        to cancel settles ``canceled``, never ``failed``, without needing a second
        write. Rows carrying a deferred terminal intent are left alone — the Activity
        lifecycle owns those.

        ``task_id`` / ``session_key`` / ``session_id`` are the identity columns the
        claimed-request completion resolves late (a ``scheduled`` row learns its real
        target only once the task definition has been read). They are facts about
        WHICH conversation the run belongs to, not claims about its outcome, so they
        are written whether or not the status transition lands — otherwise routing
        the completion through this guarded writer would lose them on exactly the
        rows another actor settled first.

        ``exit_code`` / ``stdout`` / ``stderr`` are the opposite kind of value: a
        command run's OUTCOME. They ride the guarded transition alongside ``error``,
        so a run another actor already settled -- a ``vibe runs cancel`` that won the
        race, say -- does not have its terminal story overwritten by the losing fire's
        output.

        Returns the terminal status actually written, or ``None`` when nothing was
        written (already terminal, deferred, or missing).
        """

        now = updated_at or _utc_now_iso()

        def write(conn: Any) -> Optional[str]:
            written_status: Optional[str] = None
            row = conn.execute(
                select(agent_runs).where(agent_runs.c.id == run_id).limit(1)
            ).mappings().first()
            if not row:
                return None
            identity: dict[str, Any] = {}
            if task_id is not None:
                identity["definition_id"] = task_id
            if session_key is not None:
                identity["legacy_session_key"] = session_key
            if session_id is not None:
                require_runnable_session(session_id)
                identity["session_id"] = session_id
            if identity:
                conn.execute(
                    update(agent_runs)
                    .where(agent_runs.c.id == run_id)
                    .values(**identity, updated_at=now)
                )
            # ONE re-read on a refused write, never a loop, for the reason
            # ``cancel_not_requested`` gives: refusing the write is only half the fix,
            # because a run left ``running`` with nothing to settle it is the zombie
            # this writer exists to prevent. The second pass re-decides from the row as
            # it now stands, which is where the cancel is visible, so it writes
            # ``canceled`` rather than being refused again.
            for final_attempt in (False, True):
                if row is None:
                    break
                if normalize_run_status(row["status"]) in TERMINAL_RUN_STATUSES:
                    return None
                result_payload = _json_loads(row["result_payload_json"], {})
                if isinstance(result_payload, dict) and result_payload.get("deferred_terminal_status"):
                    # The Activity lifecycle already owns this row's terminal state.
                    return None
                status, guards = _cancel_aware_terminal_status(row, terminal_status)
                values: dict[str, Any] = {
                    "status": status,
                    "completed_at": now,
                    "updated_at": now,
                }
                if error is not None:
                    values["error"] = str(error)
                if result_text is not None:
                    values["result_text"] = str(result_text)
                if exit_code is not None:
                    values["exit_code"] = int(exit_code)
                if stdout is not None:
                    values["stdout"] = str(stdout)
                if stderr is not None:
                    values["stderr"] = str(stderr)
                _merge_owed_failure_notice(
                    values,
                    conn=conn,
                    run_id=run_id,
                    run_type=row["run_type"],
                    status=status,
                    source_kind=row["source_kind"],
                    parent_run_id=row["parent_run_id"],
                    row_metadata_json=row["metadata_json"],
                    extra_metadata=metadata or None,
                    now=now,
                )
                # ``_cancel_aware_terminal_status`` re-asserts the cancellation fact
                # this branch read. A running cancel changes only the flag, so a status
                # predicate alone cannot stop a stale failure from overwriting Stop.
                transition = conn.execute(
                    update(agent_runs).where(agent_runs.c.id == run_id).where(*guards).values(**values)
                )
                if transition.rowcount:
                    written_status = status
                    if status == "succeeded" and row["run_type"] == "scheduled" and exit_code == 0:
                        # Clear only the incident that named this fire as a possible
                        # recovery. A canceled/losing settle or an older Run cannot
                        # erase another fire's evidence; both writes roll back together.
                        incident = command_failure_incidents
                        conn.execute(incident.delete().where(
                            incident.c.definition_id == row["definition_id"],
                            incident.c.recovery_fire_id == run_id,
                        ))
                    _defer_run_ids_updated_from_connection(conn, [run_id])
                    break
                if final_attempt:
                    break
                row = (
                    conn.execute(select(agent_runs).where(agent_runs.c.id == run_id).limit(1))
                    .mappings()
                    .first()
                )
            return written_status

        return _retry_run_update_write(self.engine, write, retry_busy=retry_busy)

    def defer_run_terminal(
        self,
        run_id: str,
        *,
        terminal_status: str,
        error: Optional[str] = None,
        result_text: Optional[str] = None,
        metadata: Optional[dict[str, Any]] = None,
        updated_at: Optional[str] = None,
        amend_only: bool = False,
        _conn: Any = None,
    ) -> bool:
        """Remember a terminal intent and its evidence while an Activity blocks it.

        ``amend_only`` adds to an intent the Run's Turn already recorded and does
        nothing when there is none: an owned Activity that ends while its Turn is
        still running is a step the Agent sees and answers in that Turn, so the
        Turn's own terminal decides the Run.
        """

        now = updated_at or _utc_now_iso()
        row_to_publish = None
        transaction = nullcontext(_conn) if _conn is not None else self.engine.begin()
        with transaction as conn:
            row = conn.execute(
                select(agent_runs).where(agent_runs.c.id == run_id).limit(1)
            ).mappings().first()
            if not row or normalize_run_status(row["status"]) in TERMINAL_RUN_STATUSES:
                return False
            result_payload = _json_loads(row["result_payload_json"], {})
            if not isinstance(result_payload, dict):
                result_payload = {}
            if amend_only and not result_payload.get("deferred_terminal_status"):
                return False
            normalized = _stronger_terminal_status(
                result_payload.get("deferred_terminal_status"),
                terminal_status,
            )
            status_changed = result_payload.get("deferred_terminal_status") != normalized
            error_text = str(error) if error is not None else None
            error_changed = bool(
                error_text is not None
                and not result_payload.get("deferred_terminal_error")
            )
            deferred_result_text = str(result_text) if result_text is not None else None
            result_text_changed = bool(
                deferred_result_text is not None
                and result_payload.get("deferred_terminal_result_text") != deferred_result_text
            )
            deferred_metadata = dict(metadata) if isinstance(metadata, dict) else None
            metadata_changed = bool(
                deferred_metadata is not None
                and result_payload.get(DEFERRED_TERMINAL_METADATA_KEY) != deferred_metadata
            )
            if (
                not status_changed
                and not error_changed
                and not result_text_changed
                and not metadata_changed
            ):
                return False
            result_payload["deferred_terminal_status"] = normalized
            if error_changed:
                result_payload["deferred_terminal_error"] = error_text
            if result_text_changed:
                result_payload["deferred_terminal_result_text"] = deferred_result_text
            if metadata_changed:
                result_payload[DEFERRED_TERMINAL_METADATA_KEY] = deferred_metadata
            conn.execute(
                update(agent_runs)
                .where(agent_runs.c.id == run_id)
                .values(
                    result_payload_json=_json_dumps(result_payload),
                    updated_at=now,
                )
            )
            row_to_publish = dict(
                conn.execute(
                    select(agent_runs).where(agent_runs.c.id == run_id).limit(1)
                ).mappings().one()
            )
        if _conn is not None:
            _defer_run_rows_updated_from_connection(_conn, [row_to_publish])
        else:
            _publish_run_rows_updated([row_to_publish])
        return True

    def settle_deferred_run(
        self,
        run_id: str,
        *,
        terminal_status: Optional[str] = None,
        error: Optional[str] = None,
        interrupt_reason: Optional[str] = None,
        cancellation_error: Optional[str] = None,
        updated_at: Optional[str] = None,
    ) -> bool:
        """Apply one stored terminal intent after owned Activities become terminal.

        ``interrupt_reason`` names the infrastructure event that ended the owning
        Activity. It is recorded only when ``error`` is the Run's explanation, so
        an earlier deferred failure keeps its own cause. A cancellation that wins
        the race settles the Run as the user's stop, with ``cancellation_error``,
        whatever was recorded before it.
        """

        now = updated_at or _utc_now_iso()
        row_to_publish = None
        participant_rows_to_publish: list[dict[str, Any]] = []
        transitioned = False
        with self.engine.begin() as conn:
            # Deferred Runs from one Turn can be released by independent Activity
            # completions. Own SQLite's writer slot before reading either the Run
            # or its current fallback owner so election, settlement, and sibling
            # propagation observe one serialized snapshot.
            reserve_write_lock(conn)
            row = conn.execute(
                select(agent_runs).where(agent_runs.c.id == run_id).limit(1)
            ).mappings().first()
            if not row:
                return False
            # A deferred failure is still subordinate to Stop. Re-decide once when
            # the cancellation CAS loses so a running row becomes canceled instead
            # of remaining a zombie or receiving a false failure notice.
            for final_attempt in (False, True):
                if normalize_run_status(row["status"]) in TERMINAL_RUN_STATUSES:
                    break
                result_payload = _json_loads(row["result_payload_json"], {})
                if not isinstance(result_payload, dict):
                    break
                deferred_status = str(
                    result_payload.get("deferred_terminal_status") or ""
                ).strip()
                if not deferred_status:
                    break
                result_payload.pop("deferred_terminal_status", None)
                deferred_error = result_payload.pop("deferred_terminal_error", None)
                deferred_result_text = result_payload.pop(
                    "deferred_terminal_result_text", None
                )
                deferred_metadata = result_payload.pop(
                    DEFERRED_TERMINAL_METADATA_KEY, None
                )
                requested_status = (
                    _stronger_terminal_status(deferred_status, terminal_status)
                    if terminal_status
                    else normalize_run_status(deferred_status)
                )
                status, guards = _cancel_aware_terminal_status(row, requested_status)
                participant_ids: list[str] = []
                fallback_owner = ""
                notice_metadata = (
                    dict(deferred_metadata)
                    if isinstance(deferred_metadata, dict)
                    else None
                )
                if notice_metadata is not None:
                    raw_participant_ids = notice_metadata.get(
                        TURN_PARTICIPANT_RUN_IDS_METADATA_KEY, []
                    )
                    participant_ids = list(
                        dict.fromkeys(
                            participant_id
                            for value in (
                                raw_participant_ids
                                if isinstance(raw_participant_ids, list)
                                else []
                            )
                            if (participant_id := str(value or "").strip())
                        )
                    )
                if status == "failed" and notice_metadata is not None:
                    turn_id = str(notice_metadata.get("turn_id") or "").strip()
                    notification = notice_metadata.get("turn_failure_notification")
                    if turn_id and isinstance(notification, dict):
                        notification = dict(notification)
                        fallback_owner = str(
                            notification.get("fallback_run_id") or ""
                        ).strip()
                        current_can_own = _run_can_own_failure_notice(
                            conn,
                            row,
                            turn_id=turn_id,
                            will_settle_failed=True,
                        )
                        owner_has_notice = (
                            fallback_owner == run_id and current_can_own
                        )
                        if fallback_owner and fallback_owner != run_id:
                            owner_row = conn.execute(
                                select(agent_runs)
                                .where(agent_runs.c.id == fallback_owner)
                                .limit(1)
                            ).mappings().first()
                            owner_metadata = (
                                _json_loads(owner_row["metadata_json"], {})
                                if owner_row is not None
                                else {}
                            )
                            owner_notice = (
                                owner_metadata.get(OWED_FAILURE_NOTICE_KEY)
                                if isinstance(owner_metadata, dict)
                                else None
                            )
                            owner_has_notice = bool(
                                owner_row is not None
                                and normalize_run_status(owner_row["status"]) == "failed"
                                and isinstance(owner_notice, dict)
                                and str(owner_notice.get("turn_id") or "").strip()
                                == turn_id
                            )
                        if not owner_has_notice:
                            if current_can_own:
                                fallback_owner = run_id
                                notification["fallback_run_id"] = fallback_owner
                            else:
                                fallback_owner = ""
                                notification.pop("fallback_run_id", None)
                        notice_metadata["turn_failure_notification"] = notification
                values: dict[str, Any] = {
                    "status": status,
                    "completed_at": now,
                    "updated_at": now,
                    "result_payload_json": _json_dumps(result_payload),
                }
                effective_error = deferred_error if deferred_error is not None else error
                effective_reason = None
                if interrupt_reason:
                    if status == "canceled":
                        # The user's cancellation won: it is the Run's outcome
                        # whatever failure was recorded before it.
                        effective_reason = "stopped"
                        if cancellation_error is not None:
                            effective_error = cancellation_error
                    elif deferred_error is None:
                        effective_reason = interrupt_reason
                if effective_error is not None:
                    values["error"] = str(effective_error)
                if deferred_result_text is not None:
                    values["result_text"] = str(deferred_result_text)
                _merge_owed_failure_notice(
                    values,
                    conn=conn,
                    run_id=run_id,
                    run_type=row["run_type"],
                    status=status,
                    source_kind=row["source_kind"],
                    parent_run_id=row["parent_run_id"],
                    row_metadata_json=row["metadata_json"],
                    extra_metadata=(
                        {**(notice_metadata or {}), "interrupt_reason": effective_reason}
                        if effective_reason
                        else notice_metadata
                    ),
                    now=now,
                )
                transition = conn.execute(
                    update(agent_runs)
                    .where(agent_runs.c.id == run_id)
                    .where(*guards)
                    .values(**values)
                )
                if transition.rowcount:
                    transitioned = True
                    if fallback_owner and participant_ids:
                        turn_id = str((notice_metadata or {}).get("turn_id") or "").strip()
                        for participant_id in participant_ids:
                            if participant_id == run_id:
                                continue
                            participant_row = conn.execute(
                                select(agent_runs)
                                .where(agent_runs.c.id == participant_id)
                                .limit(1)
                            ).mappings().first()
                            if (
                                participant_row is None
                                or normalize_run_status(participant_row["status"])
                                in TERMINAL_RUN_STATUSES
                            ):
                                continue
                            participant_payload = _json_loads(
                                participant_row["result_payload_json"], {}
                            )
                            if not isinstance(participant_payload, dict):
                                continue
                            participant_metadata = participant_payload.get(
                                DEFERRED_TERMINAL_METADATA_KEY
                            )
                            if not isinstance(participant_metadata, dict) or str(
                                participant_metadata.get("turn_id") or ""
                            ).strip() != turn_id:
                                continue
                            participant_notification = participant_metadata.get(
                                "turn_failure_notification"
                            )
                            if not isinstance(participant_notification, dict):
                                continue
                            participant_notification = dict(participant_notification)
                            if (
                                str(
                                    participant_notification.get("fallback_run_id")
                                    or ""
                                ).strip()
                                == fallback_owner
                            ):
                                continue
                            participant_notification["fallback_run_id"] = fallback_owner
                            participant_metadata = dict(participant_metadata)
                            participant_metadata["turn_failure_notification"] = (
                                participant_notification
                            )
                            participant_payload[DEFERRED_TERMINAL_METADATA_KEY] = (
                                participant_metadata
                            )
                            conn.execute(
                                update(agent_runs)
                                .where(agent_runs.c.id == participant_id)
                                .values(
                                    result_payload_json=_json_dumps(participant_payload),
                                    updated_at=now,
                                )
                            )
                            participant_rows_to_publish.append(
                                dict(
                                    conn.execute(
                                        select(agent_runs)
                                        .where(agent_runs.c.id == participant_id)
                                        .limit(1)
                                    ).mappings().one()
                                )
                            )
                    row_to_publish = dict(
                        conn.execute(
                            select(agent_runs).where(agent_runs.c.id == run_id).limit(1)
                        ).mappings().one()
                    )
                    break
                if final_attempt:
                    break
                row = (
                    conn.execute(select(agent_runs).where(agent_runs.c.id == run_id).limit(1))
                    .mappings()
                    .first()
                )
                if row is None:
                    break
        _publish_run_rows_updated([row_to_publish, *participant_rows_to_publish])
        return transitioned

    def find_escalation_run(self, *, parent_run_id: str) -> Optional[dict[str, Any]]:
        """Return the escalation Run one failed command fire queued.

        ``run_type`` plus ``parent_run_id`` is the durable linkage: the escalation is
        inserted by the stamp transaction carrying both, so it is findable from the fire
        even by a caller that never saw the enqueue -- a settlement reached through a
        ``CancelledError``, or a later pass entirely.
        """

        with self.engine.connect() as conn:
            row = conn.execute(
                select(agent_runs)
                .where(agent_runs.c.run_type == "task_escalation")
                .where(agent_runs.c.parent_run_id == parent_run_id)
                .order_by(agent_runs.c.created_at, agent_runs.c.id)
                .limit(1)
            ).mappings().first()
            return self._run_from_row(row) if row else None

    def find_callback_run(
        self,
        *,
        parent_run_id: str,
        source_actor: str,
        terminal_turn_id: Optional[str] = None,
        callback_session_id: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        """Return the callback Run referenced by one parent callback ledger."""

        with self.engine.connect() as conn:
            callback_run_id = conn.execute(
                select(agent_runs.c.callback_run_id)
                .where(agent_runs.c.id == parent_run_id)
                .limit(1)
            ).scalar_one_or_none()
            if callback_run_id:
                row = conn.execute(
                    select(agent_runs)
                    .where(agent_runs.c.id == callback_run_id)
                    .where(agent_runs.c.run_type == "agent_run")
                    .where(agent_runs.c.source_kind == "callback")
                    .limit(1)
                ).mappings().first()
                if row is not None:
                    return self._run_from_row(row)
            normalized_turn_id = str(terminal_turn_id or "").strip()
            normalized_session_id = str(callback_session_id or "").strip()
            if normalized_turn_id and normalized_session_id:
                row = conn.execute(
                    select(agent_runs)
                    .where(agent_runs.c.run_type == "agent_run")
                    .where(agent_runs.c.source_kind == "callback")
                    .where(agent_runs.c.callback_terminal_turn_id == normalized_turn_id)
                    .where(agent_runs.c.session_id == normalized_session_id)
                    .order_by(agent_runs.c.created_at, agent_runs.c.id)
                    .limit(1)
                ).mappings().first()
                if row is not None:
                    return self._run_from_row(row)
            row = conn.execute(
                select(agent_runs)
                .where(agent_runs.c.run_type == "agent_run")
                .where(agent_runs.c.source_kind == "callback")
                .where(agent_runs.c.parent_run_id == parent_run_id)
                .where(agent_runs.c.source_actor == source_actor)
                .order_by(agent_runs.c.created_at, agent_runs.c.id)
                .limit(1)
            ).mappings().first()
            return self._run_from_row(row) if row else None

    def recover_processing_runs(
        self,
        *,
        interruption_error: str,
        interrupt_reason: str,
        cancellation_error: str,
    ) -> None:
        """Settle every run a dead service left ``running``, except live workers.

        A run that STILL CARRIES a ``command_worker`` record is left alone: that
        record is readable only while the row is ``running``, so settling it here
        would strip a surviving orphan's only durable name, and no later start could
        find that process even in principle.

        THE ROW ITSELF IS THE PREDICATE, not a set passed in by the caller. The
        recovery pass runs after ``_reap_orphaned_command_workers``, which decides
        each worker's fate by WRITING it -- cleared once the process is proven dead
        or the retries are spent, re-stamped while it may still be running -- so the
        surviving record is already the answer, read here inside the very transaction
        that would otherwise settle the row. Asking a separate query instead made a
        momentary read failure ("I could not enumerate") mean "there is nothing to
        protect", which is the one mistake whose damage cannot be undone.
        """

        with run_update_event_transaction(self.engine) as conn:
            now = _utc_now_iso()
            rows = list(
                conn.execute(
                    select(agent_runs)
                    .where(agent_runs.c.status.in_(_status_query_values("running")))
                    .where(agent_runs.c.run_type != "watch_runtime")
                    .where(agent_runs.c.delivery_id.is_(None))
                ).mappings()
            )
            requeued_ids: list[str] = []
            terminal_ids: list[str] = []
            for row in rows:
                result_payload = _json_loads(row["result_payload_json"], {})
                if isinstance(result_payload, dict) and result_payload.get(
                    "deferred_terminal_status"
                ):
                    continue
                run_id = str(row["id"])
                row_metadata = _json_loads(row["metadata_json"], {})
                if isinstance(row_metadata, dict) and row_metadata.get(
                    COMMAND_WORKER_METADATA_KEY
                ):
                    continue
                if row["pid"] is None:
                    requeued_ids.append(run_id)
                    continue
                # Session admission reserves and binds the Delivery in one writer.
                safe_claim = (row['started_at'] and isinstance(row_metadata, dict)
                              and row_metadata.get('task_delivery_claim') == row['started_at']
                              and COMMAND_SNAPSHOT_METADATA_KEY not in row_metadata
                              and 'delivery_outcome' not in row_metadata and OWED_FAILURE_NOTICE_KEY not in row_metadata)
                task_claim = safe_claim and row['run_type'] == 'scheduled' and row['source_kind'] == 'scheduler'
                if (safe_claim and row['run_type'] == 'agent_run' and row['source_kind'] in ('agent', 'cli')
                        and row_metadata.get('message_number')):
                    # Only the intact, unanswered letter admits the same Run again.
                    reserve_write_lock(conn)
                    task_claim = conn.exec_driver_sql("""SELECT m.number FROM agent_messages m
                        JOIN agent_sessions s ON s.id=m.receiver_session_id AND s.status='active'
                        JOIN agent_runs r ON r.id=m.run_id AND r.session_id=m.receiver_session_id
                        WHERE m.run_id=? AND r.source_actor IS m.sender_session_id AND m.held_state IS NULL
                          AND NOT EXISTS (SELECT 1 FROM agent_messages WHERE answers=m.number)""",
                        (run_id,)).scalar_one_or_none() == row_metadata['message_number']
                # An executing Watch report without a Delivery hasn't crossed
                # Session admission either. Never re-run the waiter or a canceled Run.
                watch_report = is_watch_failure_report(row['run_type'], row_metadata) and row['session_id']
                if (task_claim or watch_report) and not row['cancel_requested']:
                    proof = (agent_runs.c.started_at == row['started_at'], agent_runs.c.metadata_json == row['metadata_json']) if task_claim else ()
                    changes = {'metadata_json': func.json_remove(agent_runs.c.metadata_json, '$.task_delivery_claim')} if task_claim else {}
                    resumed = conn.execute(
                        update(agent_runs).where(
                            agent_runs.c.id == run_id, agent_runs.c.pid == row["pid"],
                            agent_runs.c.status.in_(_status_query_values("running")),
                            agent_runs.c.delivery_id.is_(None), cancel_not_requested(), *proof,
                        ).values(status="queued", started_at=None, pid=None, updated_at=now, **changes)
                    )
                    if resumed.rowcount:
                        _defer_run_ids_updated_from_connection(conn, [run_id])
                    continue
                status, guards = _cancel_aware_terminal_status(row, "failed")
                effective_error = (
                    cancellation_error if status == "canceled" else interruption_error
                )
                effective_reason = (
                    "stopped" if status == "canceled" else interrupt_reason
                )
                values: dict[str, Any] = {
                    "status": status,
                    "completed_at": now,
                    "updated_at": now,
                    "error": effective_error,
                    "pid": None,
                }
                _merge_owed_failure_notice(
                    values,
                    conn=conn,
                    run_id=run_id,
                    run_type=row["run_type"],
                    status=status,
                    source_kind=row["source_kind"],
                    parent_run_id=row["parent_run_id"],
                    row_metadata_json=row["metadata_json"],
                    extra_metadata={
                        "ok": False,
                        "interrupt_reason": effective_reason,
                    },
                    now=now,
                )
                transition = conn.execute(
                    update(agent_runs)
                    .where(agent_runs.c.id == run_id)
                    .where(agent_runs.c.pid == row["pid"])
                    .where(*guards)
                    .values(**values)
                )
                if not transition.rowcount:
                    # The attempted UPDATE now holds the writer. Revisit only
                    # changed documents for this same claim: a new worker must
                    # survive, but unrelated metadata must not strand the run.
                    current = conn.execute(select(agent_runs).where(
                        agent_runs.c.id == run_id,
                        agent_runs.c.status.in_(_status_query_values("running")),
                        agent_runs.c.delivery_id.is_(None),
                        agent_runs.c.pid == row["pid"],
                        agent_runs.c.started_at.is_(row["started_at"]),
                        agent_runs.c.metadata_json.is_not(row["metadata_json"]),
                    )).mappings().first()
                    if current is not None:
                        rows.append(current)
                    continue
                terminal_ids.append(run_id)

                definition_id = str(row["definition_id"] or "").strip()
                if not definition_id:
                    continue
                definition = conn.execute(
                    select(run_definitions)
                    .where(run_definitions.c.id == definition_id)
                    .where(run_definitions.c.deleted_at.is_(None))
                    .limit(1)
                ).mappings().first()
                if definition is None:
                    continue
                run_session_id = str(row["session_id"] or "").strip() or None
                definition_policy = definition["session_policy"]
                definition_session_id = (
                    str(_definition_binding_value(definition_policy, definition["session_id"]) or "").strip() or None
                )
                run_session_key = (
                    str(row["legacy_session_key"] or "").strip() or None
                )
                definition_session_key = (
                    str(_definition_binding_value(definition_policy, definition["legacy_session_key"]) or "").strip() or None
                )
                if (
                    definition_session_id != run_session_id
                    or definition_session_key != run_session_key
                ):
                    continue
                expectation = DefinitionWriteExpectation.from_read(
                    session_id=definition_session_id,
                    enabled=definition["enabled"],
                    deleted_at=definition["deleted_at"],
                    metadata=_json_loads(definition["metadata_json"], {}),
                )
                definition_values: dict[str, Any] = {
                    "last_run_at": now,
                    "last_error": effective_error,
                    "updated_at": now,
                }
                if (
                    str(definition["definition_type"] or "") == "scheduled"
                    and str(definition["schedule_type"] or "") == "at"
                    and str(row["source_kind"] or "") == "scheduler"
                ):
                    definition_values["enabled"] = 0
                conn.execute(
                    update(run_definitions)
                    .where(run_definitions.c.id == definition_id)
                    .where(*definition_state_unchanged(expectation))
                    .where(
                        unchanged_text(
                            definition_binding_column(run_definitions.c.legacy_session_key),
                            definition_session_key,
                        )
                    )
                    .where(
                        run_definitions.c.definition_type
                        == definition["definition_type"]
                    )
                    .where(
                        unchanged_text(
                            run_definitions.c.schedule_type,
                            definition["schedule_type"],
                        )
                    )
                    .values(**definition_values)
                )
            if requeued_ids:
                conn.execute(
                    update(agent_runs)
                    .where(agent_runs.c.id.in_(requeued_ids))
                    .where(agent_runs.c.status.in_(_status_query_values("running")))
                    .where(agent_runs.c.pid.is_(None))
                    .values(status="queued", started_at=None, pid=None, updated_at=now)
                )
            _defer_run_ids_updated_from_connection(
                conn,
                terminal_ids + requeued_ids,
            )

    def record_run_skip_reason(self, run_id: str, *, reason: str, at: Optional[str] = None) -> bool:
        """Record WHY the drain deferred a queued run — only when it changes.

        The sweep must not guess why a row sat in ``queued``, so the drain records it.
        The subtlety is that this write cannot be tick-triggered.
        ``ScheduledTaskService._watch_store`` decides whether to drain from
        ``maybe_reload()`` → ``SqliteInvalidationProbe.has_external_write()``, which
        bumps on *any* write to the DB file — including ours. Stamping on every drain
        pass would therefore self-sustain a write → reload → re-drain → write loop for
        as long as a transport stayed down.

        So the write is transition-triggered: if the stored reason already matches,
        nothing is written and the probe stays quiet. A permanently unavailable
        transport costs exactly one write, ever. ``last_skip_at`` consequently means
        "when this reason started", which is more useful than a refreshed timestamp.

        Deliberately NOT wrapped in ``run_update_event_transaction``: this is
        diagnostic metadata, not a state change worth an SSE frame. ``updated_at`` is
        left alone too — bumping it would make a stranded row look freshly touched and
        would defeat the hold TTL, which reads exactly that column.

        Returns ``True`` when a write actually happened.
        """

        instant = at or _utc_now_iso()
        raw_metadata = func.coalesce(agent_runs.c.metadata_json, "{}")
        metadata = case(
            (func.json_valid(raw_metadata) == 1, raw_metadata),
            else_=literal("{}"),
        )
        with self.engine.begin() as conn:
            result = conn.execute(
                update(agent_runs)
                .where(agent_runs.c.id == run_id)
                .where(agent_runs.c.status.in_(_status_query_values("queued")))
                .where(
                    cast(
                        func.coalesce(
                            func.json_extract(metadata, "$.last_skip_reason"), ""
                        ),
                        Text,
                    )
                    != reason
                )
                .values(
                    metadata_json=func.json_set(
                        metadata,
                        "$.last_skip_reason",
                        reason,
                        "$.last_skip_at",
                        instant,
                    )
                )
            )
        return bool(result.rowcount)

    def _clear_transport_skip_evidence(self, run_ids: set[str]) -> int:
        """Forget a ``transport_unavailable`` stamp whose outage has demonstrably ended.

        Counterpart to :meth:`record_run_skip_reason`, with the same two properties
        that keep it from feeding the drain loop: it is TRANSITION-triggered (after the
        clear there is no reason left to match, so a still-deliverable row costs zero
        writes on every later sweep), and it leaves ``updated_at`` alone so a queue hold
        keeps aging from its own clock.

        Scoped to the transport reason on purpose: another writer's reason is not ours
        to erase, and a row re-stamped between the select and here is left as it is —
        it will be reconsidered, with a fresh ``last_skip_at``, next sweep.
        """

        normalized_ids = sorted({str(run_id) for run_id in run_ids if str(run_id).strip()})
        if not normalized_ids:
            return 0
        raw_metadata = func.coalesce(agent_runs.c.metadata_json, "{}")
        metadata = case(
            (func.json_valid(raw_metadata) == 1, raw_metadata),
            else_=literal("{}"),
        )
        with self.engine.begin() as conn:
            result = conn.execute(
                update(agent_runs)
                .where(agent_runs.c.id.in_(normalized_ids))
                .where(agent_runs.c.status.in_(_status_query_values("queued")))
                .where(
                    cast(func.json_extract(metadata, "$.last_skip_reason"), Text)
                    == SKIP_REASON_TRANSPORT_UNAVAILABLE
                )
                .values(
                    metadata_json=func.json_remove(
                        metadata,
                        "$.last_skip_reason",
                        "$.last_skip_at",
                    )
                )
            )
        cleared = int(result.rowcount or 0)
        if cleared:
            logger.debug("Cleared recovered transport skip evidence on %s harness run(s)", cleared)
        return cleared

    def sweep_stale_runs(
        self,
        *,
        owned_run_ids: set[str],
        error_texts: dict[str, str],
        deliverable_run_ids: Optional[set[str]] = None,
        now: Optional[str] = None,
        orphan_grace_seconds: int = 0,
        queued_ttl_seconds: int = 0,
    ) -> list[SweptRun]:
        """Terminalize runs that provably have nothing left to settle them.

        A scheduled input still waiting on an idle Session has its own bounded
        Delivery claim below. For other Runs two evidence-based classes remain,
        each disabled by passing ``0`` for its window:

        - ``orphaned``: a ``running`` agent run with no live owner, older than
          ``orphan_grace_seconds``. The grace period is what keeps a run that is
          legitimately starting up from being swept.
        - ``transport_unavailable``: a ``queued`` run whose recorded skip reason says
          its transport is down, whose ``last_skip_at`` (when that reason started, not
          when the run was enqueued) is older than ``queued_ttl_seconds``, AND which the
          caller still cannot deliver. The reason is read off the row, never
          re-derived, so a run deferred for capacity or a session lock — both of which
          are progress — is never swept.
        ``owned_run_ids`` exempts a row from these two classes. It includes both live
        process work and Runs linked to unresolved durable Deliveries.

        ``deliverable_run_ids`` is the same contract for the transport class, and it is
        why the recorded reason alone is not enough. The drain stops at its concurrency
        cap, so rows below the cut are never re-examined and keep an old
        ``transport_unavailable`` stamp long after their platform reconnected. Without a
        live second opinion the sweep would fail a run that is merely waiting for a free
        slot. Every id listed here is exempt. A listed row also has its stale
        ``transport_unavailable`` evidence CLEARED, so a later outage is aged from its
        own start: capacity keeps the drain from re-stamping a row below its cut, so
        without the clear a recovered-then-failed-again transport would be read as one
        continuous outage and skip the whole configured reconnect window (Codex P2).

        Candidate selection is read-only; each row is then terminalized through
        :meth:`settle_run_terminal`, so every write inherits the same guards — scoped
        to ``queued|running``, ``cancel_requested`` honored, deferred/Activity-owned
        rows left alone, ``metadata_json`` merged rather than replaced. A row someone
        else settles between the select and the write is simply skipped.
        """

        now_iso = now or _utc_now_iso()
        now_dt = _parse_iso_instant(now_iso) or datetime.now(timezone.utc)

        def _older_than(value: Any, seconds: int) -> bool:
            if seconds <= 0:
                return False
            instant = _parse_iso_instant(value)
            if instant is None:
                # Undateable row: never sweep it.
                return False
            return instant <= now_dt - timedelta(seconds=seconds)

        with self.engine.begin() as conn:
            rows = list(
                conn.execute(
                    select(agent_runs)
                    .where(
                        agent_runs.c.status.in_(
                            _status_query_values("queued") + _status_query_values("running")
                        )
                    )
                    .where(agent_runs.c.run_type != "watch_runtime")
                ).mappings()
            )

        from storage.harness_delivery import TASK_NOT_STARTED, expire_idle_task

        # Bound the idle clock to this scan's live scheduled Deliveries. A new
        # service must observe idle again; downtime cannot expire old work.
        self._idle_scheduled = {row["delivery_id"]: self._idle_scheduled[row["delivery_id"]]
                                for row in rows if row["delivery_id"] in self._idle_scheduled}

        candidates: list[tuple[dict[str, Any], str]] = []
        recovered_ids: set[str] = set()
        for row in rows:
            result_payload = _json_loads(row["result_payload_json"], {})
            if isinstance(result_payload, dict) and result_payload.get("deferred_terminal_status"):
                # The Activity lifecycle owns this row's terminal state.
                continue
            metadata = _json_loads(row["metadata_json"], {})
            metadata = metadata if isinstance(metadata, dict) else {}
            status = normalize_run_status(row["status"])
            run_id = str(row["id"])
            if (status == "running" and row["run_type"] == "scheduled" and row["source_kind"] == "scheduler"
                    and row["delivery_id"]):
                # The Delivery is an owner, but only a live Turn excuses indefinite waiting.
                candidates.append((dict(row), TASK_NOT_STARTED))
                continue
            if run_id in owned_run_ids:
                # A durable Delivery or Turn owns this run across process loss.
                continue
            reason: Optional[str] = None
            if status == "running":
                # Restricted to ``agent_run`` on purpose: when ``scheduled``/``watch``
                # rows settle is owned by a separate plan. Widen only alongside it.
                if str(row["run_type"] or "") == "agent_run" and _older_than(
                    metadata.get(RUN_LAST_ACTIVITY_METADATA_KEY)
                    or row["started_at"]
                    or row["created_at"],
                    orphan_grace_seconds,
                ):
                    reason = SWEEP_REASON_ORPHANED
            elif status == "queued":
                if (
                    metadata.get("last_skip_reason") == SKIP_REASON_TRANSPORT_UNAVAILABLE
                    and run_id in (deliverable_run_ids or set())
                ):
                    # The outage this row remembers is OVER. Retire the evidence now,
                    # while we can still see both halves of it: the drain breaks at its
                    # concurrency cap, so a row below the cut is never re-stamped, and a
                    # stale ``last_skip_at`` would make the NEXT outage look like a
                    # continuation of this one and skip its whole TTL (Codex P2).
                    recovered_ids.add(run_id)
                if (
                    metadata.get("last_skip_reason") == SKIP_REASON_TRANSPORT_UNAVAILABLE
                    # Two independent facts, both required: the drain recorded that this
                    # row's platform was down, AND the caller still cannot deliver it.
                    # The stamp alone goes stale below the drain's concurrency cap.
                    and run_id not in (deliverable_run_ids or set())
                    # Age from when the transport problem STARTED, not from when the
                    # run was enqueued. ``record_run_skip_reason`` is
                    # transition-triggered, so ``last_skip_at`` is exactly that instant.
                    # Using ``created_at`` would make a run that had already been
                    # queued past the TTL for a healthy reason (capacity, a busy
                    # session) sweepable the moment its transport blinked, skipping the
                    # whole configured reconnect window. Absent or unparseable => never
                    # swept: the reason and its timestamp are written together, so a
                    # reason without one is evidence this writer did not produce.
                    and _older_than(metadata.get("last_skip_at"), queued_ttl_seconds)
                ):
                    reason = SWEEP_REASON_TRANSPORT_UNAVAILABLE
            if reason is not None:
                candidates.append((dict(row), reason))

        if recovered_ids:
            self._clear_transport_skip_evidence(recovered_ids)

        swept: list[SweptRun] = []
        for row, reason in candidates:
            run_id = str(row["id"])
            if reason == TASK_NOT_STARTED:
                if not expire_idle_task(self.engine, row, now_dt, self._idle_scheduled):
                    continue
                written = "failed"
            else:
                written = self.settle_run_terminal(
                    run_id,
                    terminal_status="failed",
                    error=error_texts.get(reason),
                    metadata={"interrupt_reason": reason},
                    updated_at=now_iso,
                )
            if written is None:
                # Settled by someone else in the meantime — nothing to report.
                continue
            logger.warning("Harness run %s swept as %s (%s)", run_id, written, reason)
            swept.append(
                SweptRun(
                    run_id=run_id,
                    status=written,
                    interrupt_reason=reason,
                    run_type=str(row["run_type"] or "") or None,
                    task_id=str(row["definition_id"] or "") or None,
                    session_id=str(row["session_id"] or "") or None,
                    session_key=str(row["legacy_session_key"] or "") or None,
                )
            )
        return swept

    def write_watch_runtime(self, payload: dict[str, Any], *, updated_at: str) -> None:
        """Persist process-state changes, not a rewrite of every waiter per tick.

        ``updated_at`` is the last persisted state change, not a lease: recovery
        checks the saved process identity. A snapshot's fresh timestamp alone
        must not dirty every live row and its run-history indexes.
        """
        watches = payload.get("watches", {}) if isinstance(payload, dict) else {}
        entries = {
            _watch_runtime_run_id(watch_id): (watch_id, runtime_payload)
            for watch_id, runtime_payload in watches.items()
            if isinstance(runtime_payload, dict)
        }

        def read_rows(conn, ids):
            return {
                row["id"]: row
                for batch in _id_batches(ids)
                for row in conn.execute(select(agent_runs).where(agent_runs.c.id.in_(batch))).mappings()
            }

        def changes(run_id, existing):
            watch_id, runtime_payload = entries[run_id]
            values = self._run_values(
                {
                    "id": run_id,
                    "request_type": _WATCH_RUNTIME_RUN_TYPE,
                    "status": "running" if runtime_payload.get("running") else "completed",
                    "definition_id": watch_id,
                    "pid": runtime_payload.get("pid"),
                    "created_at": runtime_payload.get("started_at")
                    or (existing["created_at"] if existing is not None else updated_at),
                    "started_at": runtime_payload.get("started_at"),
                    "updated_at": runtime_payload.get("updated_at") or updated_at,
                    "metadata": runtime_payload,
                }
            )
            if existing is None:
                return values
            changed = {
                key: value for key, value in values.items()
                if key not in {"updated_at", "metadata_json"} and existing[key] != value
            }
            old_metadata = _json_loads(existing["metadata_json"], {})
            if not isinstance(old_metadata, dict) or (
                {key: value for key, value in old_metadata.items() if key != "updated_at"}
                != {key: value for key, value in runtime_payload.items() if key != "updated_at"}
            ):
                changed["metadata_json"] = values["metadata_json"]
            if changed:
                # Carry the new observation time only with a real change,
                # and put only changed columns in SET to avoid index churn.
                for key in ("updated_at", "metadata_json"):
                    if existing[key] != values[key]:
                        changed[key] = values[key]
            return changed

        active = (
            agent_runs.c.run_type == _WATCH_RUNTIME_RUN_TYPE,
            agent_runs.c.status.in_(_status_query_values("running") + _status_query_values("queued")),
        )
        with self.engine.connect() as conn, _sqlite_read_snapshot(conn):
            active_ids = set(conn.execute(select(agent_runs.c.id).where(*active)).scalars())
            observed = read_rows(conn, entries)
        missing = active_ids - entries.keys()
        pending = [key for key in entries if changes(key, observed.get(key))]
        if not (missing or pending):
            return
        with self.engine.begin() as conn:
            reserve_write_lock(conn)
            for batch in _id_batches(missing):
                conn.execute(
                    update(agent_runs)
                    .where(agent_runs.c.id.in_(batch), *active)
                    .values(status="succeeded", completed_at=updated_at, updated_at=updated_at)
                )
            # The supervisor owns the process snapshot. Recompute the patch
            # against the current row, including whether it exists at all.
            current = read_rows(conn, pending)
            for run_id in pending:
                patch = changes(run_id, current.get(run_id))
                if run_id not in current:
                    conn.execute(insert(agent_runs).values(**patch))
                elif patch:
                    conn.execute(update(agent_runs).where(agent_runs.c.id == run_id).values(**patch))

    def load_watch_runtime(self) -> dict[str, Any]:
        with self.engine.connect() as conn:
            rows = conn.execute(
                select(agent_runs)
                .where(agent_runs.c.run_type == _WATCH_RUNTIME_RUN_TYPE)
                .where(agent_runs.c.status == "running")
            ).mappings()
            watches: dict[str, Any] = {}
            for row in rows:
                payload = _json_loads(row["metadata_json"], {})
                watch_id = row["definition_id"]
                if watch_id:
                    watches[str(watch_id)] = {
                        "running": True,
                        "pid": row["pid"],
                        "started_at": row["started_at"],
                        "updated_at": row["updated_at"],
                    } | (payload if isinstance(payload, dict) else {})
            return {"watches": watches}

    def _scheduled_task_values(self, payload: dict[str, Any]) -> dict[str, Any]:
        session_policy = payload.get("session_policy") or ("existing" if payload.get("session_id") or payload.get("session_key") else None)
        return {
            "id": payload["id"],
            "definition_type": "scheduled",
            "name": payload.get("name"),
            "agent_name": payload.get("agent_name"),
            "session_policy": session_policy,
            "session_id": _definition_binding_value(session_policy, payload.get("session_id")),
            "legacy_session_key": _definition_binding_value(session_policy, payload.get("session_key") or None),
            "prompt": payload.get("prompt") or payload.get("message") or "",
            "message": payload.get("message") or payload.get("prompt") or "",
            "message_payload_json": self._message_payload_json(payload),
            "schedule_type": payload.get("schedule_type") or "",
            "cron": payload.get("cron"),
            "run_at": payload.get("run_at"),
            "timezone": payload.get("timezone") or "UTC",
            # Command tasks reuse the watch columns, but None-preserving: a message
            # task must keep every one of them NULL (no watch-style defaults here).
            "command_json": _json_dumps(payload["command"]) if payload.get("command") else None,
            "shell_command": payload.get("shell_command"),
            "prefix": None,
            "cwd": payload.get("cwd"),
            "mode": None,
            "timeout_seconds": float(payload["timeout_seconds"]) if payload.get("timeout_seconds") is not None else None,
            "lifetime_timeout_seconds": None,
            "retry_exit_codes_json": None,
            "retry_delay_seconds": None,
            "post_to": payload.get("post_to"),
            "deliver_key": payload.get("deliver_key"),
            "enabled": 1 if payload.get("enabled", True) else 0,
            "deleted_at": payload.get("deleted_at"),
            "created_at": payload.get("created_at") or payload.get("updated_at"),
            "updated_at": payload.get("updated_at") or payload.get("created_at"),
            "last_started_at": None,
            "last_finished_at": None,
            "retired_at": payload.get("retired_at"),
            "retirement_reason": payload.get("retirement_reason"),
            "last_event_at": None,
            "last_run_at": payload.get("last_run_at"),
            "last_run_id": payload.get("last_run_id"),
            "last_error": payload.get("last_error"),
            # Runtime state, but written through the same FULL-ROW upsert every
            # definition edit uses: hardcoding None here would silently clear a
            # recorded exit code on the next unrelated write.
            "last_exit_code": payload.get("last_exit_code"),
            "metadata_json": _json_dumps(payload.get("metadata") or {}),
        }

    def _watch_values(self, payload: dict[str, Any]) -> dict[str, Any]:
        # A job Watch has no waiter: its command is the job's, kept in the target only.
        job_target = watch_job_target(payload.get("metadata"))
        session_policy = payload.get("session_policy") or ("existing" if payload.get("session_id") or payload.get("session_key") else None)
        return {
            "id": payload["id"],
            "definition_type": "watch",
            "name": payload.get("name"),
            "agent_name": payload.get("agent_name"),
            "session_policy": session_policy,
            "session_id": _definition_binding_value(session_policy, payload.get("session_id")),
            "legacy_session_key": _definition_binding_value(session_policy, payload.get("session_key") or None),
            "prompt": None,
            "message": payload.get("message") or payload.get("prefix"),
            "message_payload_json": self._message_payload_json(payload),
            "schedule_type": None,
            "cron": None,
            "run_at": None,
            "timezone": None,
            "command_json": _json_dumps([] if job_target else payload.get("command") or []),
            "shell_command": None if job_target else payload.get("shell_command"),
            "prefix": payload.get("prefix"),
            "cwd": payload.get("cwd"),
            "mode": payload.get("mode") or "once",
            "timeout_seconds": float(payload.get("timeout_seconds", 21600.0)),
            "lifetime_timeout_seconds": float(payload.get("lifetime_timeout_seconds", 0.0)),
            "retry_exit_codes_json": _json_dumps([] if job_target else payload.get("retry_exit_codes") or []),
            "retry_delay_seconds": float(payload.get("retry_delay_seconds", 30.0)),
            "post_to": payload.get("post_to"),
            "deliver_key": payload.get("deliver_key"),
            "enabled": 1 if payload.get("enabled", True) else 0,
            "deleted_at": payload.get("deleted_at"),
            "created_at": payload.get("created_at") or payload.get("updated_at"),
            "updated_at": payload.get("updated_at") or payload.get("created_at"),
            "last_started_at": payload.get("last_started_at"),
            "last_finished_at": payload.get("last_finished_at"),
            "retired_at": payload.get("retired_at"),
            "retirement_reason": None,
            "last_event_at": payload.get("last_event_at"),
            "last_run_at": None,
            "last_run_id": None,
            "last_error": payload.get("last_error"),
            "last_exit_code": payload.get("last_exit_code"),
            "metadata_json": _json_dumps(payload.get("metadata") or {}),
        }

    @staticmethod
    def _run_values(payload: dict[str, Any]) -> dict[str, Any]:
        created_at = payload.get("created_at") or payload.get("updated_at")
        message = payload.get("message") or payload.get("prompt")
        raw_metadata = payload.get("metadata")
        metadata = raw_metadata if isinstance(raw_metadata, dict) else {}
        prompt = payload.get("prompt") or message
        stored_message = None if message == prompt else message
        return {
            "id": payload["id"],
            "definition_id": payload.get("definition_id") or payload.get("task_id"),
            "run_type": payload.get("request_type") or payload.get("run_type") or "hook_send",
            "status": normalize_run_status(payload.get("status")),
            "source_kind": payload.get("source_kind"),
            "source_actor": payload.get("source_actor"),
            "parent_run_id": payload.get("parent_run_id"),
            "agent_name": payload.get("agent_name"),
            "agent_id": payload.get("agent_id"),
            "agent_backend": payload.get("agent_backend"),
            "model": payload.get("model") or payload.get("agent_model"),
            "reasoning_effort": payload.get("reasoning_effort") or payload.get("agent_reasoning_effort"),
            "session_policy": payload.get("session_policy"),
            "session_id": payload.get("session_id"),
            "legacy_session_key": payload.get("session_key") or payload.get("legacy_session_key"),
            "post_to": payload.get("post_to"),
            "deliver_key": payload.get("deliver_key"),
            "prompt": prompt,
            # New rows do not repeat identical prompt/message text. Distinct
            # values remain separate so old readers see the same projection.
            "message": stored_message,
            "message_payload_json": SQLiteBackgroundTaskStore._message_payload_json(payload),
            "result_text": payload.get("result_text"),
            "result_payload_json": SQLiteBackgroundTaskStore._payload_json(payload, "result_payload", "result_payload_json"),
            "message_ids_json": SQLiteBackgroundTaskStore._payload_json(payload, "message_ids", "message_ids_json"),
            "delivery_id": payload.get("delivery_id"),
            "callback_session_id": payload.get("callback_session_id"),
            "callback_status": payload.get("callback_status"),
            "callback_error": payload.get("callback_error"),
            "callback_run_id": payload.get("callback_run_id"),
            "callback_completed_at": payload.get("callback_completed_at"),
            "callback_terminal_turn_id": str(
                metadata.get(CALLBACK_TERMINAL_TURN_ID_METADATA_KEY) or ""
            ).strip()
            or None,
            "cancel_requested": 1 if payload.get("cancel_requested") else 0,
            "cancel_requested_at": payload.get("cancel_requested_at"),
            "pid": payload.get("pid"),
            "exit_code": payload.get("exit_code"),
            "error": payload.get("error"),
            "stdout": payload.get("stdout"),
            "stderr": payload.get("stderr"),
            "created_at": created_at,
            "started_at": payload.get("started_at"),
            "completed_at": payload.get("completed_at"),
            "updated_at": payload.get("updated_at") or created_at,
            "metadata_json": _json_dumps(raw_metadata or {}),
        }

    @staticmethod
    def _scheduled_task_from_row(row: Any) -> dict[str, Any]:
        metadata = _json_loads(row["metadata_json"], {})
        session_policy = row["session_policy"]
        session_id = _definition_binding_value(session_policy, row["session_id"])
        return {
            "id": row["id"],
            "name": row["name"],
            "agent_name": row["agent_name"],
            "session_policy": session_policy,
            "session_key": _definition_binding_value(session_policy, row["legacy_session_key"]) or "",
            "session_id": session_id,
            "prompt": row["prompt"] or "",
            "message": row["message"] or row["prompt"] or "",
            "message_payload": _json_loads(row["message_payload_json"], None),
            "schedule_type": row["schedule_type"] or "",
            "post_to": row["post_to"],
            "deliver_key": row["deliver_key"],
            "cwd": row["cwd"],
            "cron": row["cron"],
            "run_at": row["run_at"],
            "timezone": row["timezone"] or "UTC",
            "shell_command": row["shell_command"],
            "command": _json_loads(row["command_json"], None),
            "timeout_seconds": float(row["timeout_seconds"]) if row["timeout_seconds"] is not None else None,
            "last_exit_code": row["last_exit_code"],
            "enabled": bool(row["enabled"]),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "last_run_at": row["last_run_at"],
            "last_run_id": row["last_run_id"],
            "retired_at": row["retired_at"],
            "retirement_reason": row["retirement_reason"],
            "last_error": row["last_error"],
            "metadata": metadata,
            "resume_blocked": task_resume_block(metadata, session_id),
            "lifecycle_state": _row_lifecycle_state(row),
            **_removed_at_field(row),
        }

    @staticmethod
    def _watch_from_row(row: Any) -> dict[str, Any]:
        metadata = _json_loads(row["metadata_json"], {})
        job_target = watch_job_target(metadata)
        session_policy = row["session_policy"]
        return {
            "id": row["id"],
            "name": row["name"],
            "agent_name": row["agent_name"],
            "session_policy": session_policy,
            "session_key": _definition_binding_value(session_policy, row["legacy_session_key"]) or "",
            "session_id": _definition_binding_value(session_policy, row["session_id"]),
            # A job Watch reads as the command it waits on, on every surface.
            "command": [] if job_target else _json_loads(row["command_json"], []),
            "shell_command": (str(job_target.get("command") or "") or None) if job_target else row["shell_command"],
            "prefix": row["prefix"],
            "message": row["message"] or row["prefix"],
            "message_payload": _json_loads(row["message_payload_json"], None),
            "cwd": row["cwd"],
            "mode": row["mode"] or "once",
            "timeout_seconds": (
                float(row["timeout_seconds"])
                if row["timeout_seconds"] is not None
                else 21600.0
            ),
            "lifetime_timeout_seconds": float(row["lifetime_timeout_seconds"] or 0.0),
            "retry_exit_codes": [int(code) for code in _json_loads(row["retry_exit_codes_json"], [])],
            "retry_delay_seconds": (
                float(row["retry_delay_seconds"])
                if row["retry_delay_seconds"] is not None
                else 30.0
            ),
            "post_to": row["post_to"],
            "deliver_key": row["deliver_key"],
            "enabled": bool(row["enabled"]),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "last_started_at": row["last_started_at"],
            "last_finished_at": row["last_finished_at"],
            "retired_at": row["retired_at"],
            "retirement_reason": row["retirement_reason"],
            "last_event_at": row["last_event_at"],
            "last_error": row["last_error"],
            "last_exit_code": row["last_exit_code"],
            "metadata": metadata,
            "lifecycle_state": _row_lifecycle_state(row),
            **_removed_at_field(row),
        }

    @staticmethod
    def _run_from_row(row: Any) -> dict[str, Any]:
        metadata = _json_loads(row["metadata_json"], {})
        last_activity_at = (
            metadata.get(RUN_LAST_ACTIVITY_METADATA_KEY)
            if isinstance(metadata, dict)
            else None
        )
        return {
            "id": row["id"],
            "request_type": row["run_type"],
            "run_type": row["run_type"],
            "status": normalize_run_status(row["status"]),
            "definition_id": row["definition_id"],
            "task_id": row["definition_id"],
            "source_kind": row["source_kind"],
            "source_actor": row["source_actor"],
            # ``source_actor`` is polymorphic: a *session id* when another agent
            # spawned this run, but a parent run id, a "vault:<request>" handle
            # or an activity id for every other ``source_kind``. Narrowing it to
            # the one case that names a session — the same guard the agent graph
            # applies when it draws spawn edges — is what lets the projection
            # below resolve it without trying to look up "vault:abc" as a
            # session and reporting it deleted.
            "source_session_id": row["source_actor"] if row["source_kind"] == "agent" else None,
            "parent_run_id": row["parent_run_id"],
            "agent_name": row["agent_name"],
            "agent_id": row["agent_id"],
            "agent_backend": row["agent_backend"],
            "model": row["model"],
            "reasoning_effort": row["reasoning_effort"],
            "session_policy": row["session_policy"],
            "session_key": row["legacy_session_key"],
            "session_id": row["session_id"],
            "post_to": row["post_to"],
            "deliver_key": row["deliver_key"],
            "prompt": row["prompt"],
            "message": row["message"] or row["prompt"],
            "message_payload": _json_loads(row["message_payload_json"], None),
            "result_text": row["result_text"],
            "result_payload": _json_loads(row["result_payload_json"], None),
            "message_ids": _json_loads(row["message_ids_json"], []),
            "delivery_id": row["delivery_id"],
            "callback_session_id": row["callback_session_id"],
            "callback_status": row["callback_status"],
            "callback_error": row["callback_error"],
            "callback_run_id": row["callback_run_id"],
            "callback_completed_at": row["callback_completed_at"],
            "callback_terminal_turn_id": row["callback_terminal_turn_id"],
            "cancel_requested": bool(row["cancel_requested"]),
            "cancel_requested_at": row["cancel_requested_at"],
            "pid": row["pid"],
            "exit_code": row["exit_code"],
            "error": row["error"],
            "stdout": row["stdout"],
            "stderr": row["stderr"],
            "created_at": row["created_at"],
            "started_at": row["started_at"],
            "completed_at": row["completed_at"],
            "updated_at": row["updated_at"],
            "last_activity_at": last_activity_at,
            "metadata": metadata,
            "session_fork": metadata.get("session_fork") if isinstance(metadata, dict) else None,
            "ok": None if row["completed_at"] is None else normalize_run_status(row["status"]) == "succeeded",
        }

    def _enrich_definitions(
        self, rows: list[dict[str, Any]], conn: Any, *, definition_type: str
    ) -> list[dict[str, Any]]:
        """Project a page of task/watch rows into the fields the Harness UI reads.

        The single chokepoint every list and get path goes through, so a field
        cannot exist on one surface and be missing on another. Batched like
        ``_enrich_runs``: a fixed number of round trips whatever the page size.
        The per-row version this replaces was called from six sites and resolved
        one row per query, which a 30-row page paid thirty times over — and the
        unpaged list once per row in the whole store.

        Beyond the stored columns it adds what the row actually shows: how a
        finished row ended, when a waiting task fires next, since when it has
        been waiting, and — for watches — whether the waiter process is still
        alive. The last one is a fact about the *process*, deliberately not a
        state: a waiter that died leaves a row that is still armed, and the
        difference between those two is the whole point of showing it.
        """

        if not rows:
            return rows
        # One guard per lookup, not one around all of them. These are
        # independent questions — who owns this row, where it is delivered, and
        # whether its waiter is alive — and a single ``try`` made the first
        # failure blank out the other two. That is how a lookup problem could
        # silently take ``process_alive`` with it and leave every watch row
        # saying "liveness unknown" for a reason nothing on screen named.
        #
        # ``warning``, not ``debug``: degrading to blanks is a visible loss of
        # information, so it belongs in a log the operator actually reads.
        def _lookup(what: str, fetch: Callable[[], dict[str, Any]]) -> dict[str, Any]:
            try:
                return fetch()
            except Exception:
                logger.warning("harness definition enrichment failed: %s", what, exc_info=True)
                return {}

        summaries = _lookup(
            "session summaries",
            lambda: self._session_summaries(
                conn, {value for row in rows if (value := row.get("session_id"))}
            ),
        )
        # Only rows with no id at all fall back to the legacy key / delivery
        # target, exactly as _session_summary does: a named session that
        # fails to resolve is deleted, not re-labelled as its channel.
        key_summaries = _lookup(
            "session keys",
            lambda: self._key_summaries(
                conn,
                {
                    value
                    for row in rows
                    if not row.get("session_id")
                    for field in _DEFINITION_SESSION_KEY_FIELDS
                    if (value := row.get(field))
                },
            ),
        )
        runtimes: dict[str, dict[str, Any]] = {}
        started: dict[str, str] = {}
        if definition_type == "watch":
            runtimes = _lookup(
                "watch runtimes",
                lambda: self._watch_runtimes(conn, [row.get("id") for row in rows]),
            )
        # Derived downstream execution health for the whole page in one query. It
        # goes here rather than in a per-surface payload builder because this is the
        # only chokepoint the CLI, list endpoint and detail pane all pass through.
        # The detail pane has no fetch of its own, so a field absent here cannot
        # reach it.
        health = _lookup(
            "definition health",
            lambda: self.definition_health_batch(
                [row.get("id") for row in rows if row.get("id")],
                conn=conn,
            ),
        )
        consuming_runs: dict[str, dict[str, Any]] = {}
        if definition_type == "scheduled":
            consuming_runs = _lookup(
                "schedule-consuming runs",
                lambda: self._schedule_consuming_runs(
                    conn,
                    [
                        row.get("id")
                        for row in rows
                        if row.get("retirement_reason")
                        == TASK_RETIREMENT_SCHEDULE_CONSUMED
                    ],
                ),
            )
        if any(row.get("lifecycle_state") == "running" for row in rows):
            started = _lookup(
                "in-flight run starts",
                lambda: self._in_flight_started_at(
                    conn,
                    [
                        row.get("id")
                        for row in rows
                        if row.get("lifecycle_state") == "running"
                    ],
                ),
            )
        for row in rows:
            session_id = row.get("session_id")
            row.update(
                self._pick_session_summary(
                    summaries.get(session_id or ""),
                    []
                    if session_id
                    else [key_summaries.get(row.get(field) or "") for field in _DEFINITION_SESSION_KEY_FIELDS],
                )
            )
            row_health = health.get(row.get("id") or "") or {
                "health": HEALTH_UNKNOWN,
                "consecutive_failures": 0,
                "recent_failures": 0,
            }
            if definition_type == "watch":
                # A Watch owns observation, not the Agent Turn created from an
                # observed event. Keep the waiter signal on the existing health
                # fields and expose downstream Run verdicts on a separate axis.
                row["processing_health"] = row_health["health"]
                row["processing_consecutive_failures"] = row_health[
                    "consecutive_failures"
                ]
                row["processing_recent_failures"] = row_health["recent_failures"]
                retry_codes = row.get("retry_exit_codes")
                retry_codes = retry_codes if isinstance(retry_codes, list) else []
                exit_code = row.get("last_exit_code")
                # A start timestamp is lifecycle evidence, not a waiter verdict.
                waiter_observed = bool(
                    row.get("last_finished_at")
                    or exit_code is not None
                    or str(row.get("last_error") or "").strip()
                )
                retry_is_healthy = (
                    (
                        bool(row.get("enabled"))
                        or (
                            row.get("retired_at") is None
                            and not str(row.get("last_error") or "").strip()
                        )
                    )
                    and exit_code in retry_codes
                )
                successful_exit_codes = {0, NO_EVENT_EXIT_CODE}
                if row.get("mode") == "forever" and row.get("retired_at") and not row.get("enabled"):
                    successful_exit_codes.add(DONE_EXIT_CODE)
                waiter_failed = bool(
                    (
                        exit_code is not None
                        and exit_code not in successful_exit_codes
                        and not retry_is_healthy
                    )
                    or (
                        str(row.get("last_error") or "").strip()
                        and not retry_is_healthy
                        and exit_code != NO_EVENT_EXIT_CODE
                    )
                )
                row["health"] = (
                    HEALTH_UNKNOWN
                    if not waiter_observed
                    else (HEALTH_FAILING if waiter_failed else HEALTH_HEALTHY)
                )
                row["consecutive_failures"] = 1 if waiter_failed else 0
                row["recent_failures"] = 1 if waiter_failed else 0
            else:
                row["health"] = row_health["health"]
                row["consecutive_failures"] = row_health["consecutive_failures"]
                row["recent_failures"] = row_health["recent_failures"]
            state = row.get("lifecycle_state")
            consuming_run = consuming_runs.get(row.get("id") or "")
            if (
                definition_type == "scheduled"
                and row.get("retirement_reason")
                == TASK_RETIREMENT_SCHEDULE_CONSUMED
            ):
                # Once consumed, this definition's terminal outcome is the exact
                # Run the enqueue transaction named in last_run_id. Earlier manual
                # history remains on its own Run rows but cannot describe this ending.
                row["last_run_at"] = (consuming_run or {}).get("completed_at")
                row["last_exit_code"] = (consuming_run or {}).get("exit_code")
                row["last_error"] = (consuming_run or {}).get("error")
            row["lifecycle_detail"] = definition_lifecycle_detail(
                lifecycle_state=state,
                definition_type=definition_type,
                last_run_at=row.get("last_run_at"),
                last_exit_code=row.get("last_exit_code"),
                last_error=row.get("last_error"),
                timed_out=_definition_timed_out(row.get("metadata")),
                retirement_reason=row.get("retirement_reason"),
                terminal_run_status=(consuming_run or {}).get("status"),
                terminal_run_exit_code=(consuming_run or {}).get("exit_code"),
                terminal_run_timed_out=(consuming_run or {}).get("timed_out"),
            )
            if definition_type == "scheduled":
                if row.get("retirement_reason") == TASK_RETIREMENT_SCHEDULE_CONSUMED:
                    row["lifecycle_finished_at"] = (consuming_run or {}).get(
                        "completed_at"
                    )
                else:
                    row["lifecycle_finished_at"] = row.get("retired_at")
            else:
                row["lifecycle_finished_at"] = row.get("last_finished_at")
            row["next_run_at"] = compute_next_run_at(
                # A removed definition keeps its switch but never fires again.
                enabled=bool(row.get("enabled")) and state != "removed",
                schedule_type=row.get("schedule_type"),
                cron=row.get("cron"),
                run_at=row.get("run_at"),
                timezone_name=row.get("timezone"),
            )
            # Only meaningful while waiting: a paused row's last start is history,
            # not a wait anyone is still in.
            row["waiting_since"] = row.get("last_started_at") if state == "waiting" else None
            # And only meaningful while running — from the run that *is* running,
            # never from ``last_started_at``. That column is the definition's last
            # cycle, which for a watch that fired yesterday and started a fresh run
            # a minute ago would render "running 1d". Null while the run is merely
            # queued: it has not started, so no duration exists to print.
            row["running_since"] = started.get(row.get("id") or "") if state == "running" else None
            if definition_type == "watch":
                runtime = runtimes.get(row.get("id") or "")
                row["runtime"] = runtime or {}
                # ``None``, not ``False``: no heartbeat row at all means we have
                # never seen this waiter, which is not the same as having seen it
                # exit — and the row must not claim a waiter is dead on the
                # strength of never having looked.
                row["process_alive"] = None if runtime is None else bool(runtime.get("running"))
        if definition_type == 'watch':
            from storage.job_watch_privacy import owner_command

            owner_command(conn, rows, self._job_reader)
        if self._present_harness_agents:
            _present_harness_agents(conn, rows, definition_type=definition_type)
        if not self._include_private_metadata:
            from storage.message_deliveries import public_message_metadata

            for row in rows:
                meta = row.get("metadata")
                row["metadata"] = public_message_metadata(meta) if meta else {}
        return rows

    @staticmethod
    def _watch_runtimes(conn: Any, watch_ids: Iterable[str]) -> dict[str, dict[str, Any]]:
        """Each watch's supervisor heartbeat row, for many watches at once.

        ``load_watch_runtime`` cannot serve this: it selects only *running*
        heartbeats, which is what the supervisor wants (live waiters) but
        collapses the two answers a row has to tell apart — a waiter that exited
        and a waiter never seen. Absent from this result means the latter.
        """

        ids = [value for value in dict.fromkeys(watch_ids) if value]
        if not ids:
            return {}
        runtimes: dict[str, dict[str, Any]] = {}
        # A watch has one heartbeat row, ``runtime:<watch id>``: read it by primary
        # key in one ``json_each`` statement instead of chunked ``IN`` loops or
        # walking every historical heartbeat (#2524). Filter ``run_type`` in Python
        # rather than SQL so SQLite never abandons the primary key for
        # ``ix_agent_runs_type_status_created``.
        id_list = (
            func.json_each(_json_dumps([_watch_runtime_run_id(watch_id) for watch_id in ids]))
            .table_valued("value")
            .alias("rt_ids")
        )
        rows = conn.execute(
            select(
                agent_runs.c.definition_id,
                agent_runs.c.run_type,
                agent_runs.c.status,
                agent_runs.c.pid,
                agent_runs.c.started_at,
                agent_runs.c.updated_at,
                agent_runs.c.metadata_json,
            ).select_from(id_list.join(agent_runs, agent_runs.c.id == id_list.c.value))
        ).all()
        for definition_id, run_type, status, pid, started_at, updated_at, metadata_json in rows:
            if run_type != _WATCH_RUNTIME_RUN_TYPE:
                continue
            payload = _json_loads(metadata_json, {})
            runtime = {
                "pid": pid,
                "started_at": started_at,
                "updated_at": updated_at,
                **(payload if isinstance(payload, dict) else {}),
            }
            # The heartbeat's metadata was written while the waiter was up and
            # is never rewritten when it exits, so the row's own status — not
            # the stored payload — is what says whether it is still alive.
            runtime["running"] = normalize_run_status(status) == "running"
            runtimes[definition_id] = runtime
        return runtimes

    @staticmethod
    def _in_flight_started_at(conn: Any, definition_ids: Iterable[str]) -> dict[str, str]:
        """When each definition's in-flight run started, for many at once.

        Deliberately the *same* set of runs ``definition_lifecycle_expression``
        tests for: same ``run_type`` exclusion, same statuses. A row is
        ``running`` because one of these exists, so the duration it shows has to
        come from one of these too — reading ``run_definitions.last_started_at``
        instead would date the row's previous cycle and print a duration nothing
        is actually spending.

        Missing means the run has not started (a queued run has no
        ``started_at``), which callers must render as no duration rather than as
        a zero-length one.
        """

        started: dict[str, str] = {}
        for batch in _id_batches(definition_ids):
            rows = conn.execute(
                select(agent_runs.c.definition_id, agent_runs.c.started_at)
                .where(agent_runs.c.definition_id.in_(batch))
                .where(
                    or_(
                        agent_runs.c.run_type.is_(None),
                        agent_runs.c.run_type != _WATCH_RUNTIME_RUN_TYPE,
                    )
                )
                .where(
                    agent_runs.c.status.in_(
                        [*_status_query_values("queued"), *_status_query_values("running")]
                    )
                )
                .where(agent_runs.c.started_at.is_not(None))
                # Concurrent runs against one definition are possible; the row
                # asks how long *this* burst of work has been going, so the
                # earliest start is the honest answer. Descending order plus the
                # last-write-wins loop below leaves exactly that one.
                .order_by(agent_runs.c.started_at.desc())
            ).mappings()
            for row in rows:
                started[row["definition_id"]] = row["started_at"]
        return started

    def _enrich_runs(self, runs: list[dict[str, Any]], conn: Any) -> list[dict[str, Any]]:
        """Project a page of raw run rows into the fields the Harness UI reads.

        Runs were the last harness payload rendered raw: the row headline was
        the run id and the bound session was an unresolvable hash. This is the
        single chokepoint that gives them the same resolved session summary
        Tasks/Watches already get (``_session_summary`` semantics, so a
        workbench session stays linkable and an IM session stays labelled),
        plus the originating definition's name.

        Batched by construction — three queries plus a bounded hold lookup
        only on pages containing quota participants — because the list endpoint
        pages 30 rows at a time and a per-row resolve would be 60+ round trips. Sites are grouped by source
        rather than resolved one at a time, so adding a site to
        ``_RUN_PROJECTIONS`` costs no extra round trip.
        """
        if not runs:
            return runs
        waits = [
            (run, wait["leader"]) for run in runs
            if run["status"] in ("queued", "running") and isinstance(metadata := run.get("metadata"), dict)
            and isinstance(wait := metadata.get("quota_wait"), dict) and isinstance(wait.get("leader"), str)
        ]
        if waits:
            c = message_deliveries.c
            try:
                held = set(conn.execute(select(c.session_id, c.id).where(
                    c.id.in_({leader for _, leader in waits}), c.state.in_(("queued", "claimed")),
                    c.dedupe_key == "quota:" + c.session_id,
                )))
            except Exception:
                logger.warning("Quota wait view unavailable for Runs")
                held = set()
            for run, leader in waits:
                if (run["session_id"], leader) in held:
                    run["wait_state"] = "waiting_for_quota"
        session_sites = [site for site in _RUN_PROJECTIONS if site.source == "session"]
        definition_sites = [site for site in _RUN_PROJECTIONS if site.source == "definition"]
        try:
            summaries = self._session_summaries(
                conn,
                {
                    value
                    for run in runs
                    for site in session_sites
                    if (value := run.get(site.id_field))
                },
            )
            # Only sites with no id at all fall back to the legacy key /
            # delivery target, exactly as _session_summary does: a named session
            # that fails to resolve is deleted, not re-labelled as its channel.
            keys = {
                value
                for run in runs
                for site in session_sites
                if not run.get(site.id_field)
                for field in site.key_fields
                if (value := run.get(field))
            }
            key_summaries = self._key_summaries(conn, keys)
            definitions = self._definition_summaries(
                conn,
                {
                    value
                    for run in runs
                    for site in definition_sites
                    if (value := run.get(site.id_field))
                },
            )
            for run in runs:
                for site in _RUN_PROJECTIONS:
                    if site.source == "session":
                        session_id = run.get(site.id_field)
                        summary = self._pick_session_summary(
                            summaries.get(session_id or ""),
                            []
                            if session_id
                            else [key_summaries.get(run.get(field) or "") for field in site.key_fields],
                        )
                    else:
                        summary = definitions.get(run.get(site.id_field) or "") or _BLANK_DEFINITION_SUMMARY
                    if site.payload_key is None:
                        run.update(summary)
                    else:
                        # A nested site says "there is nothing here" with None.
                        # The all-null summary means the opposite — the row was
                        # referenced and is gone — and the UI renders that
                        # differently, so the two must not collapse.
                        run[site.payload_key] = summary if run.get(site.id_field) else None
        except Exception:
            # Degrade to the shape the UI expects rather than a KeyError: every
            # site still produces its field, just empty. Derived from the same
            # table, so a new site cannot leave a hole only the error path hits.
            logger.debug("harness run enrichment failed", exc_info=True)
            blanks = {"session": self._blank_session_summary, "definition": lambda: _BLANK_DEFINITION_SUMMARY}
            for run in runs:
                for site in _RUN_PROJECTIONS:
                    if site.payload_key is not None:
                        run.setdefault(site.payload_key, None)
                        continue
                    for field, blank in blanks[site.source]().items():
                        run.setdefault(field, blank)
        if self._present_harness_agents:
            _present_harness_agents(conn, runs)
        if not self._include_private_metadata:
            from storage.message_deliveries import public_message_metadata

            for run in runs:
                meta = run.get("metadata")
                run["metadata"] = public_message_metadata(meta) if meta else {}
        return runs

    @staticmethod
    def _blank_session_summary() -> dict[str, Any]:
        """The all-null summary: no session resolved. A run whose ``session_id``
        is set but lands here names a session row that no longer exists, and the
        UI says so instead of printing the bare id."""
        return {
            "session_title": None,
            "session_platform": None,
            "session_scope_kind": None,
            "session_label": None,
            "session_project_name": None,
            "session_is_workbench": False,
            "session_openable": False,
        }

    @staticmethod
    def _pick_session_summary(
        by_id: Optional[dict[str, Any]], by_key: list[Optional[dict[str, Any]]]
    ) -> dict[str, Any]:
        """``_session_summary``'s precedence, applied to pre-resolved lookups."""
        for candidate in (by_id, *by_key):
            if candidate:
                return dict(candidate)
        return SQLiteBackgroundTaskStore._blank_session_summary()

    @staticmethod
    def _session_summary(
        conn: Any,
        session_id: Optional[str],
        session_key: Optional[str],
        deliver_key: Optional[str] = None,
    ) -> dict[str, Any]:
        """Resolve a task/watch's bound session into UI-facing display fields.

        A workbench binding (avibe ``project`` scope) carries a concrete
        ``session_id`` and a human ``title`` and is linkable to its chat. A
        legacy IM binding lives in ``session_key``. A ``create_per_run``
        definition has neither — it mints a fresh session each run and stores
        only its target scope in ``deliver_key`` — so that is used as a final
        fallback for the platform + channel label. Key-based targets are never
        linkable (no concrete session to open). Best-effort: never raises into
        the harness list.

        The key fallback applies only when there is no ``session_id`` at all. A
        row that names a session is describing *that* session, and an id that no
        longer resolves means it was deleted — one of the four states the UI
        renders (plan §4.2). Falling through to the delivery key would relabel a
        vanished session as a live IM channel, which matters because a
        ``create_per_run`` execution stores both: its own fresh ``session_id``
        and the definition's ``deliver_key``.
        """
        try:
            if session_id:
                row = conn.execute(
                    SQLiteBackgroundTaskStore._session_summary_query().where(
                        agent_sessions.c.id == session_id
                    ).limit(1)
                ).mappings().first()
                if row is not None:
                    return SQLiteBackgroundTaskStore._summary_from_session_row(row)
            else:
                for key in (session_key, deliver_key):
                    resolved = SQLiteBackgroundTaskStore._summary_from_session_key(conn, key)
                    if resolved is not None:
                        return resolved
        except Exception:
            logger.debug("harness session summary resolution failed", exc_info=True)
        return SQLiteBackgroundTaskStore._blank_session_summary()

    @staticmethod
    def _session_scope_join():
        """A session with its scope, outer-joined — a workbench session may have
        no scope row at all. Shared so the summary projection and the search
        predicate that has to find those same labels cannot drift apart."""
        return agent_sessions.join(scopes, scopes.c.id == agent_sessions.c.scope_id, isouter=True)

    @staticmethod
    def _session_summary_query():
        return select(
            agent_sessions.c.id,
            agent_sessions.c.scope_id,
            agent_sessions.c.title,
            scopes.c.platform,
            scopes.c.scope_type,
            scopes.c.native_id,
            scopes.c.display_name,
            scopes.c.native_type,
        ).select_from(SQLiteBackgroundTaskStore._session_scope_join())

    @staticmethod
    def _summary_from_session_row(row: Any) -> dict[str, Any]:
        platform = (row["platform"] or "").strip()
        scope_type = (row["scope_type"] or "").strip()
        # A presentation fact only — which icon and which label to render. It is
        # deliberately *not* the link rule any more: see ``session_openable``.
        is_workbench = row["scope_id"] is None or platform == "avibe" or scope_type == "project"
        return {
            "session_title": row["title"],
            "session_platform": platform or None,
            "session_scope_kind": scope_type or None,
            "session_label": row["title"] if is_workbench else (row["display_name"] or row["native_id"]),
            # The Project a workbench session lives in, so a surface without the
            # Workbench around it (a desktop notification) can say where it was.
            "session_project_name": (row["display_name"] or None) if scope_type == "project" else None,
            "session_is_workbench": is_workbench,
            "session_openable": session_openable_in_chat(
                session_id=row["id"], scope_native_type=row["native_type"]
            ),
        }

    @staticmethod
    def _session_summaries(conn: Any, session_ids: Iterable[str]) -> dict[str, dict[str, Any]]:
        """``_session_summary``'s id branch for many ids at once. Ids with no
        surviving session row are simply absent from the result."""
        ids = [value for value in dict.fromkeys(session_ids) if value]
        if not ids:
            return {}
        id_list = func.json_each(_json_dumps(ids)).table_valued("value").alias("s_ids")
        rows = conn.execute(
            select(
                agent_sessions.c.id,
                agent_sessions.c.scope_id,
                agent_sessions.c.title,
                scopes.c.platform,
                scopes.c.scope_type,
                scopes.c.native_id,
                scopes.c.display_name,
                scopes.c.native_type,
            ).select_from(
                id_list.join(agent_sessions, agent_sessions.c.id == id_list.c.value).outerjoin(
                    scopes, scopes.c.id == agent_sessions.c.scope_id
                )
            )
        ).mappings()
        return {
            row["id"]: SQLiteBackgroundTaskStore._summary_from_session_row(row)
            for row in rows
        }

    @staticmethod
    def _summary_from_session_key(conn: Any, key: Optional[str]) -> Optional[dict[str, Any]]:
        """Parse a "<platform>::<channel|user>::<native_id>[::thread::<id>]" key
        into a non-linkable session summary, resolving the channel display name.
        Shared by the legacy ``session_key`` and the ``create_per_run``
        ``deliver_key`` paths. Returns None when ``key`` is empty/malformed."""
        parts = SQLiteBackgroundTaskStore._parse_session_key(key)
        if parts is None:
            return None
        platform, scope_type, native_id = parts
        drow = conn.execute(
            select(scopes.c.display_name)
            .where(scopes.c.platform == platform)
            .where(scopes.c.scope_type == scope_type)
            .where(scopes.c.native_id == native_id)
            .limit(1)
        ).mappings().first()
        display_name = drow["display_name"] if drow is not None else None
        return SQLiteBackgroundTaskStore._summary_from_key_parts(parts, display_name)

    @staticmethod
    def _key_summaries(conn: Any, keys: Iterable[str]) -> dict[str, dict[str, Any]]:
        """``_summary_from_session_key`` for many keys in one query."""
        parsed = {key: SQLiteBackgroundTaskStore._parse_session_key(key) for key in dict.fromkeys(keys)}
        triples = {parts for parts in parsed.values() if parts is not None}
        if not triples:
            return {}
        display_names: dict[tuple[str, str, str], Any] = {}
        # Three bound parameters per triple, so the batches are a third the size
        # of an id resolver's. An unpaged harness list on a store with a few
        # hundred legacy-keyed rows is exactly the case that overflows.
        for batch in _id_batches(triples, params_per_value=3):
            rows = conn.execute(
                select(scopes.c.platform, scopes.c.scope_type, scopes.c.native_id, scopes.c.display_name).where(
                    or_(
                        *(
                            and_(
                                scopes.c.platform == platform,
                                scopes.c.scope_type == scope_type,
                                scopes.c.native_id == native_id,
                            )
                            for platform, scope_type, native_id in batch
                        )
                    )
                )
            ).mappings()
            for row in rows:
                display_names[(row["platform"], row["scope_type"], row["native_id"])] = row["display_name"]
        return {
            key: SQLiteBackgroundTaskStore._summary_from_key_parts(parts, display_names.get(parts))
            for key, parts in parsed.items()
            if parts is not None
        }

    @staticmethod
    def _parse_session_key(key: Optional[str]) -> Optional[tuple[str, str, str]]:
        if not key:
            return None
        parts = key.split("::")
        if len(parts) < 3 or not parts[0] or not parts[2]:
            return None
        return parts[0], parts[1], parts[2]

    @staticmethod
    def _summary_from_key_parts(
        parts: tuple[str, str, str], display_name: Optional[str]
    ) -> dict[str, Any]:
        platform, scope_type, native_id = parts
        return {
            "session_title": None,
            "session_platform": platform,
            "session_scope_kind": scope_type,
            "session_label": display_name or native_id,
            "session_project_name": None,
            "session_is_workbench": False,
            # A delivery key names a channel, not a session; there is no id to
            # open even though the label reads like one.
            "session_openable": False,
        }

    @staticmethod
    def _definition_summaries(conn: Any, definition_ids: Iterable[str]) -> dict[str, dict[str, Any]]:
        """Name the task/watch a run came from, in one query.

        Soft-deleted definitions are included on purpose: a run outlives the
        definition that produced it, and "from 夜间巡检 (deleted)" is more
        useful than an orphan id. ``definition_deleted`` lets the UI drop the
        link instead of pointing at a row that is gone.
        """
        ids = [value for value in dict.fromkeys(definition_ids) if value]
        if not ids:
            return {}
        id_list = func.json_each(_json_dumps(ids)).table_valued("value").alias("d_ids")
        rows = conn.execute(
            select(
                run_definitions.c.id,
                run_definitions.c.name,
                run_definitions.c.definition_type,
                run_definitions.c.deleted_at,
            ).select_from(id_list.join(run_definitions, run_definitions.c.id == id_list.c.value))
        ).all()
        return {
            definition_id: {
                "definition_name": name,
                "definition_kind": _DEFINITION_KINDS.get(definition_type),
                "definition_deleted": deleted_at is not None,
            }
            for definition_id, name, definition_type, deleted_at in rows
        }

    @staticmethod
    def _message_payload_json(payload: dict[str, Any]) -> Optional[str]:
        return SQLiteBackgroundTaskStore._payload_json(payload, "message_payload", "message_payload_json")

    @staticmethod
    def _payload_json(payload: dict[str, Any], object_key: str, json_key: str) -> Optional[str]:
        if payload.get(json_key) is not None:
            return payload.get(json_key)
        if payload.get(object_key) is not None:
            return _json_dumps(payload.get(object_key))
        return None
