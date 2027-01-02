"""Per-session turn ownership for the avibe workbench.

Phase 1b of the turn-lifecycle FSM (``docs/plans/avibe-turn-lifecycle-fsm.md``):
introduce ONE owner of a session's turn state so the gate, dispatcher, scheduler,
and restore paths stop reconciling several separate stores. A session has **at
most one active turn** (IDLE ↔ RUNNING; no turn-duration timeout — a long agent
runs until it emits its terminal result or the user Stops it).

``SessionTurnManager`` is wired as ``controller.session_turns``. It is the sole
orchestrator of durable Delivery admission, Turn execution/control, terminal
settlement, and Session backlog policy. Process-local registries project those
owners for live tasks and streaming only.
"""

from __future__ import annotations

import asyncio
import inspect
import itertools
import json
import logging
import re
import sqlite3
import time
import uuid
import weakref
from contextlib import ExitStack, contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, Awaitable, Callable, ContextManager, Iterable, Iterator, Literal, Mapping, Optional, TypeVar

from sqlalchemy import and_, bindparam, exists, func, literal, or_, select, text, update
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import OperationalError

from core import async_timeouts, process_isolation
from core.read_attribution import track_read_op
from config.json_time import utc_now_iso as _utc_now_iso
from core.delivery_target import normalize_message_kind
from core.agent_input import AgentInputMetadata, harness_hint, harness_source, im_dispatch_text
from core.backend_failure import backend_failure_notification_output, harness_run_identity
from core.message_context import (
    TERMINAL_COMMIT_KEY,
    resolve_turn_sink_key,
)
from core.native_dispatch_phase import (
    backend_dispatch_attempted,
    mark_prewrite_user_stop,
    prewrite_failure_evidence,
)
from core.run_settlement import (
    NON_COMPLETING_TURN_SETTLEMENTS,
    SETTLEMENTS_WITHOUT_RESULT,
    SETTLED_BY_BACKEND_DISABLED,
    SETTLED_BY_BACKEND_REFRESH,
    SETTLED_BY_NO_TERMINAL_RESULT,
    SETTLED_BY_REFUSED_CONCURRENT_TURN,
    SETTLED_BY_RESTARTED,
    SETTLED_BY_STOPPED,
    SETTLED_BY_TERMINAL_RESULT,
)
from core.processing_indicator import INTERRUPTED_REACTION_EMOJI, bot_im_indicators, im_receipt_context
from core.services.dispatch import SOURCE_HUMAN, SOURCE_SCHEDULED, dispatch_turn_with_outcome
from core.send_address import old_send_fact
from core.session_handoff import BACKEND_HANDOFF_TURN_KEY
from core.services.agent_steering import (
    SteerOutcome,
    SteerReconcileRequest,
    SteerRequest,
    SteerResult,
    active_steer_identity,
    reconcile_steer_attempt,
    result as steer_result,
    steer_active_turn,
)
from storage import message_revisions, messages_service
from storage import opencode_owner
from storage import message_deliveries as delivery_store
from storage import quota_continuations as quota
from storage import quota_notices
from storage import session_delegations
from storage.rooms import room_of, shown_id, topic_of
from storage.delivery_states import ENQUEUED_SUBMISSION_STATES
from storage.agent_transcript import last_response, recovered_watch_ids
from storage.agent_session_rows import (
    TOPIC_NOT_RUNNABLE, accept_backend_handoff, decode_session_value, is_partner_topic,
    require_runnable_session, reserve_write_lock,
)
from storage.agent_session_rows import try_reserve_write_lock as _try_reserve_write_lock
from storage.archive_writes import live_for_writer, rehydrate
from storage.db import SQLITE_BUSY_TIMEOUT_MS, _is_sqlite_busy, get_cached_sqlite_engine, retry_sqlite_write
from storage.background import (
    OWED_FAILURE_NOTICE_KEY,
    SQLiteBackgroundTaskStore,
    _sqlite_read_snapshot,
    apply_live_agent_run_cancellation_in_connection,
    normalize_run_status,
    run_update_event_transaction,
)
from storage.session_reclaim import reconcile_explicit_overrides
from storage.models import (
    DELIVERY_SESSION_ORDER_PREDICATE,
    agent_runs,
    agent_sessions,
    message_deliveries as delivery_rows,
    messages,
    session_turns as session_turn_rows,
    state_meta,
)
from storage.workbench_sessions_service import derive_session_harness_activities
from core.message_output import MessageOutput, terminal_turn_output
from core.runtime_activation import (
    RuntimeActivationIdentity,
    RuntimeActivationRegistry,
    RuntimeActivationResolution,
)
from modules.agents.catalog import display_name_for_backend
from vibe.i18n import t as i18n_t

if TYPE_CHECKING:
    from modules.im import MessageContext
    from vibe.authorization import AuthorizationContext
    from vibe.remote_access import AuthorizationResolution

logger = logging.getLogger(__name__)
_T = TypeVar("_T")


def _covers_web_bot_input(current: AuthorizationContext, captured: AuthorizationContext) -> bool:
    """The Agent receives the captured principal, including its Project and resource ACL selectors."""
    org_rank = {None: 0, "member": 1, "admin": 2, "owner": 3}
    return bool(
        current.is_remote and captured.is_remote
        and current.subject == captured.subject and current.instance_id == captured.instance_id
        and current.email and current.email.lower() == captured.email
        and (not captured.instance_kind or current.instance_kind == captured.instance_kind)
        and captured.instance_role and current.has_role(captured.instance_role)
        and (captured.instance_access_source != "owner" or current.instance_access_source == "owner")
        and (not captured.organization_id or current.organization_id == captured.organization_id)
        and (not captured.organization_member_id or current.organization_member_id == captured.organization_member_id)
        and org_rank[current.organization_role] >= org_rank[captured.organization_role]
        and captured.group_ids <= current.group_ids
    )


@dataclass(frozen=True)
class _WebBotGrant:
    identity: dict[str, Any]
    binding: dict[str, Any] | None
    resolution: AuthorizationResolution
    decided_at: int


class _RemoteDenial(str):
    def __new__(cls, code: str, unsent_reason: str | None = None):
        value = super().__new__(cls, code)
        value.unsent_reason = unsent_reason
        return value


@dataclass
class _SessionLifecycleState:
    """One live session generation retained only by active lifecycle work."""

    admission_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    operation_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    admission_waiters: int = 0
    epoch: int = 0
    computer_use_admission_closed: bool = False


@dataclass(frozen=True, slots=True)
class SessionLifecycleSnapshot:
    """Strong reference proving which live session generation admitted a turn."""

    _state: _SessionLifecycleState
    epoch: int


@dataclass
class TurnLifecycleAdmission:
    """One idempotent lease bridging turn admission into capture."""

    _state: _SessionLifecycleState
    _released: bool = field(default=False, init=False)

    def release(self) -> None:
        if self._released:
            return
        self._released = True
        self._state.admission_lock.release()


def _accepted_steer_receipt(delivery: dict[str, Any]) -> SteerResult:
    """Rebuild a typed accepted receipt from durable evidence."""

    try:
        payload = json.loads(str(delivery.get("current_receipt_json") or "{}"))
    except (TypeError, ValueError, json.JSONDecodeError):
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    details = payload.get("details")
    if not isinstance(details, dict):
        details = {}
    return steer_result(
        SteerOutcome.ACCEPTED,
        reason=(
            str(payload.get("reason"))
            if payload.get("reason") is not None
            else None
        ),
        **details,
    )


def _turn_event_payload(session_id: str, turn_id: str | None = None) -> dict[str, str]:
    payload = {"session_id": session_id}
    if turn_id:
        payload["turn_id"] = turn_id
    return payload


def _as_backend_activity_item(item: dict[str, Any]) -> dict[str, Any]:
    """Annotate a registry background activity with the unified banner fields.

    The registry (``core/session_activities.py``) is left untouched; we only tag
    its serialized output so a backend activity and a live-derived harness item
    share one shape (``item_kind`` / ``label`` / ``since``) for the banner.
    """
    enriched = dict(item)
    enriched["item_kind"] = "backend_activity"
    enriched["since"] = str(item.get("started_at") or "")
    enriched["label"] = str(item.get("description") or "")
    return enriched


# A queued row's ``metadata[SCHEDULED_PROVENANCE_KEY]`` carries the scheduled run's
# context.platform_specific provenance that the gate must restore when the row is
# finally flushed — so a scheduled run enqueued behind an active turn keeps its
# delivery override / suppression / task attribution + runs as SOURCE_SCHEDULED, not
# a plain human turn (#84). Only immutable source=harness makes this host
# provenance; user metadata cannot establish it.
SCHEDULED_PROVENANCE_KEY = "scheduled_provenance"
SCHEDULED_QUEUE_MERGE_WINDOW_SECONDS = 60
# Release on first writes, or let the next automatic start through if this
# one is slow or orphaned. See the sweeps in docs/plans/turn-start-lots.md.
_START_LOT_SECONDS = 3.0
SCHEDULED_QUEUE_BURST_HINT_THRESHOLD = 3
SCHEDULED_QUEUE_FULL_DETAIL_LIMIT = 3
_SHOW_CHECKPOINT_DEFERRED_START_KEY = "_avibe_show_git_deferred_start"
_SHOW_CHECKPOINT_TERMINAL_PENDING_KEY = "_avibe_show_git_terminal_pending"
_TERMINAL_RESULT_LATCH_KEY = "_avibe_terminal_result_latch"


# The platform_specific keys the FLUSH rebuilds fresh from the session row (avibe
# routing). Everything ELSE the scheduled context carries is delivery / attribution
# provenance to preserve. We capture by EXCLUDING these (a blocklist) rather than
# whitelisting provenance keys, so a delivery field like ``delivery_override`` — what
# ``MessageDispatcher._get_target_context`` actually redirects delivery on — can't be
# silently omitted (Codex P1 #3338692433).
_FLUSH_REBUILT_KEYS = frozenset(
    {"platform", "is_dm", "workbench_session_id", "agent_session_id", "agent_session_target", "turn_token",
     "delivery_source", "harness_members", "harness_late_warning", "original_hardware_input"}
)
_EXECUTION_ROUTING_KEYS = _FLUSH_REBUILT_KEYS | frozenset(
    {
        "vibe_agent_id",
        "vibe_agent_name",
        "scheduled_target_agent_name",
        "native_restart",
        "run_route",
        "resolved_vibe_agent",
    }
)
SCHEDULED_TARGET_AGENT_KEY = "scheduled_target_agent_name"

# Runtimes bound to the controller process: an accepted Turn cannot survive a
# service restart. ``vibey`` runs its loop in this process.
_NON_RESTORABLE_RUNTIME_BACKENDS = frozenset({"claude", "codex", "antigravity", "vibey"})
_MAX_AUTOMATIC_UNKNOWN_START_REPLAYS = 1
_MAX_PREWRITE_START_ATTEMPTS = 3
# A lost Turn whose running commands recovery handed to Watches (recovery.md T2) gets
# this copy, for one Watch and for several, instead of asking for a resend that would
# run them twice; its notice then offers no Retry either (``watch_ids``).
_HANDED_OVER_NOTICE_KEYS = {
    "turn.interrupted.serviceRestart": (
        "turn.interrupted.serviceRestartWatch",
        "turn.interrupted.serviceRestartWatches",
    ),
}
_UNKNOWN_START_REPLAY_INSTRUCTION = (
    "[Avibe recovery: this request may have been delivered before restart. "
    "Before any irreversible action, check whether the work is already complete.]\n\n"
)


@dataclass(frozen=True)
class RuntimeDeliveryObservation:
    session_id: str
    kind: str
    delivery_id: str | None
    delivery_state: str | None
    delivery_version: int | None
    delivery_attempt_id: str | None
    delivery_target_turn_id: str | None
    delivery_expected_native_turn_id: str | None
    turn_id: str | None
    turn_state: str | None
    turn_version: int | None
    start_attempt_id: str | None
    native_turn_id: str | None
    predecessor_turn_id: str | None = None
    predecessor_state: str | None = None
    predecessor_version: int | None = None
    predecessor_control_state: str | None = None
    predecessor_control_mode: str | None = None
    predecessor_control_attempt_id: str | None = None
    predecessor_control_expected_native_turn_id: str | None = None
    predecessor_control_receipt_outcome: str | None = None
    predecessor_successor_delivery_id: str | None = None
    predecessor_successor_turn_id: str | None = None
    predecessor_terminal_outcome: str | None = None
    predecessor_settled_by: str | None = None
    predecessor_terminal_evidence_kind: str | None = None
    predecessor_terminal_evidence_json: str | None = None
    predecessor_terminal_at: str | None = None
    # An open head held for its owner's explicit retry: no recovery can start it.
    awaits_explicit_retry: bool = False
    # Held too, but only until its chat has a model.
    waits_for_a_model: bool = False
    outage_route: tuple[str, str] | None = None
    awaits_input: bool = False


def _is_watch_report_row(row: Mapping[str, Any]) -> bool:
    if row["run_type"] != "watch":
        return False
    from storage.background import is_watch_failure_report

    try:
        metadata = json.loads(row["metadata_json"] or "{}")
    except (ValueError, TypeError):
        return False
    return is_watch_failure_report("watch", metadata)


def _start_replay_count(deliveries: list[dict[str, Any]]) -> int:
    counts: list[int] = []
    for delivery in deliveries:
        try:
            history = json.loads(str(delivery.get("delivery_history_json") or "{}"))
        except (TypeError, ValueError, json.JSONDecodeError):
            history = {}
        events = history.get("events") if isinstance(history, dict) else None
        counts.append(
            sum(
                1
                for event in events or []
                if isinstance(event, dict)
                and event.get("kind") == "start"
                and event.get("outcome") == "restart_replayed"
            )
        )
    return max(counts, default=0)


def _opencode_native_session_id(native_turn_id: str | None) -> str | None:
    value = str(native_turn_id or "").strip()
    if not value.startswith("opencode:"):
        return None
    native_session_id, separator, generation = value[len("opencode:") :].rpartition(":")
    if not separator or not native_session_id or not generation:
        return None
    return native_session_id


def _same_opencode_native_session(
    persisted_native_turn_id: str | None,
    restored_native_turn_id: str | None,
) -> bool:
    persisted_session = _opencode_native_session_id(persisted_native_turn_id)
    return bool(
        persisted_session
        and persisted_session == _opencode_native_session_id(restored_native_turn_id)
    )


def capture_scheduled_provenance(context: "MessageContext") -> dict:
    """Capture the scheduled run's provenance to persist on its queued row so
    flush_queue can restore it (#84):

    - ``message_id`` — the top-level stable ``scheduled:/watch:/webhook:`` native id
      that ``mirror_harness_inbound`` persists the prompt under, and that the
      ``(platform, native_message_id)`` uniqueness dedupes a retried/duplicated
      execution on. The flush's rebuilt context is otherwise ``message_id=None`` so a
      queued retry would lose dedup + native provenance (Codex P2 #3338722672).
    - ``platform_specific`` — the delivery / attribution slice: everything EXCEPT the
      routing keys the flush rebuilds, captured by exclusion so a delivery field like
      ``delivery_override`` can't be silently missed (Codex P1 #3338692433).
    """
    spec = getattr(context, "platform_specific", None) or {}
    captured_spec = {k: v for k, v in spec.items() if k not in _FLUSH_REBUILT_KEYS}
    target = spec.get("agent_session_target")
    if isinstance(target, dict):
        target_agent = str(target.get("agent_name") or "").strip()
        if target_agent:
            captured_spec.setdefault(SCHEDULED_TARGET_AGENT_KEY, target_agent)
    return {
        "message_id": getattr(context, "message_id", None),
        "platform_specific": captured_spec,
    }


def _parse_queue_timestamp(value: Any) -> Optional[datetime]:
    if not value:
        return None
    try:
        text = str(value)
        if text.endswith("Z"):
            text = f"{text[:-1]}+00:00"
        parsed = datetime.fromisoformat(text)
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _answered_message_id(payload: Mapping[str, Any]) -> str:
    """The message in its chat app that this input is. A person's words that run again after a Stop are still that one."""
    said = (payload.get("metadata") or {}).get("carried_native_message_id") if payload.get("author") == "user" else None
    return str(payload.get("native_message_id") or said or "").strip()


def _answers_elsewhere(conn: Connection, delivery: Mapping[str, Any], turn: Mapping[str, Any]) -> bool:
    """Words that wait for the next Turn, whatever they ask for.

    A Turn from before topics came on answers with its end, in the main chat: a topic's words do not join it. And its
    commands run with the rights of the person it began for: nobody else's words join it either.
    """
    return (delivery["id"].startswith(delivery_store.TOPIC_INPUT) and not delivery_store.turn_speech.marked(conn, str(turn["id"]))
            or not delivery_store.for_same_person(conn, delivery, turn))


def _scheduled_provenance(row: dict[str, Any]) -> Optional[dict[str, Any]]:
    return delivery_store.scheduled_delivery_provenance(row)


def _agent_run_merge_definition_id(spec: dict[str, Any]) -> str:
    return "agent_run"


def _batch_harness_sources(leader: dict[str, Any], payloads: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Each Delivery's dispatch provenance in a Harness batch, in batch order.

    Read from each Delivery's own snapshot while it has one; once the batch is accepted
    (a restart recovering it), from what its merged Message kept of each.
    """
    live = [
        spec
        for spec in ((_scheduled_provenance(payload) or {}).get("platform_specific") for payload in payloads)
        if isinstance(spec, dict)
    ]
    if live:
        return live
    kept = (leader.get("metadata") or {}).get("merged_harness_sources")
    if isinstance(kept, list):
        return [spec for spec in kept if isinstance(spec, dict)]
    alone = (_scheduled_provenance(leader) or {}).get("platform_specific")  # A single one is on its Message as it was.
    return [alone] if isinstance(alone, dict) else []


def _scheduled_merge_key(row: dict[str, Any]) -> Optional[tuple[str, ...]]:
    provenance = _scheduled_provenance(row)
    if provenance is None:
        return None
    spec = provenance.get("platform_specific") or {}
    if not isinstance(spec, dict) or spec.get("outage_action_notice") is True:
        return None  # One summary opens its own Turn, never a merged prompt.
    trigger_kind = str(spec.get("task_trigger_kind") or "").strip()
    definition_id = str(spec.get("task_definition_id") or "").strip()
    if trigger_kind == "agent_run" and not definition_id:
        definition_id = _agent_run_merge_definition_id(spec)
    if not trigger_kind or not definition_id:
        return None
    delivery_override = (
        spec.get("delivery_override")
        if isinstance(spec.get("delivery_override"), dict)
        else {}
    )
    delivery_alias = (
        spec.get("scheduled_delivery_alias")
        if isinstance(spec.get("scheduled_delivery_alias"), dict)
        else {}
    )
    stable_agent_key = str(spec.get("vibe_agent_id") or "").strip()
    if not stable_agent_key:
        stable_agent_key = str(
            spec.get("vibe_agent_name")
            or spec.get(SCHEDULED_TARGET_AGENT_KEY)
            or ""
        )
    source_session_id = str(spec.get("source_session_id") or "").strip()
    if not source_session_id and str(spec.get("source_kind") or "").strip() == "agent":
        source_session_id = str(spec.get("source_actor") or "").strip()
    return (
        trigger_kind,
        definition_id,
        stable_agent_key,
        source_session_id,
        str(spec.get("delivery_key_external") or ""),
        str(spec.get("delivery_scope_session_key") or ""),
        str(delivery_override.get("platform") or ""),
        str(delivery_override.get("user_id") or ""),
        str(delivery_override.get("channel_id") or ""),
        str(delivery_override.get("thread_id") or ""),
        str(delivery_alias.get("mode") or ""),
        str(delivery_alias.get("clear_source") or ""),
        str(bool(spec.get("suppress_delivery"))),
        # Echo and failure routing use the leading Delivery's provenance. Keep
        # an owner's private triage input out of ordinary prompt batches.
        str(spec.get("source_kind") == "harness_failure_report"),
        # A batch has one reply-policy hint. Never let an informational input
        # suppress an ordinary request (or inherit its instruction to report).
        str(spec.get("no_reply") is True),
    )


def _collect_delivery_segment(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return the one compatible leading segment a Turn may claim."""

    if not rows:
        return []
    message_identity = delivery_store.message_merge_identity(rows[0])
    scheduled_key = _scheduled_merge_key(rows[0])
    if _scheduled_provenance(rows[0]) is not None and scheduled_key is None:
        return [rows[0]]
    if scheduled_key is not None:
        segment = [rows[0]]
        latest = rows[0]
        for row in rows[1:]:
            previous = _parse_queue_timestamp(latest.get("submitted_at"))
            current = _parse_queue_timestamp(row.get("submitted_at"))
            if (
                delivery_store.message_merge_identity(row) != message_identity
                or _scheduled_merge_key(row) != scheduled_key
                or previous is None
                or current is None
            ):
                break
            delta = (current - previous).total_seconds()
            if delta < 0 or delta > SCHEDULED_QUEUE_MERGE_WINDOW_SECONDS:
                break
            segment.append(row)
            latest = row
        return segment

    segment: list[dict[str, Any]] = []
    for row in rows:
        if _scheduled_provenance(row) is not None:
            break
        if delivery_store.message_merge_identity(row) != message_identity:
            break
        native_message_id = str(row.get("native_message_id") or "").strip()
        if native_message_id:
            if not segment:
                segment.append(row)
            break
        segment.append(row)
    return segment


def _delivery_dispatch_text(delivery: dict[str, Any], *, batch: bool = False) -> str:
    if batch:
        payload = delivery_store.delivery_payload(delivery) if "snapshot_json" in delivery else delivery
        provenance = _scheduled_provenance(payload)
        if provenance and (origin := provenance["platform_specific"].get("im_origin")):
            return im_dispatch_text(origin, payload["text"], batch=True)
    text = str(delivery.get("dispatch_text") or "")
    admission = delivery_store.delivery_admission_context(delivery)
    route = admission.get("message_handler_route")
    if not isinstance(route, dict):
        return text
    payload = delivery_store.delivery_payload(delivery)
    if payload.get("source") != "user" or payload.get("platform") == "avibe":
        return text
    from core.agent_input import without_legacy_metadata
    from modules.agents.subagent_router import parse_subagent_prefix

    original = str(payload.get("text") or "")
    if route.get("subagent_key"):
        parsed = parse_subagent_prefix(original)
        if parsed is not None:
            original = parsed.message
    return without_legacy_metadata(text, original=original, user_id=str(payload.get("author_id") or ""))


def _segment_dispatch_text(segment: list[dict[str, Any]]) -> str:
    texts = [_delivery_dispatch_text(row, batch=len(segment) > 1) for row in segment]
    texts = [text for text in texts if text.strip()]
    leader = segment[0] if segment else {}
    if "snapshot_json" in leader:
        leader = delivery_store.delivery_payload(leader)
    scheduled = _scheduled_merge_key(leader) is not None
    return ("\n\n---\n\n" if scheduled else "\n").join(texts)


def emit_matches_active_turn(sink: dict, context: "MessageContext") -> bool:
    """The ONE active-turn token rule (FSM Phase 2 — collapses the three previously
    duplicated guards: ``_stream_chunk`` completion, ``_is_active_turn``, and
    ``Controller.mark_turn_complete``).

    A live sink WITH a token means an interactive turn is in flight; only its OWN
    result (matching token) is the active turn's. A result whose token DIFFERS or is
    ABSENT is stale — a superseded / stopped / older turn, or a scheduled / watch run
    that carries no token — and must NOT complete the turn (set ``done_event``) or
    settle its dot. Fail-open when the sink itself is tokenless, so non-streaming
    turns still settle. (Chunk FORWARDING is deliberately NOT gated — see
    ``_stream_chunk``; only COMPLETION + dot-settle are.)

    NOTE (no-timeout invariant): with the turn-duration timeout gone, a turn whose
    OWN terminal result is tokenless would hang here forever. The FSM therefore must
    guarantee every terminal result carries the active turn's token (Claude adoption
    / FSM-attached token); this guard is intentionally strict.
    """
    sink_token = sink.get("turn_token")
    ctx_token = (getattr(context, "platform_specific", None) or {}).get("turn_token")
    return not (sink_token is not None and ctx_token != sink_token)


# A Run cancel joining another Stop waits this long for that Stop's receipt.
# Together with one retried Stop it must fit the CLI's 30s cancel timeout.
_RUN_CANCEL_JOIN_WAIT_SECONDS = 10.0
_ROOM_STOP_JOIN_WAIT_SECONDS = 3.0
_RUN_CANCEL_JOIN_POLL_SECONDS = 0.05

@dataclass
class _EarlyStop:
    """One exact interrupt target and the wait observed beside it."""

    turn_id: str
    start_attempt: str | None
    wait_id: str | None
    wait_cut: str | None = None
    unknown_reason: str | None = None
    task: asyncio.Task[None] | None = None
    signaled: bool = False
    initial_delivery_id: str | None = None
    wait_unread: bool = False
    joined: bool = False  # A signal or its writer owned this Turn when the person pressed.

    def matches_wait(self, row: dict[str, Any]) -> bool:
        cut = quota.latest_cut_turn_id(row)
        return cut == self.turn_id or (row["id"] == self.wait_id and cut == self.wait_cut)

    def matches(self, owner: dict[str, Any] | None) -> bool:
        # Before dispatch a re-attempt is still the same work. A receipt,
        # however, may only settle the attempt that received the interrupt.
        if not self.signaled:
            # A start that failed unwritten puts the same input into a new Turn.
            return bool(owner and (owner["id"] == self.turn_id
                                   or owner["initial_delivery_id"] in (self.initial_delivery_id, self.wait_id)))
        return bool(owner and owner["id"] == self.turn_id and owner["start_attempt_id"] == self.start_attempt)


@dataclass
class _ManagedRestart:
    token: str
    released: asyncio.Event = field(default_factory=asyncio.Event)
    task: asyncio.Task[bool] | None = None
    resume_claim_failed: bool = False
    expires_at: float = 0.0
    renew_until: float | None = None
    desktop_holder: str | None = None


@dataclass(frozen=True)
class _ManagedResume:
    receipt: dict[str, Any]
    restart_epoch: int


@dataclass
class Turn:
    """The one active turn for an avibe session — the EXECUTION half of the FSM
    state, keyed by ``session_id`` in ``SessionTurnManager.in_flight``.

    - ``task`` / ``context``: the running dispatch task + the ``MessageContext`` the
      turn STARTED under (so Stop interrupts the backend it actually ran on, even if
      the Chat header later swapped agent/model). ``task`` is the Stop target
      (``/internal/cancel``) and the ``/turn-state`` source.
    Persistent queue policy is deliberately absent. Durable Delivery/Turn ownership
    decides whether backlog may drain across both process lifetime and restart.

    The streaming SINK is deliberately NOT held here: it is keyed by the
    thread-scoped turn-sink key (platform-prefixed, e.g. ``avibe::<id>``) not
    ``session_id``, is registered from the dispatcher on the emit path, and is
    platform-agnostic (an IM stream has a sink but no avibe ``session_id``). See
    ``SessionTurnManager.active_turn_sinks``.
    """

    task: asyncio.Task
    context: "MessageContext"
    started_at: str = ""
    #: WHY this turn's task was cancelled, in the ``core.run_settlement``
    #: vocabulary — set by the canceller BEFORE ``task.cancel()`` so ``_run`` can
    #: attribute the run it owns correctly. User interruption paths set
    #: ``SETTLED_BY_STOPPED`` before invoking the backend because a successful Stop
    #: may emit its terminal result before ``handle_stop`` returns; backend runtime
    #: refresh sets ``SETTLED_BY_BACKEND_REFRESH`` so a routine ``agents.*``
    #: reconciliation is not reported as if the user pressed Stop (Codex P1). It
    #: rides on the Turn so it retires when the turn is popped.
    cancel_settled_by: Optional[str] = None
    #: Transient instruction from the cancellation owner. Service teardown and
    #: backend drain must not start replacement work in the process they are
    #: stopping, even when the semantic outcome is a user Stop. This is Turn-local
    #: cancellation state, not a persistent Session queue hold.
    cancel_defers_queue_resume: bool = False
    logical_turn_id: Optional[str] = None
    delivery_id: Optional[str] = None
    terminal_is_error: bool = False
    computer_use_admission_closed: bool = False
    finishing: bool = False
    resume_dispatch_deferred: bool = False


@dataclass(frozen=True)
class ComputerUseAdmission:
    """One Computer Use request admitted for one live Avibe Session."""

    session_id: str
    turn: Turn = field(repr=False, compare=False)
    logical_turn_id: str | None = None


class _AcceptedInterruptError(Exception):
    """The backend accepted this interrupt, but recording its receipt failed."""


@contextmanager
def _interrupt_receipt(accepted: bool) -> Iterator[None]:
    try:
        yield
    except Exception as exc:
        if not accepted:
            raise
        raise _AcceptedInterruptError from exc


@dataclass(frozen=True)
class DeliveryRequest:
    """Private P0/P1/P3 admission contract owned by ``SessionTurnManager``."""

    session_id: str
    priority: Literal["p0", "p1", "p3"]
    content: str | None = None
    # Empty dispatch text can still carry accepted communication content through
    # attachments. ``None`` preserves the public empty-P0/P1 control semantics.
    has_content: bool | None = None
    delivery_id: str | None = None
    expected_delivery_id: str | None = None
    expected_turn_id: str | None = None
    conversation_reset: bool = False
    person_stop: bool = False
    # Run-level cancellation stops the live Turn whenever this Run's input may
    # have reached it; an input still outside the Turn is canceled alone.
    # Checked under the P0 writer lock.
    cancel_agent_run_id: str | None = None
    # A sender that cancels its own delegated Run already knows the outcome; persist
    # callback suppression before the live owner is asked to stop.
    suppress_agent_run_callback: bool = False
    # The Session whose cancel this is, when the caller is one.
    cancel_agent_run_by: str | None = None
    scope_id: str | None = None
    platform: str = "avibe"
    source: str = "user"
    author: str = "user"
    message_type: str | None = None
    author_id: str | None = None
    author_name: str | None = None
    display_text: str | None = None
    content_json: dict[str, Any] | None = None
    metadata: dict[str, Any] | None = None
    admission_context: dict[str, Any] | None = None
    native_message_id: str | None = None
    parent_native_message_id: str | None = None
    message_kind: str = "unknown"
    # A caller that will immediately promote the durable FIFO head can request
    # P3 admission without the usual idle-session auto-start. This keeps the
    # admission and promotion decision on one post-admission queue snapshot.
    admission_only: bool = False
    # Private P3 producers whose immutable input only exists at Turn claim.
    reserve_when_idle: Callable[[Connection], dict[str, Any] | None] | None = None
    # Evidence belongs to one press, never to a recovery pass or a later press.
    stop_target: _EarlyStop | None = None
    recovering_reservation: bool = False


class IdleReservationDeferred(Exception):
    """No claim: roll the late reservation back with the admission transaction."""


@dataclass(frozen=True)
class DeliveryResult:
    delivery_id: str | None
    message_id: str | None
    state: str
    turn_id: str | None = None
    reason: str | None = None
    # How this input reached its Turn. ``accepted`` alone cannot tell a Delivery
    # that STARTED its own Turn from one that was STEERED into a Turn already
    # running: both settle as ``accepted``. Surfaces that report the admission
    # back to the user need that distinction, because a started Turn already
    # owns its own processing indicator while a steered input has none.
    admission: Literal["", "started", "steered"] = ""
    queue_update_published: bool = field(default=False, compare=False, repr=False)
    joined_attempt_id: str | None = None


@dataclass(frozen=True)
class _StartCompensationOutcome:
    compensated: bool = False
    failed: bool = False
    retired_generation_only: bool = False
    reloaded_head_version: int | None = None


_NO_START_COMPENSATION = _StartCompensationOutcome()


@dataclass(frozen=True)
class _WakeDeliveryOutcome:
    turn_id: str | None = None
    claimed_delivery_ids: frozenset[str] = field(default_factory=frozenset)


_NO_WAKE_OUTCOME = _WakeDeliveryOutcome()


def _delivery_still_claimed_for_turn(
    delivery: dict[str, Any] | None,
    turn_id: str | None,
) -> bool:
    if delivery is None or not turn_id:
        return False
    return delivery.get("state") == "claimed" and str(delivery.get("turn_id") or "") == turn_id


@dataclass(frozen=True)
class TurnSubmissionResult:
    """Routing decision plus the durable queue / delivery-intent outcome."""

    route: Literal["ran", "enqueued"]
    queue_persisted: bool | None = None
    target_was_busy: bool = False
    delivery_status: str | None = None
    delivery_owner_transferred: bool = False
    delivery_state: str | None = field(default=None, compare=False)
    message_id: str | None = field(default=None, compare=False)


@dataclass
class _PendingNativeStart:
    """One off-loop native-start DB commit with strict happens-before barriers."""

    session_id: str
    turn_id: str
    runtime_turn_id: str
    task: asyncio.Task[None]
    #: Somebody waits for it: a Stop, his next words, the end of the Turn. It is written once more at once, and not again.
    awaited: asyncio.Event

    def join(self) -> "asyncio.Future[None]":
        self.awaited.set()
        return asyncio.shield(self.task)


@dataclass
class _PendingDurableTerminal:
    """One delivered outcome, retained while its non-waiting commit finishes."""

    session_id: str
    turn_id: str
    outcome: str
    settled_by: str | None
    evidence_kind: str
    evidence: dict[str, Any] | None
    resume_successors: bool = True
    task: asyncio.Task[dict[str, Any]] | None = None
    result: dict[str, Any] | None = None
    settle_runs: Callable[[], list[str]] | None = None
    publish: Callable[[], None] | None = None
    # Accepted receipts must survive a bounded join that returns before B lands.
    # Key by the exact attempt, never merely the Delivery that may be reused.
    accepted_steers: dict[tuple[str, str], dict[str, Any]] = field(default_factory=dict)
    expected_start_attempt_id: str | None = None
    replay_unknown_start: bool = False
    abandon_unaccepted_start: bool = False
    retire_unwritten_delivery_ids: set[str] | None = None
    retire_unwritten_attempt_outcome: str = "invalid_input"
    is_delivered_outcome: bool = True
    fallback_agent_status: str | None = None
    auto_resume_on_complete: bool = True


@dataclass
class _InFlightTerminalize:
    """One active off-loop ``_terminalize_durable_turn_async`` invocation."""

    turn_id: str
    session_id: str | None
    task: asyncio.Task[Any] | None
    resume_successors: bool = True
    done: asyncio.Event = field(default_factory=asyncio.Event)


@dataclass
class _EndQueueHold:
    rows: dict[tuple[str | None, ...], asyncio.Task[dict]] = field(default_factory=dict)  # Joinable: not answered yet.
    tasks: set[asyncio.Task] = field(default_factory=set)
    released: asyncio.Event = field(default_factory=asyncio.Event)
    expiry: asyncio.TimerHandle | None = None
    resumed: asyncio.Task | None = None

    def allows_wait_retirement(self, _row: dict[str, Any]) -> bool:
        # The off-loop writer may run after a successor creates its own wait.
        return not self.released.is_set()


@dataclass
class _InFlightAdmission:
    """One active off-loop admission whose commit/compensation barriers join."""

    session_id: str
    task: asyncio.Task[Any] | None = None
    done: asyncio.Event = field(default_factory=asyncio.Event)
    shutdown_fenced: bool = False
    steer_attempt_id: str | None = None


def _needs_run_settlement(settled_by: str | None, evidence: dict[str, Any] | None) -> bool:
    # Quota evidence deferred the early writer. Runs still bound after the
    # terminal CAS need its snapshot even if the reservation rolled back.
    return settled_by in SETTLEMENTS_WITHOUT_RESULT or bool((evidence or {}).get("quota_cut"))


@dataclass
class _TerminalizeTxResult:
    """Pure DB outcome of one terminalization transaction before post-commit effects."""

    result: dict[str, Any]
    contended: bool = False
    start_acceptance_unproven: bool = False
    materialized_id: str | None = None
    successors: tuple[str, ...] = ()
    terminal_run_ids: list[str] = field(default_factory=list)
    terminal_turn_snapshot: dict[str, Any] | None = None
    projected_status: str | None = None
    status_changed: bool = False
    requeued_input: bool = False
    claimed_successor_was_linked: bool = False


@dataclass
class _TurnStateRead:
    pending_input_count: int = 0
    harness_activities: list[dict[str, Any]] = field(default_factory=list)
    durable_turn: dict[str, Any] | None = None
    restored_owner: dict[str, Any] | None = None
    projected_running: bool = False


@dataclass(frozen=True)
class _RuntimeStartOwner:
    """Proof that one exact Session runtime boundary owns this transaction."""

    session_id: str
    backend: str
    session_anchor: str
    workdir: str | None
    admitted: bool
    identity: RuntimeActivationIdentity | None = None



# Without statistics SQLite otherwise starts at every accepted Delivery in
# history. CROSS JOIN keeps the live Run seek first, then two primary keys.
_LIVE_ACCEPTED_OWNERS = """
    FROM agent_runs
    CROSS JOIN message_deliveries ON message_deliveries.id = agent_runs.delivery_id
    CROSS JOIN session_turns ON session_turns.id = message_deliveries.turn_id
    WHERE unlikely(agent_runs.status IN ('queued', 'pending', 'running', 'processing'))
      AND message_deliveries.state = 'accepted'
"""


class SessionTurnManager:
    """Owns the live per-session turn state + lifecycle for avibe sessions.

    State (a session has at most one active turn):

    - ``in_flight``: ``session_id -> Turn`` for the active turn — the Stop target
      (``/internal/cancel``) and the ``/turn-state`` projection.
    - ``active_turn_sinks``: the live streaming sink per turn-sink key — the
      streaming half, kept separate on purpose (see ``Turn``).

    ``controller`` reaches the backends + the outbound chokepoint
    (``emit_agent_message``); ``build_context`` rebuilds a session's routing
    ``MessageContext`` for a queued follow-up (injected by the gate because it
    lives in ``internal_server``).
    """

    POINT_WRITER_WAIT_SECONDS = 3.0
    # One database lookup budget for the whole overlap, including any slow
    # steer receipt. Never cancel another writer or infer a refusal on expiry.
    INPUT_ORDER_SECONDS = SQLITE_BUSY_TIMEOUT_MS / 1000
    END_ANSWER_SECONDS = 25.0  # Inside the 30 s End and Send now IPC deadlines.
    END_QUEUE_LIMIT_SECONDS = 75.0  # Allow Claude's 60 s interrupt; Codex may still be waiting.

    # Backoff for re-sending an interruption notice the transport claimed to be
    # ready for and then failed to deliver. Short enough to catch a blip, long
    # enough that a hard outage does not spin; a class attribute so tests can
    # shrink it instead of sleeping.
    LOST_TURN_RETRY_DELAYS: tuple[float, ...] = (5.0, 30.0, 120.0)
    # Backoff for a cut Vibey Turn startup had to leave open (a steer receipt still to
    # be materialized, or a running command no Watch could take yet before its
    # notice), retried like Vibey's own recovery owner retries a Session, then every
    # period.
    RESTART_RECOVERY_RETRY_DELAYS: tuple[float, ...] = (5.0, 30.0, 120.0)
    RESTART_RECOVERY_RETRY_PERIOD: float = 600.0
    #: The start of a Turn is written again so long after a busy database refused it. Each attempt has waited for itself before.
    #: Nobody waits for these pauses (``_PendingNativeStart.awaited``).
    NATIVE_START_RECORD_RETRY_DELAYS: tuple[float, ...] = (0.5, 2.0, 5.0)
    # Match one SQLite busy attempt, without making the controller loop wait.
    # A failed attempt retains its evidence for the runner / recovery's retry.
    TERMINAL_WRITE_RETRY_SECONDS: float = 5.0
    TERMINAL_WRITE_RETRY_DELAY: float = 0.05

    def __init__(
        self,
        controller: Any = None,
        *,
        build_context: Optional[Callable[[str], "MessageContext"]] = None,
    ) -> None:
        self.controller = controller
        self._build_context = build_context
        self._quota_room_sends: set[str] = set()
        self._room_marks: dict[str, tuple[str, str]] = {}
        self._room_stops: dict[object, tuple[str, float]] = {}
        self._engine: Engine | None = None
        self._materialized_publish_loop: asyncio.AbstractEventLoop | None = None
        self._materialized_publish_queue: list[tuple[str, tuple[str, ...], asyncio.Future[None]]] = []
        self._materialized_publish_task: asyncio.Task[None] | None = None
        self._queued_outage_probes: dict[tuple[asyncio.AbstractEventLoop, str, str], asyncio.Task[bool]] = {}
        self._inflight_outage_probes: set[asyncio.Task[bool]] = set()
        self.in_flight: dict[str, Turn] = {}
        self._signaling_stops: dict[str, _EarlyStop] = {}  # stopped evidence and concurrent signal guard
        self._unknown_interrupts: set[str] = set()  # not_active is not proof after an ambiguous signal
        self._early_stops: dict[str, _EarlyStop] = {}
        self._early_stop_waits: dict[str, str] = {}  # wait id -> fencing Turn id
        self._stop_locks: weakref.WeakValueDictionary[str, asyncio.Lock] = weakref.WeakValueDictionary()
        self._pending_terminals: dict[str, _PendingDurableTerminal] = {}
        self._inflight_terminals: dict[str, _InFlightTerminalize] = {}
        self._inflight_admissions: dict[str, _InFlightAdmission] = {}
        # Keep exact attempt ownership for recovery, plus the Session for
        # off-loop maintenance while an adapter dispatch is outstanding.
        self._dispatching_steers: dict[str, str] = {}
        self._draining_pending: set[str] = set()
        self._input_waiters: weakref.WeakValueDictionary[str, asyncio.Event] = weakref.WeakValueDictionary()
        self._dispatching_interrupts: dict[str, object] = {}
        # Proof of a signal awaiting its receipt, not proof of who sent it.
        self._unwritten_acceptances: set[str] = set()
        self._control_writers: dict[tuple[str, str], asyncio.Task] = {}
        self._dispatching_starts: dict[str, str] = {}
        # Only the SQLite writer replaces this snapshot. It owns no inputs:
        # every waiting letter remains in its Session's ordinary FIFO.
        self._automatic_start: tuple[str, float] | None = None
        self._managed_resume_claims: set[asyncio.Future[bool]] = set()
        self._shutting_down: bool = False
        self._managed_restart: _ManagedRestart | None = None
        self._managed_restart_epoch = 0
        self._managed_restart_expiry: asyncio.TimerHandle | None = None
        self._native_terminal_tasks: set[asyncio.Task[None]] = set()
        self._pending_native_starts: dict[str, _PendingNativeStart] = {}
        # When a program had the input of a Turn whose start could not be recorded. The recovery or its end records it.
        self._handed_unrecorded: dict[str, str] = {}
        self._delivery_admission_locks: weakref.WeakValueDictionary[str, asyncio.Lock] = (
            weakref.WeakValueDictionary()
        )
        self._turn_launch_locks: weakref.WeakValueDictionary[str, asyncio.Lock] = (
            weakref.WeakValueDictionary()
        )
        self._turn_terminalize_locks: weakref.WeakValueDictionary[str, asyncio.Lock] = (
            weakref.WeakValueDictionary()
        )
        self._point_writers: dict[str, asyncio.Event] = {}
        self._resetting_conversations: set[str] = set()
        self._end_queue_holders: dict[str, _EndQueueHold] = {}
        self._end_tasks: set[asyncio.Task] = set()
        self._conversation_reset_receipts: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._draining_backends: set[str] = set()
        self.behind_in_turn: set[str] = set()  # Held inputs that the last look found behind the one whose turn it is.
        self._deferred_restart_sessions: dict[str, set[str]] = {}
        # Each owner and waiter holds its lock across acquisition and drain.
        self._queue_recovery_locks: weakref.WeakValueDictionary[str, asyncio.Lock] = (
            weakref.WeakValueDictionary()
        )
        self._session_lifecycle_states: weakref.WeakValueDictionary[
            str, _SessionLifecycleState
        ] = weakref.WeakValueDictionary()
        # Interruption reports owed to turns whose platform was not connected yet
        # when recovery ran, keyed by platform. See ``_report_interrupted_turn``.
        # Keep the reason and presentation name at interruption time: a queued
        # notification must not change from disabled to removed before delivery.
        self._pending_lost_turn_reports: dict[str, list[tuple[str, str, str, str, str, str | None, str | None]]] = {}
        # One in-flight retry task per platform for the reports above.
        self._lost_turn_retry_tasks: dict[str, asyncio.Task[None]] = {}
        # Cut Vibey Turns whose rerun waits for their platform to deliver, held like the
        # reports above: ``(session_id, turn_id)``. The Turn stays open, so another
        # restart reruns it whatever this queue held.
        self._reruns_awaiting_transport: dict[str, list[tuple[str, str]]] = {}
        # Optional startup gate holding recovery-spawned _runner() tasks until
        # startup recovery and readiness finish, preventing thundering-herd
        # contention against the recovery loop itself.
        self._startup_dispatch_gate: asyncio.Event | None = None
        self._startup_gated_turns: set[str] = set()
        self._recovering_finals: set[str] = set()
        self._final_failures: dict[str, int] = {}
        self._slow_reads: dict[str, int] = {}
        # One retry per Session whose cut Vibey Turn startup had to leave open, and what wakes
        # it before its next pass: that Turn settling (a Stop has no runtime to reach then).
        self._restart_recovery_retries: dict[str, asyncio.Task[None]] = {}
        self._restart_recovery_wakes: dict[str, tuple[asyncio.AbstractEventLoop, asyncio.Event]] = {}
        self._owner_observers: dict[str, asyncio.Task] = {}
        self._owner_notices: set[asyncio.Task] = set()
        self._owner_wait_announced: set[str] = set()
        self._restart_ready_at: datetime | None = None
        self._restart_resume_policy: Any = None
        # The live turn sink per TURN SINK KEY. Each is
        # ``{on_chunk, done_event, turn_token}`` — the turn's stream callback +
        # completion event + correlation token. Every dispatched turn registers one,
        # IM/CLI included (``_run`` always passes ``_noop_chunk`` so the turn stays
        # open until the backend's terminal result), which makes this map the
        # turn-concurrency slot for ALL surfaces, not just web Chat.
        #
        # Keyed by ``controller._get_turn_sink_key`` — the THREAD-scoped key, not the
        # channel-scoped ``_get_session_key``. Stable across a session's turns, so a
        # reused agent receiver carrying a stale per-turn context still resolves the
        # current turn's sink; distinct per thread, so a busy forum topic no longer
        # occupies its siblings' slots.
        self.active_turn_sinks: dict[str, dict] = {}

    def hold_startup_dispatches(self) -> asyncio.Event:
        """Hold recovery-spawned runners until startup finishes reaching ready."""
        if self._startup_dispatch_gate is None or self._startup_dispatch_gate.is_set():
            self._startup_dispatch_gate = asyncio.Event()
        return self._startup_dispatch_gate

    def release_startup_dispatches(self) -> None:
        """Release recovery-spawned runners held during startup."""
        gate = self._startup_dispatch_gate
        self._startup_dispatch_gate = None
        if gate is not None:
            gate.set()

    def _sqlite_engine(self) -> Engine:
        if self._engine is None:
            self._engine = get_cached_sqlite_engine()
        return self._engine

    def _restart_resume_coordinator(self):
        if self._restart_resume_policy is None:
            from core.restart_resume import RestartResumeCoordinator

            self._restart_resume_policy = RestartResumeCoordinator()
        return self._restart_resume_policy

    def _write_turn_resume_checkpoint(self, checkpoint: dict[str, Any]) -> dict[str, Any]:
        from storage.turn_resume_checkpoints import (
            compact,
            delete_in_connection,
            upsert_in_connection,
        )

        checkpoint = compact(checkpoint)
        with self._sqlite_engine().begin() as conn:
            reserve_write_lock(conn)
            turn_id = str(checkpoint.get("turn_id") or "")
            turn = delivery_store.get_turn(conn, turn_id)
            if turn is None or turn["state"] not in delivery_store.TURN_OWNER_STATES:
                delete_in_connection(conn, turn_id)
                return {}
            if opencode_owner.waiting(turn):
                return {}
            if (
                str(checkpoint.get("session_id") or "") != str(turn["session_id"])
                or str(checkpoint.get("backend") or "") != str(turn["backend"])
            ):
                raise ValueError("resume checkpoint does not match its durable Turn")
            attempt_id = str(checkpoint.get("start_attempt_id") or "")
            if attempt_id and attempt_id != str(turn.get("start_attempt_id") or ""):
                raise ValueError("resume checkpoint names a stale start attempt")
            return upsert_in_connection(conn, checkpoint)

    async def record_turn_resume_checkpoint(
        self,
        checkpoint: dict[str, Any],
    ) -> dict[str, Any]:
        """Persist backend progress off the controller loop.

        A backend may keep running when this optional evidence write fails. Its
        existing native owner and active-poll record remain authoritative.
        """

        return await asyncio.to_thread(self._write_turn_resume_checkpoint, checkpoint)

    def _durable_schema_available(self) -> bool:
        with self._sqlite_engine().connect() as conn:
            return self._has_durable_schema(conn)

    @staticmethod
    def _has_durable_schema(conn: Connection) -> bool:
        return all(
            conn.dialect.has_table(conn, table)
            for table in ("session_turns", "message_deliveries", "agent_sessions")
        )

    def is_in_flight(self, session_id: Optional[str]) -> bool:
        """True when ``session_id`` has an active (RUNNING) turn."""
        return bool(session_id) and session_id in self.in_flight

    def _session_delivery_lock(self, session_id: str) -> asyncio.Lock:
        locks = getattr(self, "_delivery_admission_locks", None)
        if locks is None:
            locks = weakref.WeakValueDictionary()
            self._delivery_admission_locks = locks
        lock = locks.get(session_id)
        if lock is None:
            lock = asyncio.Lock()
            locks[session_id] = lock
        return lock

    def _session_launch_lock(self, session_id: str) -> asyncio.Lock:
        locks = getattr(self, "_turn_launch_locks", None)
        if locks is None:
            locks = weakref.WeakValueDictionary()
            self._turn_launch_locks = locks
        lock = locks.get(session_id)
        if lock is None:
            lock = asyncio.Lock()
            locks[session_id] = lock
        return lock

    def _turn_terminalize_lock(self, turn_id: str) -> asyncio.Lock:
        locks = getattr(self, "_turn_terminalize_locks", None)
        if locks is None:
            locks = weakref.WeakValueDictionary()
            self._turn_terminalize_locks = locks
        lock = locks.get(turn_id)
        if lock is None:
            lock = asyncio.Lock()
            locks[turn_id] = lock
        return lock

    async def _set_agent_status_async(self, session_id: Optional[str], status: str) -> None:
        if not session_id or self.controller is None:
            return
        set_async = getattr(self.controller, "set_agent_status_async", None)
        if inspect.iscoroutinefunction(set_async):
            await set_async(session_id, status)
        else:
            self.controller.set_agent_status(session_id, status)

    async def _flush_controller_session_bind(self, session_id: Optional[str]) -> None:
        if not session_id or self.controller is None:
            return
        flush = getattr(self.controller, "flush_session_bind", None)
        if inspect.iscoroutinefunction(flush):
            await flush(session_id)

    async def _join_pending_native_start(self, turn_id: str | None) -> None:
        pending_map = getattr(self, "_pending_native_starts", None)
        if not pending_map or not turn_id:
            return
        entry = pending_map.get(str(turn_id))
        if entry is None or entry.task.done():
            return
        try:
            await entry.join()
        except Exception:
            pass

    async def _join_session_native_start(self, session_id: str | None) -> None:
        pending_map = getattr(self, "_pending_native_starts", None)
        if not pending_map or not session_id:
            return
        while True:
            entry = next(
                (
                    item
                    for item in pending_map.values()
                    if item.session_id == session_id and not item.task.done()
                ),
                None,
            )
            if entry is None:
                return
            try:
                await entry.join()
            except Exception:
                pass

    async def _join_all_pending_native_starts(self) -> None:
        pending_map = getattr(self, "_pending_native_starts", None)
        if not pending_map:
            return
        while True:
            entries = [item for item in pending_map.values() if not item.task.done()]
            if not entries:
                return
            await asyncio.gather(
                *(item.join() for item in entries),
                return_exceptions=True,
            )

    async def _join_session_delivery_admission(self, session_id: str | None) -> None:
        if not session_id:
            return
        current_task = asyncio.current_task()
        while True:
            inflight = getattr(self, "_inflight_admissions", {}).get(session_id)
            if inflight is None or inflight.done.is_set() or inflight.task is current_task:
                return
            await inflight.done.wait()

    async def _join_all_delivery_admissions(self, *, fence_shutdown: bool = False) -> None:
        if fence_shutdown:
            self._shutting_down = True
            self.release_startup_dispatches()
        seen: set[int] = set()
        current_task = asyncio.current_task()
        while True:
            entries = [
                entry
                for entry in list(getattr(self, "_inflight_admissions", {}).values())
                if not entry.done.is_set()
                and entry.task is not current_task
                and id(entry) not in seen
            ]
            if not entries:
                return
            for entry in entries:
                seen.add(id(entry))
                if fence_shutdown:
                    entry.shutdown_fenced = True
            await asyncio.gather(*(entry.done.wait() for entry in entries))

    async def _has_active_durable_turn_async(self, session_id: str) -> bool:
        def _check() -> bool:
            if not self._durable_schema_available():
                return False
            with self._sqlite_engine().connect() as conn:
                return delivery_store.active_turn(conn, session_id) is not None

        return bool(await self._run_off_loop(_check))

    def _session_lifecycle_state(
        self,
        raw_session_id: str,
    ) -> _SessionLifecycleState:
        if not isinstance(raw_session_id, str) or not raw_session_id:
            raise ValueError("session lifecycle requires a session id")
        state = self._session_lifecycle_states.get(raw_session_id)
        if state is None:
            state = _SessionLifecycleState()
            self._session_lifecycle_states[raw_session_id] = state
        return state

    def snapshot_session_lifecycle(
        self,
        raw_session_id: str,
    ) -> SessionLifecycleSnapshot:
        """Retain the generation that may attribute one optional capture."""

        state = self._session_lifecycle_state(raw_session_id)
        return SessionLifecycleSnapshot(state, state.epoch)

    def session_lifecycle_snapshot_matches(
        self,
        raw_session_id: str,
        snapshot: object,
    ) -> bool:
        """Revalidate a retained session lifecycle generation."""

        if not isinstance(raw_session_id, str) or not raw_session_id:
            raise ValueError("session lifecycle requires a session id")
        if not isinstance(snapshot, SessionLifecycleSnapshot):
            return False
        state = self._session_lifecycle_states.get(raw_session_id)
        return (
            state is snapshot._state
            and snapshot._state.epoch == snapshot.epoch
        )

    def mark_session_non_admitting(self, raw_session_id: str) -> None:
        """Fence new Computer Use requests for an archived Session."""

        state = self._session_lifecycle_state(raw_session_id)
        state.computer_use_admission_closed = True
        turn = self.in_flight.get(raw_session_id)
        if turn is not None:
            self._close_turn_computer_use_admission(turn)

    async def acquire_lifecycle_admission(
        self,
        raw_session_id: str,
    ) -> TurnLifecycleAdmission:
        """Best-effort lease so a capture can quiesce before a destructive op.

        Turn dispatch must not await this lock. Capture tasks acquire it on
        their own task so a hung sidecar cannot fence the next message.
        """

        state = self._session_lifecycle_state(raw_session_id)
        state.admission_waiters += 1
        try:
            await state.admission_lock.acquire()
        except BaseException:
            state.admission_waiters -= 1
            raise
        state.admission_waiters -= 1
        return TurnLifecycleAdmission(state)

    def _advance_session_lifecycle(
        self,
        raw_session_id: str,
        state: _SessionLifecycleState,
        *,
        abandon_captures: bool = False,
    ) -> None:
        """Invalidate retained snapshots; cancel captures only when asked."""

        if self._session_lifecycle_states.get(raw_session_id) is not state:
            raise RuntimeError("session lifecycle ownership changed")
        state.epoch += 1

    async def run_session_lifecycle(
        self,
        raw_session_id: str,
        operation: Callable[[], Awaitable[Any]],
        *,
        deadline_seconds: float = 5.0,
    ) -> Any:
        """Run a destructive transition without waiting for capture."""

        await self._join_session_delivery_admission(raw_session_id)
        await self._join_session_native_start(raw_session_id)
        await self._flush_controller_session_bind(raw_session_id)
        state = self._session_lifecycle_state(raw_session_id)
        await state.operation_lock.acquire()
        admission = None
        was_computer_use_admission_closed = state.computer_use_admission_closed
        turn = self.in_flight.get(raw_session_id)
        was_turn_computer_use_admission_closed = (
            turn.computer_use_admission_closed if turn is not None else False
        )
        state.computer_use_admission_closed = True
        if turn is not None:
            turn.computer_use_admission_closed = True
        try:
            pre_epoch = state.epoch
            # Lifecycle operations are intentionally non-blocking with respect
            # to delivery. If a capture already owns the admission lock,
            # advance the generation immediately; the capture will revalidate
            # its snapshot and drop without provider I/O. An uncontended lock
            # acquisition completes synchronously on this event loop.
            if state.admission_lock.locked() or state.admission_waiters:
                self._advance_session_lifecycle(
                    raw_session_id,
                    state,
                    abandon_captures=True,
                )
            else:
                admission = await self.acquire_lifecycle_admission(raw_session_id)
            result = await operation()
            if state.epoch == pre_epoch:
                self._advance_session_lifecycle(
                    raw_session_id,
                    state,
                )
            # Only a committed archive revokes input; failed transitions reopen admission.
            if turn is not None and self.in_flight.get(raw_session_id) is turn:
                self._close_turn_computer_use_admission(turn)
            return result
        except BaseException:
            state.computer_use_admission_closed = was_computer_use_admission_closed
            if turn is not None:
                turn.computer_use_admission_closed = (
                    was_turn_computer_use_admission_closed
                )
            raise
        finally:
            if admission is not None:
                admission.release()
            state.operation_lock.release()

    @staticmethod
    def _agent_run_ids_from_spec(spec: Any) -> set[str]:
        """Every ``agent_runs`` id a turn started under this spec is settling."""
        if not isinstance(spec, dict):
            return set()
        found: set[str] = set()
        accepted_ids = spec.get("accepted_agent_run_ids")
        if isinstance(accepted_ids, list):
            for value in accepted_ids:
                execution_id = str(value or "").strip()
                if execution_id:
                    found.add(execution_id)
        primary = str(spec.get("task_execution_id") or "").strip()
        if primary:
            found.add(primary)
        return found

    def _settle_agent_run_ids(
        self,
        run_ids: set[str] | list[str],
        settled_by: Optional[str],
        *,
        retire_job: bool = True,
    ) -> list[str]:
        if settled_by not in SETTLEMENTS_WITHOUT_RESULT or not run_ids:
            return []
        normalized = sorted({str(run_id) for run_id in run_ids if str(run_id).strip()})
        if not normalized:
            return []
        service = (
            getattr(self.controller, "scheduled_task_service", None)
            if self.controller
            else None
        )
        settle = getattr(service, "settle_agent_runs_without_result", None)
        if not callable(settle):
            logger.debug("turn settlement: no harness settlement writer available")
            return []
        try:
            accepts_retire_job = False
            if not retire_job:
                try:
                    sig = inspect.signature(settle)
                    accepts_retire_job = "retire_job" in sig.parameters or any(
                        p.kind is inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
                    )
                except (TypeError, ValueError):
                    accepts_retire_job = False
            options = {"retire_job": False} if (not retire_job and accepts_retire_job) else {}
            return settle(normalized, settled_by=settled_by, **options) or []
        except Exception:
            logger.warning(
                "turn settlement: failed to settle runs %s as %s",
                normalized,
                settled_by,
                exc_info=True,
            )
        return []

    def _settle_agent_run_ids_from_terminal_turn(
        self,
        run_ids: set[str] | list[str],
        turn: dict[str, Any],
        *,
        retire_job: bool = True,
    ) -> list[str]:
        turn_id = str(turn.get("id") or "").strip()
        durable_ids = self.accepted_agent_run_ids_for_turn(turn_id) if turn_id else []
        normalized = sorted(
            {
                str(run_id)
                for run_id in [*run_ids, *durable_ids]
                if str(run_id).strip()
            }
        )
        if not normalized:
            return []
        service = (
            getattr(self.controller, "scheduled_task_service", None)
            if self.controller
            else None
        )
        settle = getattr(service, "settle_agent_runs_from_terminal_turn", None)
        if not callable(settle):
            return self._settle_agent_run_ids(normalized, turn.get("settled_by"), retire_job=retire_job)
        try:
            evidence = json.loads(str(turn.get("terminal_evidence_json") or "{}"))
            if not isinstance(evidence, dict):
                evidence = {}
        except (TypeError, ValueError, json.JSONDecodeError):
            evidence = {}
        if str(turn.get("initial_delivery_id") or "").startswith(delivery_store.TOPIC_INPUT):
            with self._sqlite_engine().connect() as conn:
                if delivery_store.topic_only(conn, turn_id):
                    # As in the dispatcher, private output does not belong to a shared Run.
                    evidence["result_text"] = ""
                    evidence.pop("terminal_error", None)
        try:
            accepts_retire_job = False
            if not retire_job:
                try:
                    sig = inspect.signature(settle)
                    accepts_retire_job = "retire_job" in sig.parameters or any(
                        p.kind is inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
                    )
                except (TypeError, ValueError):
                    accepts_retire_job = False
            options = {"retire_job": False} if (not retire_job and accepts_retire_job) else {}
            return settle(
                normalized,
                turn_id=str(turn["id"]),
                outcome=str(turn.get("terminal_outcome") or "completed"),
                settled_by=str(turn.get("settled_by") or "") or None,
                evidence_kind=str(turn.get("terminal_evidence_kind") or "") or None,
                evidence=evidence,
                **options,
            ) or []
        except Exception:
            logger.warning(
                "turn settlement: failed to settle late accepted runs %s from Turn=%s",
                normalized,
                turn.get("id"),
                exc_info=True,
            )
        return []

    def _settle_turn_owned_agent_runs(self, context: "MessageContext", settled_by: Optional[str]) -> None:
        """Settle the ``agent_runs`` rows this turn owned when no result arrived.

        The turn lane needs its own settlement because the harness cannot do it:
        ``_execute_agent_run`` hands an avibe-targeted run to
        ``session_turn_gate.submit_scheduled`` and returns with
        ``complete_on_return=False`` while the turn is still running, so the outcome
        this turn eventually produces is never seen there (Codex P1). Without this, a
        stopped Workbench run whose backend emits no terminal result stays ``running``
        until the staleness sweep relabels it ``orphaned`` — or forever when the sweep
        is disabled.

        Only a settlement that means "no result is coming" may terminalize the row —
        membership in ``SETTLEMENTS_WITHOUT_RESULT``, not "anything but
        ``terminal_result``". A real terminal output that completes the turn while
        leaving the run to another owner (``turn_only_result``: the requeued Activity
        behind a Claude delivery failure) must be left alone, or its run is failed and
        its callback fired before the retry runs (Codex P1). ``None`` means no sink
        existed, so there is nothing to conclude — do not guess. A coalesced turn settles EVERY id it owns, matching
        ``owned_agent_run_ids``. A plain Chat turn carries no run attribution and no-ops
        here. The write itself is the guarded first-writer-wins one, so racing an honest
        terminal result is safe in both directions.
        """

        run_ids = self._agent_run_ids_from_spec(getattr(context, "platform_specific", None))
        turn_id = str((getattr(context, "platform_specific", None) or {}).get("turn_token") or "").strip()
        if run_ids and turn_id and settled_by in SETTLEMENTS_WITHOUT_RESULT and self._durable_schema_available():
            # A Stop's end carried the reports merged into the Turn on to the next
            # one; their Runs go with them rather than ending ``canceled`` here.
            with self._sqlite_engine().connect() as conn:
                run_ids = set(run_ids) - delivery_store.run_ids_carried_from(conn, run_ids, turn_id)
        self._settle_agent_run_ids(run_ids, settled_by)

    def _reconcile_terminal_agent_runs(self) -> None:
        """Retry exact terminal-snapshot settlement before the stale-run sweep."""

        with self._sqlite_engine().connect() as conn:
            pairs = list(
                conn.execute(
                    text(
                        "SELECT agent_runs.id AS run_id, message_deliveries.turn_id"
                        + _LIVE_ACCEPTED_OWNERS
                        + " AND session_turns.state = 'terminal'"
                    )
                ).mappings()
            )
            run_ids_by_turn: dict[str, list[str]] = {}
            terminal_turns: dict[str, dict[str, Any]] = {}
            for pair in pairs:
                turn_id = str(pair["turn_id"] or "")
                run_id = str(pair["run_id"] or "")
                if not turn_id or not run_id:
                    continue
                run_ids_by_turn.setdefault(turn_id, []).append(run_id)
            for turn_id in run_ids_by_turn:
                turn = delivery_store.get_turn(conn, turn_id)
                if turn is not None:
                    terminal_turns[turn_id] = turn
        for turn_id, run_ids in run_ids_by_turn.items():
            turn = terminal_turns.get(turn_id)
            if turn is not None:
                self._settle_agent_run_ids_from_terminal_turn(run_ids, turn)

    @staticmethod
    def _append_accepted_agent_run_ids(spec: dict[str, Any], run_ids: list[str]) -> None:
        accepted = spec.get("accepted_agent_run_ids")
        values = list(accepted) if isinstance(accepted, list) else []
        for run_id in run_ids:
            normalized = str(run_id or "").strip()
            if normalized and normalized not in values:
                values.append(normalized)
        if values:
            spec["accepted_agent_run_ids"] = values

    def _attach_accepted_agent_runs(
        self,
        *,
        session_id: str,
        turn_id: str,
        run_ids: list[str],
        context: Optional["MessageContext"],
    ) -> None:
        if not run_ids:
            return
        projected = self.in_flight.get(session_id)
        if projected is not None and projected.logical_turn_id == turn_id:
            if projected.context.platform_specific is None:
                projected.context.platform_specific = {}
            self._append_accepted_agent_run_ids(
                projected.context.platform_specific,
                run_ids,
            )
        context_token = str(
            ((getattr(context, "platform_specific", None) or {}).get("turn_token") or "")
        )
        if context is not None and context_token == turn_id:
            if context.platform_specific is None:
                context.platform_specific = {}
            self._append_accepted_agent_run_ids(context.platform_specific, run_ids)
        for sink in self.active_turn_sinks.values():
            if str(sink.get("turn_token") or "") == turn_id:
                self._append_accepted_agent_run_ids(sink, run_ids)

    def _project_owned_agent_run_ids(
        self,
        candidate_run_ids: Optional[set[str]] = None,
    ) -> set[str]:
        """Read Run ownership without reconciling or settling lifecycle state."""

        candidates = (
            {str(run_id) for run_id in candidate_run_ids if str(run_id or "").strip()}
            if candidate_run_ids is not None
            else None
        )

        def _eligible(run_ids: set[str]) -> set[str]:
            return run_ids if candidates is None else run_ids & candidates

        owned: set[str] = set()
        for turn in list(self.in_flight.values()):
            owned |= _eligible(
                self._agent_run_ids_from_spec(
                    getattr(turn.context, "platform_specific", None)
                )
            )
        for sink in list(self.active_turn_sinks.values()):
            owned |= _eligible(self._agent_run_ids_from_spec(sink))
        if self._durable_schema_available() and candidates != set():
            stmt = (
                select(agent_runs.c.id)
                .join(
                    delivery_rows,
                    delivery_rows.c.id == agent_runs.c.delivery_id,
                )
                .where(
                    agent_runs.c.status.in_(
                        ["queued", "pending", "running", "processing"]
                    )
                )
                .where(delivery_rows.c.state != "retired")
            )
            if candidates is not None:
                stmt = (
                    stmt.outerjoin(
                        session_turn_rows,
                        session_turn_rows.c.id == delivery_rows.c.turn_id,
                    )
                    .where(agent_runs.c.id.in_(candidates))
                    .where(
                        or_(
                            delivery_rows.c.turn_id.is_(None),
                            session_turn_rows.c.state.in_(
                                delivery_store.TURN_OWNER_STATES
                            ),
                        )
                    )
                )
            with self._sqlite_engine().connect() as conn:
                owned.update(
                    str(run_id)
                    for run_id in conn.execute(stmt).scalars()
                )
        return owned

    def snapshot_owned_agent_run_ids(self, candidate_run_ids: set[str]) -> set[str]:
        """Expose the side-effect-free ownership projection to operator views."""

        return self._project_owned_agent_run_ids(candidate_run_ids)

    def owned_agent_run_ids(self) -> set[str]:
        """Reconcile terminal turns, then return every currently owned Run id."""

        if self._durable_schema_available():
            self._reconcile_terminal_agent_runs()
        return self._project_owned_agent_run_ids()

    def accepted_agent_run_ids_for_turn(self, turn_id: str) -> list[str]:
        """Read restart-stable Run attribution for one exact logical Turn."""

        if not turn_id or not self._durable_schema_available():
            return []
        with self._sqlite_engine().connect() as conn:
            return delivery_store.accepted_agent_run_ids_for_turn(conn, turn_id)

    def record_turn_reply(self, turn_id: str, text: str) -> bool:
        """Record a delivered reply's Run copy on its live Turn (blocking; call off the loop)."""

        if not turn_id or not self._durable_schema_available():
            return False
        with self._sqlite_engine().begin() as conn:
            return delivery_store.record_turn_reply(conn, turn_id, text)

    def turn_last_reply(self, turn_id: str) -> Optional[str]:
        """The Run copy of the Turn's last delivered reply (blocking; call off the loop)."""

        if not turn_id or not self._durable_schema_available():
            return None
        with self._sqlite_engine().connect() as conn:
            return delivery_store.turn_last_reply(conn, turn_id)

    def snapshot_active_session_ids(self) -> set[str]:
        """Local Turn owners only; maintenance checks durable owners in its own snapshot."""
        # Copy each registry before iteration: the controller loop owns them,
        # and can hand off an admission while the maintenance thread runs.
        sessions = set(self._inflight_admissions)
        sessions.update(self._dispatching_starts.copy().values())
        sessions.update(self._dispatching_steers.copy().values())
        sessions.update(self.in_flight.copy())
        for owners in (self._pending_native_starts, self._inflight_terminals, self._pending_terminals):
            sessions.update(owner.session_id for owner in owners.copy().values() if owner.session_id)
        return sessions

    def busy_session_ids(self) -> set[str]:
        """Sessions whose gate is occupied by a live turn RIGHT NOW.

        This is the exemption the staleness sweep needs for the ``queue_hold_expired``
        class, and it is deliberately NOT expressible through
        :meth:`owned_agent_run_ids`: a run the gate parked behind a live turn is not one
        the live turn is executing, so it has no owner to report it, yet it is not
        abandoned either — ``flush_queue`` will pick it up when the turn ends. Without
        this, a legitimate Workbench turn lasting longer than the hold TTL had its own
        queued follower failed underneath it (Codex P2).

        ``in_flight`` covers live tasks in this process. A restored native runtime can
        instead be owned only by ``session_turns``; ``submit`` treats that durable owner
        as busy too, so the sweep projection must use the same combined predicate.
        Sinks are not unioned in here: they are keyed by session KEY, not session id,
        and a streaming turn always has one of those two owners.
        """
        busy = {session_id for session_id in list(self.in_flight) if session_id}
        if self._durable_schema_available():
            with self._sqlite_engine().connect() as conn:
                busy |= delivery_store.session_ids_with_live_turns(conn)
        return busy

    def person_began_turn(self, turn_id: str) -> bool:
        """For the Hub gateway, from a worker thread."""

        with self._sqlite_engine().connect() as conn:
            return delivery_store.person_began_turn(conn, turn_id)

    def failed_before(self, turn_id: str, backend: str, model: str) -> datetime | None:
        """For the Hub gateway, from a worker thread."""

        with self._sqlite_engine().connect() as conn:
            return quota.failed_before(conn, turn_id, (backend, model))

    def model_hub_turn_id_for_task(
        self,
        task: Optional[asyncio.Task] = None,
    ) -> Optional[str]:
        """Return the existing FSM turn token owned by ``task``.

        Model Hub launch resolution runs inside the turn's dispatch task. IM and
        CLI calls do not enter this registry, so they intentionally return no id.
        """

        owner = task or asyncio.current_task()
        if owner is None:
            return None
        for turn in list(self.in_flight.values()):
            if turn.task is not owner or turn.task.done():
                continue
            token = str(
                (getattr(turn.context, "platform_specific", None) or {}).get(
                    "turn_token"
                )
                or ""
            ).strip()
            return token or None
        return None

    def _mark_model_hub_turn_finishing(
        self,
        context_or_turn_id: "MessageContext | str | None",
        *,
        fallback_turn_id: Optional[str] = None,
    ) -> None:
        runtime = getattr(self.controller, "model_hub_runtime", None)
        mark_finishing = getattr(runtime, "mark_turn_finishing", None)
        if isinstance(context_or_turn_id, str):
            turn_id = context_or_turn_id.strip()
        else:
            turn_id = str(
                (getattr(context_or_turn_id, "platform_specific", None) or {}).get(
                    "turn_token"
                )
                or fallback_turn_id
                or ""
            ).strip()
        if not turn_id or not callable(mark_finishing):
            return
        try:
            mark_finishing(turn_id)
        except Exception:
            logger.debug(
                "Model Hub finishing mark failed for turn=%s",
                turn_id,
                exc_info=True,
            )

    def _settle_model_hub_turn(
        self,
        context: "MessageContext",
        settled_by: Optional[str],
    ) -> asyncio.Task[None] | None:
        runtime = getattr(self.controller, "model_hub_runtime", None)
        settle = getattr(runtime, "settle_turn", None)
        turn_id = str(
            (getattr(context, "platform_specific", None) or {}).get("turn_token")
            or ""
        ).strip()
        if not turn_id or not callable(settle):
            return
        try:
            from modules.agents.model_hub import (
                launch_for_context,
                turn_mode_for_context,
            )

            launch = launch_for_context(context)
            mode = turn_mode_for_context(context)
            if mode is None and launch is not None:
                mode = "direct" if launch.channel == "direct" else "hub"
            return settle(
                turn_id,
                settled_by=settled_by,
                ts=_utc_now_iso(),
                mode=mode,
            )
        except Exception:
            logger.warning(
                "Model Hub provenance settlement failed for turn=%s",
                turn_id,
                exc_info=True,
            )

    def bind_context(self, build_context: Callable[[str], "MessageContext"]) -> None:
        """Inject the routing-context builder (it lives in ``internal_server``) once
        the gate is built, so ``flush_queue`` can rebuild a queued follow-up's
        routing from the current session row."""
        self._build_context = build_context

    def _context_backend(self, context: "MessageContext", *, captured_only: bool = False) -> str:
        spec = getattr(context, "platform_specific", None) or {}
        target = spec.get("agent_session_target")
        backend = str(target.get("agent_backend") or "").strip() if isinstance(target, dict) else ""
        if backend:
            return backend
        resolved = spec.get("resolved_vibe_agent")
        if isinstance(resolved, dict):
            backend = str(resolved.get("backend") or "").strip()
            if backend:
                return backend
        if captured_only:
            return ""
        resolver = getattr(self.controller, "resolve_agent_for_context", None)
        if callable(resolver):
            try:
                return str(resolver(context) or "").strip()
            except Exception:
                logger.debug("Failed to resolve inherited backend for restart drain", exc_info=True)
        service = getattr(self.controller, "agent_service", None)
        return str(getattr(service, "default_agent", "") or "").strip()

    def begin_backend_drain(self, backend: str) -> None:
        self._draining_backends.add(backend)
        self._deferred_restart_sessions.setdefault(backend, set())

    async def end_backend_drain(self, backend: str, *, resume_deferred: bool = True) -> None:
        self._draining_backends.discard(backend)
        session_ids = self._deferred_restart_sessions.pop(backend, set())
        if not resume_deferred:
            return
        for session_id in sorted(session_ids):
            if not self.is_in_flight(session_id):
                if self._durable_schema_available():
                    await self._resume_post_terminal(session_id)
                else:
                    await self.flush_queue(session_id)

    def active_session_ids_for_backend(self, backend: str) -> set[str]:
        return {
            session_id
            for session_id, turn in self.in_flight.items()
            if not turn.task.done() and self._context_backend(turn.context) == backend
        }

    def active_runtime_session_ids_for_backend(self, backend: str) -> set[str]:
        """Active Sessions that actually entered the old backend generation."""
        active = {
            session_id
            for session_id, turn in self.in_flight.items()
            if not turn.task.done()
            and self._context_backend(turn.context) == backend
            and bool(
                (getattr(turn.context, "platform_specific", None) or {}).get(
                    "agent_runtime_turn_token"
                )
            )
        }
        if self._durable_schema_available():
            with self._sqlite_engine().connect() as conn:
                active |= delivery_store.active_runtime_session_ids_for_backend(
                    conn,
                    backend,
                )
        return active

    @staticmethod
    async def _noop_chunk(_envelope: dict) -> None:
        # Chunks are discarded — the browser renders from ``message.new``.
        return None

    def _delivery_context(self, session_id: str) -> "MessageContext":
        if self._build_context is None:
            raise RuntimeError("Session delivery context builder is not bound")
        return self._build_context(session_id)

    async def _steer_input_metadata(self, deliveries: list[dict[str, Any]]) -> AgentInputMetadata | None:
        """Attribute the inserted input to its sender, independently of the active Turn."""
        handler = getattr(self.controller, "message_handler", None)
        prepare = getattr(handler, "prepare_input_metadata", None)
        if not callable(prepare) or not inspect.iscoroutinefunction(prepare):
            return None
        def hydrate():
            context = self._delivery_context(str(deliveries[0]["session_id"]))
            payload = self._hydrate_delivery_batch_context(context, deliveries)
            scheduled = payload.get("source") == "harness"
            if scheduled:
                self._restore_scheduled_dispatch_context(context, deliveries[0])
            return context, scheduled

        context, scheduled = await self._run_off_loop(hydrate)
        return await prepare(context, human=not scheduled)

    def _restore_scheduled_dispatch_context(
        self,
        context: "MessageContext",
        delivery: dict[str, Any],
    ) -> None:
        with self._sqlite_engine().connect() as conn:
            payload = delivery_store.execution_delivery_payload(conn, delivery)
        provenance = delivery_store.scheduled_delivery_provenance(payload)
        preserved = (
            provenance.get("platform_specific")
            if isinstance(provenance, dict)
            else None
        )
        if not isinstance(preserved, dict):
            return
        spec = dict(getattr(context, "platform_specific", None) or {})
        spec.update(
            {
                key: value
                for key, value in preserved.items()
                if key not in _EXECUTION_ROUTING_KEYS
            }
        )
        context.platform_specific = spec

    @staticmethod
    def _apply_delivery_binding_provenance(
        context: "MessageContext",
        delivery: dict[str, Any],
    ) -> "MessageContext":
        """Overlay only the exact queued Delivery's routing provenance."""
        provenance = delivery_store.scheduled_delivery_provenance(delivery_store.delivery_payload(delivery))
        preserved = provenance.get("platform_specific") if isinstance(provenance, dict) else None
        if not isinstance(preserved, dict):
            return context
        spec = dict(getattr(context, "platform_specific", None) or {})
        for key in (
            "vibe_agent_id",
            "vibe_agent_name",
            SCHEDULED_TARGET_AGENT_KEY,
            "resolved_vibe_agent",
            "agent_run_target",
        ):
            if key in preserved:
                spec[key] = preserved[key]
        context.platform_specific = spec
        return context

    @staticmethod
    def _binding_native(binding: dict[str, Any]) -> str:
        return str(decode_session_value(binding.get("native_session_id")) or "").strip()

    @staticmethod
    def _binding_metadata(binding: dict[str, Any]) -> dict[str, Any]:
        raw_metadata = binding.get("metadata_json")
        try:
            metadata = json.loads(raw_metadata) if raw_metadata else {}
        except (TypeError, ValueError):
            metadata = {}
        return metadata if isinstance(metadata, dict) else {}

    def _context_vibe_agent_binding(self, context: "MessageContext") -> dict[str, str]:
        spec = getattr(context, "platform_specific", None) or {}
        resolver = getattr(self.controller, "resolve_vibe_agent_for_context", None)
        agent = None
        has_explicit_override = False
        if callable(resolver):
            override_agent_id = str(spec.get("vibe_agent_id") or "").strip()
            override_agent_name = str(
                spec.get("vibe_agent_name")
                or spec.get(SCHEDULED_TARGET_AGENT_KEY)
                or ""
            ).strip()
            has_explicit_override = bool(override_agent_id or override_agent_name)
            resolve_kwargs: dict[str, Any] = {"required": has_explicit_override}
            if override_agent_id:
                resolve_kwargs["override_agent_id"] = override_agent_id
            if override_agent_name:
                resolve_kwargs["override_agent_name"] = override_agent_name
            try:
                agent = resolver(context, **resolve_kwargs)
            except Exception:
                if has_explicit_override:
                    raise
                logger.debug(
                    "Failed to resolve inherited Vibe Agent before Session binding",
                    exc_info=True,
                )
            if has_explicit_override and agent is None:
                raise RuntimeError("Explicit Vibe Agent override could not be resolved")
        if agent is not None:
            return {
                "agent_id": str(getattr(agent, "id", None) or "").strip(),
                "agent_name": str(getattr(agent, "name", None) or "").strip(),
                "agent_backend": str(getattr(agent, "backend", None) or "").strip(),
            }
        resolved = spec.get("resolved_vibe_agent")
        if isinstance(resolved, dict):
            return {
                "agent_id": str(resolved.get("id") or "").strip(),
                "agent_name": str(resolved.get("name") or "").strip(),
                "agent_backend": str(resolved.get("backend") or "").strip(),
            }
        return {"agent_id": "", "agent_name": "", "agent_backend": ""}

    @staticmethod
    def _binding_projection_is_stale(
        context: "MessageContext",
        binding: dict[str, Any],
    ) -> bool:
        spec = getattr(context, "platform_specific", None) or {}

        # Scheduled/CLI deliveries may intentionally run a Session through a
        # different Agent for this one execution. Their top-level identity is the
        # explicit request, not a stale copy of the Session row, so durable context
        # refresh must not overwrite it.
        if (spec.get("task_trigger_kind") or spec.get("turn_source") == SOURCE_SCHEDULED) and any(
            spec.get(key) for key in ("vibe_agent_id", "vibe_agent_name")
        ):
            for key, binding_key in (
                ("vibe_agent_id", "agent_id"),
                ("vibe_agent_name", "agent_name"),
            ):
                supplied = str(spec.get(key) or "").strip()
                if supplied and supplied != str(binding.get(binding_key) or "").strip():
                    return False
            if (
                spec.get(SCHEDULED_TARGET_AGENT_KEY)
                and str(spec.get(SCHEDULED_TARGET_AGENT_KEY)).strip() != str(binding.get("agent_name") or "").strip()
            ):
                return False

        durable_session_id = str(binding.get("id") or "").strip()
        for projection, identity_key in (
            (spec.get("agent_session_target"), "id"),
            (spec.get("agent_run_target"), "agent_session_id"),
        ):
            if not isinstance(projection, dict):
                continue
            projection_id = str(projection.get(identity_key) or "").strip()
            if projection_id and durable_session_id and projection_id != durable_session_id:
                return False

        def differs(
            projection: dict[str, Any],
            *,
            identity_key: str,
            require_backend: bool,
        ) -> bool:
            if str(projection.get(identity_key) or "").strip() != str(
                binding.get("id") or ""
            ).strip():
                # A context without the durable Session identity may carry a
                # deliberate per-run target (scheduled/CLI), not a stale Session
                # projection. The delivery backend must respect that target.
                return False
            if require_backend and not str(projection.get("agent_backend") or "").strip():
                return True
            for key in (
                "id",
                "agent_id",
                "agent_name",
                "agent_backend",
                "agent_variant",
                "model",
                "reasoning_effort",
            ):
                if key in projection and str(projection.get(key) or "").strip() != str(binding.get(key) or "").strip():
                    return True
            if "metadata" in projection and projection.get("metadata") != SessionTurnManager._binding_metadata(binding):
                return True
            # A Delivery admitted before a backend switch still carries the native
            # the switch replaced; resuming it on the new backend would fail.
            if (
                "native_session_id" in projection
                and "native_session_id" in binding
                and str(projection.get("native_session_id") or "").strip()
                != SessionTurnManager._binding_native(binding)
            ):
                return True
            return False

        session_target = spec.get("agent_session_target")
        if isinstance(session_target, dict) and differs(
            session_target,
            identity_key="id",
            require_backend=True,
        ):
            return True
        run_target = spec.get("agent_run_target")
        if isinstance(run_target, dict) and differs(
            run_target,
            identity_key="agent_session_id",
            require_backend=True,
        ):
            return True
        resolved_agent = spec.get("resolved_vibe_agent")
        if isinstance(resolved_agent, dict):
            for key, binding_key in (
                ("id", "agent_id"),
                ("name", "agent_name"),
                ("backend", "agent_backend"),
            ):
                if str(resolved_agent.get(key) or "").strip() != str(binding.get(binding_key) or "").strip():
                    return True
        if any(
            isinstance(projection, dict)
            and str(projection.get(identity_key) or "").strip() == str(binding.get("id") or "").strip()
            for projection, identity_key in (
                (session_target, "id"),
                (run_target, "agent_session_id"),
            )
        ):
            for key, binding_key in (
                ("vibe_agent_id", "agent_id"),
                ("vibe_agent_name", "agent_name"),
            ):
                if spec.get(key) and str(spec.get(key)).strip() != str(
                    binding.get(binding_key) or ""
                ).strip():
                    return True
        return False

    @staticmethod
    def _apply_session_binding_to_context(
        context: "MessageContext",
        binding: dict[str, Any],
    ) -> None:
        spec = dict(getattr(context, "platform_specific", None) or {})
        target = spec.get("agent_session_target")
        target = dict(target) if isinstance(target, dict) else {}
        target_id = str(target.get("id") or "").strip()
        if not target_id or target_id == str(binding.get("id") or "").strip():
            target.update(
                {
                    "id": binding.get("id"),
                    "agent_id": binding.get("agent_id"),
                    "agent_name": binding.get("agent_name"),
                    "agent_backend": binding.get("agent_backend"),
                    "agent_variant": binding.get("agent_variant"),
                    "model": binding.get("model"),
                    "reasoning_effort": binding.get("reasoning_effort"),
                    "metadata": SessionTurnManager._binding_metadata(binding),
                }
            )
            if "native_session_id" in binding:
                target["native_session_id"] = SessionTurnManager._binding_native(binding)
        spec["agent_session_target"] = target
        # Keep every routing projection on the same durable winner. MessageHandler
        # and Controller prefer these cached fields over agent_session_target, so
        # leaving an old top-level value would route a newly bound turn elsewhere.
        agent_id = str(binding.get("agent_id") or "").strip()
        agent_name = str(binding.get("agent_name") or "").strip()
        spec["vibe_agent_id"] = agent_id or None
        spec["vibe_agent_name"] = agent_name or None
        if agent_id or agent_name:
            spec["resolved_vibe_agent"] = {
                "id": agent_id or None,
                "name": agent_name or None,
                "backend": binding.get("agent_backend"),
            }
        else:
            spec.pop("resolved_vibe_agent", None)
        run_target = spec.get("agent_run_target")
        if (
            isinstance(run_target, dict)
            and str(run_target.get("agent_session_id") or "").strip() == str(binding.get("id") or "").strip()
        ):
            run_target = dict(run_target)
            run_target.update(
                {
                    "agent_session_id": binding.get("id"),
                    "agent_id": binding.get("agent_id"),
                    "agent_name": binding.get("agent_name"),
                    "agent_backend": binding.get("agent_backend"),
                    "agent_variant": binding.get("agent_variant"),
                    "model": binding.get("model"),
                    "reasoning_effort": binding.get("reasoning_effort"),
                }
            )
            if "native_session_id" in binding:
                run_target["native_session_id"] = SessionTurnManager._binding_native(binding)
            spec["agent_run_target"] = run_target
        context.platform_specific = spec

    @staticmethod
    def _session_binding_columns() -> tuple[Any, ...]:
        return (
            agent_sessions.c.id,
            agent_sessions.c.agent_id,
            agent_sessions.c.agent_name,
            agent_sessions.c.agent_backend,
            agent_sessions.c.agent_variant,
            agent_sessions.c.model,
            agent_sessions.c.reasoning_effort,
            agent_sessions.c.native_session_id,
            agent_sessions.c.metadata_json,
            agent_sessions.c.status,
        )

    def _delivery_backend_in_transaction(
        self,
        conn: Connection,
        session_id: str,
        context: "MessageContext",
        *,
        resolved_agent: dict[str, str] | None = None,
        requested_backend: str | None = None,
    ) -> tuple[str, "MessageContext"]:
        """Resolve and persist a Session route while the caller owns the writer lock."""
        columns = self._session_binding_columns()
        binding = conn.execute(select(*columns).where(agent_sessions.c.id == session_id)).mappings().one_or_none()
        durable_backend = str((binding or {}).get("agent_backend") or "").strip()
        if durable_backend:
            if self._binding_projection_is_stale(context, dict(binding)):
                self._apply_session_binding_to_context(context, dict(binding))
            return durable_backend, context

        if resolved_agent is None:
            resolved_agent = self._context_vibe_agent_binding(context)
        requested_backend = requested_backend or (resolved_agent["agent_backend"] or self._context_backend(context))
        if not requested_backend:
            raise RuntimeError(f"Session {session_id} has no resolved backend")

        # An agentless Workbench Session is valid until its first turn resolves the
        # global default Agent. Materialize that decision before crossing the runtime
        # ownership gate; otherwise a queued Delivery is durable while its route is not.
        if binding is not None and binding["status"] == "active" and not str(binding["agent_backend"] or "").strip():
            values: dict[str, Any] = {
                "agent_backend": requested_backend,
                "updated_at": _utc_now_iso(),
            }
            if str(binding["agent_variant"] or "").strip() in {"", "default"}:
                values["agent_variant"] = requested_backend
            if resolved_agent["agent_id"] and not binding["agent_id"]:
                values["agent_id"] = resolved_agent["agent_id"]
            if resolved_agent["agent_name"] and not binding["agent_name"]:
                values["agent_name"] = resolved_agent["agent_name"]
            stored_metadata = self._binding_metadata(dict(binding))
            reconciled_metadata = reconcile_explicit_overrides(stored_metadata)
            if reconciled_metadata != stored_metadata:
                values["metadata_json"] = json.dumps(
                    reconciled_metadata,
                    separators=(",", ":"),
                    ensure_ascii=False,
                )
            conn.execute(
                update(agent_sessions)
                .where(agent_sessions.c.id == session_id)
                .where(agent_sessions.c.status == "active")
                .where(
                    or_(
                        agent_sessions.c.agent_backend == "",
                        agent_sessions.c.agent_backend.is_(None),
                    )
                )
                .values(**values)
            )
            binding = conn.execute(select(*columns).where(agent_sessions.c.id == session_id)).mappings().one_or_none()

        if binding is not None:
            binding_payload = dict(binding)
            self._apply_session_binding_to_context(context, binding_payload)
            durable_backend = str(binding_payload.get("agent_backend") or "").strip()
            if durable_backend:
                return durable_backend, context
            if binding_payload.get("status") == "active":
                raise RuntimeError(f"Session {session_id} has no durable backend binding")
        return requested_backend, context

    def _delivery_backend(
        self,
        session_id: str,
        context: Optional["MessageContext"],
    ) -> tuple[str, "MessageContext"]:
        resolved = context or self._delivery_context(session_id)
        columns = self._session_binding_columns()
        with self._sqlite_engine().connect() as conn:
            binding = conn.execute(select(*columns).where(agent_sessions.c.id == session_id)).mappings().one_or_none()
        durable_backend = str((binding or {}).get("agent_backend") or "").strip()
        if durable_backend:
            if self._binding_projection_is_stale(resolved, dict(binding)):
                self._apply_session_binding_to_context(resolved, dict(binding))
            return durable_backend, resolved

        resolved_agent = self._context_vibe_agent_binding(resolved)
        requested_backend = (
            resolved_agent["agent_backend"]
            or self._context_backend(resolved)
        )
        if not requested_backend:
            raise RuntimeError(f"Session {session_id} has no resolved backend")

        with self._sqlite_engine().begin() as conn:
            reserve_write_lock(conn)
            return self._delivery_backend_in_transaction(
                conn,
                session_id,
                resolved,
                resolved_agent=resolved_agent,
                requested_backend=requested_backend,
            )

    @contextmanager
    def _runtime_start_owner_for_binding(
        self,
        session_id: str,
        backend: str,
        binding: dict[str, Any] | None,
    ) -> Iterator[_RuntimeStartOwner]:
        """Hold the exact runtime generation through the owning SQLite commit."""
        require_runnable_session(session_id)
        durable_backend = str((binding or {}).get("agent_backend") or "").strip()
        requested_backend = str(backend or "").strip()
        session_anchor = str((binding or {}).get("session_anchor") or "").strip()
        workdir = (binding or {}).get("workdir")
        if session_id in self._resetting_conversations:
            yield _RuntimeStartOwner(session_id, durable_backend, session_anchor, workdir, admitted=False)
            return
        if binding is None or not durable_backend or not session_anchor:
            logger.warning(
                "Refusing runtime start with incomplete durable Session binding: session=%s",
                session_id,
            )
            yield _RuntimeStartOwner(
                session_id=session_id,
                backend=durable_backend or requested_backend,
                session_anchor=session_anchor,
                workdir=workdir,
                admitted=False,
            )
            return
        if requested_backend and durable_backend != requested_backend:
            logger.warning(
                "Refusing runtime start against stale Session backend: "
                "session=%s requested=%s durable=%s",
                session_id,
                requested_backend,
                durable_backend,
            )
            yield _RuntimeStartOwner(
                session_id=session_id,
                backend=durable_backend,
                session_anchor=session_anchor,
                workdir=workdir,
                admitted=False,
            )
            return
        service = getattr(self.controller, "agent_service", None)
        registry = getattr(service, "activation_registry", None) or getattr(
            self.controller,
            "runtime_activation",
            None,
        )
        if not isinstance(registry, RuntimeActivationRegistry):
            registry = None
        resolve = getattr(
            service,
            "runtime_activation_identity_for_session_binding",
            None,
        )
        resolution = RuntimeActivationResolution(authoritative=False)
        if callable(resolve):
            resolved = resolve(
                durable_backend,
                session_anchor=session_anchor,
                workdir=workdir,
            )
            if isinstance(resolved, RuntimeActivationResolution):
                resolution = resolved
        if registry is not None and not resolution.authoritative:
            logger.warning(
                "Refusing runtime start after inconclusive activation lookup: "
                "session=%s backend=%s",
                session_id,
                durable_backend,
            )
            yield _RuntimeStartOwner(
                session_id=session_id,
                backend=durable_backend,
                session_anchor=session_anchor,
                workdir=workdir,
                admitted=False,
            )
            return
        identity = resolution.identity
        if registry is None or identity is None:
            yield _RuntimeStartOwner(
                session_id=session_id,
                backend=durable_backend,
                session_anchor=session_anchor,
                workdir=workdir,
                admitted=True,
            )
            return
        hold = getattr(registry, "hold_if_current", None)
        if not callable(hold):
            yield _RuntimeStartOwner(
                session_id=session_id,
                backend=durable_backend,
                session_anchor=session_anchor,
                workdir=workdir,
                admitted=False,
                identity=identity,
            )
            return
        with hold(identity) as admitted:
            yield _RuntimeStartOwner(
                session_id=session_id,
                backend=durable_backend,
                session_anchor=session_anchor,
                workdir=workdir,
                admitted=bool(admitted),
                identity=identity,
            )

    def _resolve_start_owner_from_binding(
        self,
        session_id: str,
        backend: str,
        binding: dict[str, Any] | None,
    ) -> tuple[_RuntimeStartOwner, RuntimeActivationRegistry | None]:
        """Resolve an off-loop start owner purely in memory from a pre-read Session binding."""
        require_runnable_session(session_id)
        durable_backend = str((binding or {}).get("agent_backend") or "").strip()
        requested_backend = str(backend or "").strip()
        session_anchor = str((binding or {}).get("session_anchor") or "").strip()
        workdir = (binding or {}).get("workdir")
        if session_id in self._resetting_conversations:
            return (
                _RuntimeStartOwner(session_id, durable_backend, session_anchor, workdir, admitted=False),
                None,
            )
        if binding is None or not durable_backend or not session_anchor:
            logger.warning(
                "Refusing runtime start with incomplete durable Session binding: session=%s",
                session_id,
            )
            return (
                _RuntimeStartOwner(
                    session_id=session_id,
                    backend=durable_backend or requested_backend,
                    session_anchor=session_anchor,
                    workdir=workdir,
                    admitted=False,
                ),
                None,
            )
        if requested_backend and durable_backend != requested_backend:
            logger.warning(
                "Refusing runtime start against stale Session backend: "
                "session=%s requested=%s durable=%s",
                session_id,
                requested_backend,
                durable_backend,
            )
            return (
                _RuntimeStartOwner(
                    session_id=session_id,
                    backend=durable_backend,
                    session_anchor=session_anchor,
                    workdir=workdir,
                    admitted=False,
                ),
                None,
            )
        service = getattr(self.controller, "agent_service", None)
        registry = getattr(service, "activation_registry", None) or getattr(
            self.controller,
            "runtime_activation",
            None,
        )
        if not isinstance(registry, RuntimeActivationRegistry):
            registry = None
        resolve = getattr(
            service,
            "runtime_activation_identity_for_session_binding",
            None,
        )
        resolution = RuntimeActivationResolution(authoritative=False)
        if callable(resolve):
            resolved = resolve(
                durable_backend,
                session_anchor=session_anchor,
                workdir=workdir,
            )
            if isinstance(resolved, RuntimeActivationResolution):
                resolution = resolved
        if registry is not None and not resolution.authoritative:
            logger.warning(
                "Refusing runtime start after inconclusive activation lookup: "
                "session=%s backend=%s",
                session_id,
                durable_backend,
            )
            return (
                _RuntimeStartOwner(
                    session_id=session_id,
                    backend=durable_backend,
                    session_anchor=session_anchor,
                    workdir=workdir,
                    admitted=False,
                ),
                None,
            )
        identity = resolution.identity
        if registry is None or identity is None:
            return (
                _RuntimeStartOwner(
                    session_id=session_id,
                    backend=durable_backend,
                    session_anchor=session_anchor,
                    workdir=workdir,
                    admitted=True,
                ),
                None,
            )
        admitted = registry.is_current(identity)
        return (
            _RuntimeStartOwner(
                session_id=session_id,
                backend=durable_backend,
                session_anchor=session_anchor,
                workdir=workdir,
                admitted=bool(admitted),
                identity=identity,
            ),
            registry if admitted else None,
        )

    async def _resolve_off_loop_start_owner(
        self,
        session_id: str,
        backend: str,
    ) -> tuple[_RuntimeStartOwner, RuntimeActivationRegistry | None]:
        """Build a start owner for an off-loop commit without holding the activation boundary.

        In-memory adapter lookups stay on the controller loop thread, while the
        SQLite binding read runs off-loop. Callers confirm the observed
        generation after commit and compensate if retirement raced (#2655).
        """
        def _read_binding() -> dict[str, Any] | None:
            with self._sqlite_engine().connect() as conn:
                row = (
                    conn.execute(
                        select(
                            agent_sessions.c.agent_backend,
                            agent_sessions.c.session_anchor,
                            agent_sessions.c.workdir,
                        ).where(agent_sessions.c.id == session_id)
                    )
                    .mappings()
                    .one_or_none()
                )
            return dict(row) if row is not None else None

        binding = await self._run_off_loop(_read_binding)
        start_owner, registry = self._resolve_start_owner_from_binding(session_id, backend, binding)
        return start_owner, registry

    def _compensate_terminal_successor_claim(
        self,
        *,
        session_id: str,
        successor_turn_id: str,
        predecessor_outcome: str,
        reason: str,
    ) -> tuple[bool, str | None, bool]:
        """Undo a terminal-claimed successor Turn when a generation/reset/drain/shutdown fence won."""
        try:
            with run_update_event_transaction(self._sqlite_engine()) as conn:
                reserve_write_lock(conn)
                turn = delivery_store.get_turn(conn, successor_turn_id)
                if turn is None or turn["state"] != "starting":
                    return False, None, False
                initial_batch = delivery_store.initial_deliveries_for_turn(conn, successor_turn_id)
                if not initial_batch or any(row["state"] != "claimed" for row in initial_batch):
                    return False, None, False
                for initial in initial_batch:
                    requeued = self._record_definitive_delivery_attempt(
                        conn,
                        str(initial["id"]),
                        expected_version=int(initial["version"]),
                        expected_states=("claimed",),
                        outcome="not_written",
                        next_state="queued",
                        next_priority="p3",
                        receipt={"kind": reason},
                    )
                    if requeued is None:
                        raise RuntimeError("terminal successor compensation lost Delivery CAS")
                self._write_terminal_snapshot(
                    conn,
                    successor_turn_id,
                    outcome="not_written",
                    settled_by=reason,
                    evidence_kind=reason,
                )
                projected_status: str | None = None
                status_changed = False
                if delivery_store.active_turn(conn, session_id) is None:
                    projected_status = "failed" if predecessor_outcome == "failed" else "idle"
                    projected = conn.execute(
                        update(agent_sessions)
                        .where(agent_sessions.c.id == session_id)
                        .where(agent_sessions.c.agent_status != projected_status)
                        .values(agent_status=projected_status)
                    )
                    status_changed = bool(projected.rowcount)
                return True, projected_status, status_changed
        except Exception:
            logger.exception(
                "Failed to compensate terminal-claimed successor Turn=%s (%s)",
                successor_turn_id,
                reason,
            )
            return False, None, False

    def _admission_fence_state(
        self,
        session_id: str,
        backend: str,
        inflight: _InFlightAdmission,
        activation_registry: RuntimeActivationRegistry | None,
        identity: Any,
    ) -> tuple[bool, bool]:
        """Return ``(fenced, retired_generation_only)`` for a post-commit Turn start."""
        hard_fenced = bool(
            backend in self._draining_backends
            or session_id in self._resetting_conversations
            or getattr(self, "_shutting_down", False)
            or inflight.shutdown_fenced
        )
        generation_retired = bool(
            activation_registry is not None
            and identity is not None
            and not activation_registry.is_current(identity)
        )
        return (hard_fenced or generation_retired), bool(generation_retired and not hard_fenced)

    async def _can_wake_retired_generation_start(
        self,
        session_id: str,
        backend: str,
        inflight: _InFlightAdmission,
    ) -> bool:
        """Return True when a fresh runtime generation can start without hitting a hard fence."""
        if backend in self._draining_backends:
            self._deferred_restart_sessions.setdefault(backend, set()).add(session_id)
            return False
        if (
            session_id in self._resetting_conversations
            or getattr(self, "_shutting_down", False)
            or inflight.shutdown_fenced
        ):
            return False
        fresh_owner, _ = await self._resolve_off_loop_start_owner(session_id, backend)
        if backend in self._draining_backends:
            self._deferred_restart_sessions.setdefault(backend, set()).add(session_id)
            return False
        if (
            session_id in self._resetting_conversations
            or getattr(self, "_shutting_down", False)
            or inflight.shutdown_fenced
        ):
            return False
        return bool(fresh_owner.admitted)

    def _schedule_delivery_recovery_recheck(self, delay: float = 1.0) -> None:
        """Schedule a bounded supervisor delivery-lane recheck without emitting a queue event."""
        from core.runtime_work import RuntimeWorkLane

        supervisor = getattr(self.controller, "runtime_work_supervisor", None)
        notify_lane_after = getattr(supervisor, "notify_lane_after", None)
        if callable(notify_lane_after):
            notify_lane_after(RuntimeWorkLane.SESSION_DELIVERIES, delay)

    def _reload_committed_delivery_result_best_effort(
        self,
        delivery_id: str,
        *,
        attempted_turn_id: str | None = None,
        reason: str | None = None,
    ) -> DeliveryResult | None:
        """Best-effort read-only reload of a Delivery's live committed receipt."""
        try:
            return self._committed_delivery_result(
                delivery_id,
                attempted_turn_id=attempted_turn_id,
                reason=reason,
            )
        except Exception:
            logger.warning(
                "Best-effort Delivery reload failed for Delivery=%s; falling back to durable snapshot",
                delivery_id,
                exc_info=True,
            )
            return None

    async def _reload_committed_delivery_result_off_loop(
        self,
        delivery_id: str,
        *,
        attempted_turn_id: str | None = None,
        reason: str | None = None,
    ) -> DeliveryResult | None:
        """Reload a Delivery's live committed receipt off-loop, returning None on transient error."""
        try:
            return await self._run_off_loop(
                partial(
                    self._committed_delivery_result,
                    delivery_id,
                    attempted_turn_id=attempted_turn_id,
                    reason=reason,
                )
            )
        except Exception:
            logger.warning(
                "Best-effort Delivery reload failed for Delivery=%s; falling back to durable snapshot",
                delivery_id,
                exc_info=True,
            )
            return None

    async def _wake_retired_generation_delivery_off_loop(
        self,
        session_id: str,
        backend: str,
        *,
        shutdown_fenced: bool = False,
        expected_head_id: str | None = None,
        expected_head_version: int | None = None,
    ) -> _WakeDeliveryOutcome:
        """Best-effort off-loop wake for a freshly requeued FIFO head after idle-cleanup retirement.

        Returns ``_WakeDeliveryOutcome`` with the launched Turn ID and exact set of
        claimed Delivery IDs when a fresh Turn started, or ``_NO_WAKE_OUTCOME`` otherwise.
        Never blocks the controller loop on SQLite I/O and never lets transient
        SQLite/store errors from the optional wake discard the caller's already-durable
        compensated Delivery receipt.
        """
        from core.runtime_work import answer_caught_cancellation, land_step, rearm_caught_cancellation

        await self._join_session_native_start(session_id)
        if self._defer_for_pending_terminal(session_id):
            return _NO_WAKE_OUTCOME
        if shutdown_fenced or getattr(self, "_shutting_down", False):
            return _NO_WAKE_OUTCOME
        if backend in self._draining_backends:
            self._deferred_restart_sessions.setdefault(backend, set()).add(session_id)
            return _NO_WAKE_OUTCOME
        if session_id in self._resetting_conversations:
            return _NO_WAKE_OUTCOME

        wake_turn_id: str | None = None
        wake_claimed_ids: frozenset[str] = frozenset()
        wake_comp_failed = False
        wake_store_failed = False
        cancelled = False
        effective_backend = backend

        async with self._session_delivery_lock(session_id):
            inflight_map = getattr(self, "_inflight_admissions", None)
            if inflight_map is None:
                inflight_map = {}
                self._inflight_admissions = inflight_map
            inflight = _InFlightAdmission(
                session_id=session_id,
                task=asyncio.current_task(),
                shutdown_fenced=bool(shutdown_fenced or getattr(self, "_shutting_down", False)),
            )
            inflight_map[session_id] = inflight
            try:
                if self._defer_for_pending_terminal(session_id):
                    return _NO_WAKE_OUTCOME
                if backend in self._draining_backends:
                    self._deferred_restart_sessions.setdefault(backend, set()).add(session_id)
                    return _NO_WAKE_OUTCOME
                if (
                    session_id in self._resetting_conversations
                    or getattr(self, "_shutting_down", False)
                    or inflight.shutdown_fenced
                ):
                    return _NO_WAKE_OUTCOME
                try:
                    start_owner, activation_registry = await self._resolve_off_loop_start_owner(
                        session_id,
                        backend,
                    )
                except Exception:
                    logger.warning(
                        "Optional post-compensation wake skipped for Session=%s after binding read error",
                        session_id,
                        exc_info=True,
                    )
                    wake_store_failed = True
                    start_owner = None
                    activation_registry = None
                if start_owner is not None:
                    effective_backend = start_owner.backend or backend
                    if backend in self._draining_backends or effective_backend in self._draining_backends:
                        for drain_backend in {backend, effective_backend}:
                            if drain_backend in self._draining_backends:
                                self._deferred_restart_sessions.setdefault(drain_backend, set()).add(session_id)
                        return _NO_WAKE_OUTCOME
                    if (
                        not start_owner.admitted
                        or session_id in self._resetting_conversations
                        or getattr(self, "_shutting_down", False)
                        or inflight.shutdown_fenced
                    ):
                        return _NO_WAKE_OUTCOME

                    @track_read_op("delivery_tx")
                    def _wake_tx() -> tuple[str | None, frozenset[str], bool]:
                        owner = start_owner
                        if (
                            session_id in self._resetting_conversations
                            or backend in self._draining_backends
                            or effective_backend in self._draining_backends
                            or getattr(self, "_shutting_down", False)
                            or inflight.shutdown_fenced
                            or (
                                activation_registry is not None
                                and owner.identity is not None
                                and not activation_registry.is_current(owner.identity)
                            )
                        ):
                            return None, frozenset(), False
                        with self._sqlite_engine().connect() as conn:
                            head = (
                                delivery_store.claimable_fifo_head(conn, session_id)
                                if delivery_store.active_turn(conn, session_id) is None
                                else None
                            )
                            claimable = head is not None and not delivery_store.requires_explicit_start_retry(head)
                        if not claimable:
                            return None, frozenset(), False
                        tx_turn_id: str | None = None
                        tx_claimed_ids: frozenset[str] = frozenset()
                        with run_update_event_transaction(self._sqlite_engine()) as conn:
                            reserve_write_lock(conn)
                            locked_head = delivery_store.claimable_fifo_head(conn, session_id)
                            if locked_head is None or delivery_store.requires_explicit_start_retry(locked_head):
                                return None, frozenset(), False
                            tx_turn_id = self._claim_fifo_batch_in_transaction(
                                conn,
                                owner=owner,
                                session_id=session_id,
                                backend=effective_backend,
                                expected_head_id=expected_head_id,
                                expected_head_version=expected_head_version,
                            )
                            if tx_turn_id:
                                tx_claimed_ids = frozenset(
                                    str(row["id"])
                                    for row in delivery_store.initial_deliveries_for_turn(conn, tx_turn_id)
                                )
                        if tx_turn_id:
                            fenced_during_commit, _ = self._admission_fence_state(
                                session_id,
                                effective_backend,
                                inflight,
                                activation_registry,
                                owner.identity,
                            )
                            if fenced_during_commit or backend in self._draining_backends:
                                if self._compensate_retired_start_claim(tx_turn_id):
                                    return None, frozenset(), False
                                return tx_turn_id, tx_claimed_ids, True
                        return tx_turn_id, tx_claimed_ids, False

                    step, cancelled = await land_step(self._run_off_loop(_wake_tx))
                    if cancelled and (step.cancelled() or step.exception() is not None):
                        answer_caught_cancellation(step)
                    try:
                        wake_turn_id, wake_claimed_ids, wake_comp_failed = step.result()
                    except Exception:
                        logger.warning(
                            "Optional post-compensation wake transaction failed for Session=%s; "
                            "falling back to durable Delivery receipt",
                            session_id,
                            exc_info=True,
                        )
                        wake_turn_id = None
                        wake_claimed_ids = frozenset()
                        wake_comp_failed = False
                        wake_store_failed = True
                    if wake_turn_id and not wake_comp_failed:
                        fenced_after_step, _ = self._admission_fence_state(
                            session_id,
                            effective_backend,
                            inflight,
                            activation_registry,
                            start_owner.identity,
                        )
                        if fenced_after_step or backend in self._draining_backends:
                            comp_step, comp_cancelled = await land_step(
                                self._run_off_loop(partial(self._compensate_retired_start_claim, wake_turn_id))
                            )
                            cancelled = cancelled or comp_cancelled
                            if cancelled and (comp_step.cancelled() or comp_step.exception() is not None):
                                answer_caught_cancellation(comp_step)
                            try:
                                comp_ok = bool(comp_step.result())
                            except Exception:
                                logger.warning(
                                    "Optional wake post-commit compensation failed for Turn=%s",
                                    wake_turn_id,
                                    exc_info=True,
                                )
                                comp_ok = False
                            if comp_ok:
                                wake_turn_id = None
                                wake_claimed_ids = frozenset()
                            else:
                                wake_comp_failed = True
            finally:
                if inflight_map.get(session_id) is inflight:
                    inflight_map.pop(session_id, None)
                inflight.done.set()

        for drain_backend in {backend, effective_backend}:
            if drain_backend in self._draining_backends:
                self._deferred_restart_sessions.setdefault(drain_backend, set()).add(session_id)
        if cancelled:
            rearm_caught_cancellation()
        if wake_comp_failed or wake_store_failed:
            if not (
                backend in self._draining_backends
                or effective_backend in self._draining_backends
                or session_id in self._resetting_conversations
                or getattr(self, "_shutting_down", False)
                or shutdown_fenced
            ):
                self._schedule_delivery_recovery_recheck()
            return _NO_WAKE_OUTCOME
        if not wake_turn_id:
            return _NO_WAKE_OUTCOME
        try:
            started = await self._start_persisted_turn(wake_turn_id, read_owner_off_loop=True)
        except Exception:
            logger.warning(
                "Optional post-compensation wake launch failed for Session=%s Turn=%s; "
                "deferring to delivery recovery lane",
                session_id,
                wake_turn_id,
                exc_info=True,
            )
            if not (
                backend in self._draining_backends
                or effective_backend in self._draining_backends
                or session_id in self._resetting_conversations
                or getattr(self, "_shutting_down", False)
                or shutdown_fenced
            ):
                self._schedule_delivery_recovery_recheck()
            return _NO_WAKE_OUTCOME
        if started:
            return _WakeDeliveryOutcome(
                turn_id=wake_turn_id,
                claimed_delivery_ids=wake_claimed_ids,
            )
        return _NO_WAKE_OUTCOME

    async def _recover_uncompensated_retired_generation_start(
        self,
        session_id: str,
        backend: str,
        inflight: _InFlightAdmission,
    ) -> bool:
        """Recover a surviving starting Turn (or requeued head) off-loop once a fresh generation is admitted."""
        hard_fenced = bool(
            backend in self._draining_backends
            or session_id in self._resetting_conversations
            or getattr(self, "_shutting_down", False)
            or inflight.shutdown_fenced
        )
        if hard_fenced:
            if backend in self._draining_backends:
                self._deferred_restart_sessions.setdefault(backend, set()).add(session_id)
            return False
        try:
            can_wake = await self._can_wake_retired_generation_start(session_id, backend, inflight)
        except Exception:
            logger.warning(
                "Uncompensated start recovery lookup failed for Session=%s; deferring to delivery recovery lane",
                session_id,
                exc_info=True,
            )
            self._schedule_delivery_recovery_recheck()
            return False
        if not can_wake:
            if not (
                backend in self._draining_backends
                or session_id in self._resetting_conversations
                or getattr(self, "_shutting_down", False)
                or inflight.shutdown_fenced
            ):
                self._schedule_delivery_recovery_recheck()
            return False

        def _read_active_turn() -> dict[str, Any] | None:
            with self._sqlite_engine().connect() as conn:
                return delivery_store.active_turn(conn, session_id)

        try:
            owner = await self._run_off_loop(_read_active_turn)
        except Exception:
            logger.warning(
                "Uncompensated start active-turn read failed for Session=%s; deferring to delivery recovery lane",
                session_id,
                exc_info=True,
            )
            self._schedule_delivery_recovery_recheck()
            return False
        if inflight.shutdown_fenced or getattr(self, "_shutting_down", False):
            return False
        if owner is None:
            wake_outcome = await self._wake_retired_generation_delivery_off_loop(
                session_id,
                backend,
                shutdown_fenced=inflight.shutdown_fenced,
            )
            return bool(wake_outcome.turn_id)
        if owner["state"] == "starting":
            try:
                return await self._start_persisted_turn(str(owner["id"]), read_owner_off_loop=True)
            except Exception:
                logger.warning(
                    "Uncompensated start recovery launch failed for Session=%s Turn=%s; "
                    "deferring to delivery recovery lane",
                    session_id,
                    owner["id"],
                    exc_info=True,
                )
                if not (
                    backend in self._draining_backends
                    or session_id in self._resetting_conversations
                    or getattr(self, "_shutting_down", False)
                    or inflight.shutdown_fenced
                ):
                    self._schedule_delivery_recovery_recheck()
                return False
        return False

    def _compensate_retired_start_claim(self, turn_id: str) -> bool:
        """Undo a starting Turn whose observed runtime generation retired during commit.

        Returns True only when the compensating write committed (or confirmed no
        active starting claim remains); returns False when the starting Turn
        could not be released.
        """
        try:
            with run_update_event_transaction(self._sqlite_engine()) as conn:
                reserve_write_lock(conn)
                turn = delivery_store.get_turn(conn, turn_id)
                if turn is None or turn["state"] == "terminal":
                    return True
                if turn["state"] != "starting":
                    return False
                initial_batch = delivery_store.initial_deliveries_for_turn(conn, turn_id)
                if not initial_batch or any(row["state"] != "claimed" for row in initial_batch):
                    return False
                for initial in initial_batch:
                    requeued = self._record_definitive_delivery_attempt(
                        conn,
                        str(initial["id"]),
                        expected_version=int(initial["version"]),
                        expected_states=("claimed",),
                        outcome="not_written",
                        next_state="queued",
                        next_priority="p3",
                        receipt={"kind": "runtime_generation_retired_before_claim"},
                    )
                    if requeued is None:
                        raise RuntimeError("retired start compensation lost Delivery CAS")
                self._write_terminal_snapshot(
                    conn,
                    turn_id,
                    outcome="not_written",
                    settled_by="runtime_generation_retired",
                    evidence_kind="runtime_generation_retired_before_claim",
                )
            return True
        except Exception:
            logger.exception(
                "Failed to compensate starting Turn=%s after runtime generation retirement",
                turn_id,
            )
            return False

    def _compensate_retired_start_claim_and_reload(
        self,
        turn_id: str,
        delivery_id: str | None,
    ) -> tuple[bool, dict[str, Any] | None]:
        compensated = bool(self._compensate_retired_start_claim(turn_id))
        if not delivery_id:
            return compensated, None
        try:
            with self._sqlite_engine().connect() as conn:
                return compensated, delivery_store.get_delivery(conn, delivery_id)
        except Exception:
            logger.exception(
                "Failed to reload Delivery=%s after compensating Turn=%s",
                delivery_id,
                turn_id,
            )
            return compensated, None

    @contextmanager
    def _runtime_start_owner(
        self,
        session_id: str,
        backend: str,
    ) -> Iterator[_RuntimeStartOwner]:
        with self._sqlite_engine().connect() as conn:
            binding = (
                conn.execute(
                    select(
                        agent_sessions.c.agent_backend,
                        agent_sessions.c.session_anchor,
                        agent_sessions.c.workdir,
                    ).where(agent_sessions.c.id == session_id)
                )
                .mappings()
                .one_or_none()
            )
        with self._runtime_start_owner_for_binding(
            session_id, backend, dict(binding) if binding is not None else None
        ) as owner:
            yield owner

    @contextmanager
    def _runtime_start_owner_in_transaction(
        self,
        conn: Connection,
        session_id: str,
        backend: str,
    ) -> Iterator[_RuntimeStartOwner]:
        binding = (
            conn.execute(
                select(
                    agent_sessions.c.agent_backend,
                    agent_sessions.c.session_anchor,
                    agent_sessions.c.workdir,
                ).where(agent_sessions.c.id == session_id)
            )
            .mappings()
            .one_or_none()
        )
        with self._runtime_start_owner_for_binding(
            session_id, backend, dict(binding) if binding is not None else None
        ) as owner:
            yield owner

    @staticmethod
    def _delivery_snapshot(request: DeliveryRequest) -> dict[str, Any]:
        if request.content is None:
            raise ValueError("content Delivery requires a Message snapshot")
        return delivery_store.message_snapshot(
            scope_id=request.scope_id,
            session_id=request.session_id,
            platform=request.platform,
            author=request.author,
            source=request.source,
            message_type=request.message_type,
            text=request.display_text if request.display_text is not None else request.content,
            content=request.content_json,
            metadata=request.metadata,
            author_id=request.author_id,
            author_name=request.author_name,
            native_message_id=request.native_message_id,
            parent_native_message_id=request.parent_native_message_id,
            message_kind=request.message_kind,
        )

    def _request_from_delivery(
        self,
        delivery: dict[str, Any],
        *,
        has_attachments: bool = False,
    ) -> DeliveryRequest:
        payload = delivery_store.delivery_payload(delivery)
        return DeliveryRequest(
            session_id=str(delivery["session_id"]),
            priority=str(delivery["priority"]),
            recovering_reservation=True,
            content=str(delivery.get("dispatch_text") or ""),
            has_content=delivery_store.has_substantive_content(
                delivery,
                has_attachments=has_attachments,
            ),
            delivery_id=str(delivery["id"]),
            scope_id=payload.get("scope_id"),
            platform=str(payload.get("platform") or "avibe"),
            source=str(payload.get("source") or "user"),
            author=str(payload.get("author") or "user"),
            message_type=str(payload.get("type") or "user"),
            author_id=payload.get("author_id"),
            author_name=payload.get("author_name"),
            display_text=str(payload.get("text") or ""),
            content_json=dict(payload.get("content") or {}),
            metadata=dict(payload.get("metadata") or {}),
            native_message_id=payload.get("native_message_id"),
            parent_native_message_id=payload.get("parent_native_message_id"),
            message_kind=str(payload.get("message_kind") or "unknown"),
        )

    def _committed_delivery_result(
        self,
        delivery_id: str,
        *,
        attempted_turn_id: str | None = None,
        reason: str | None = None,
    ) -> DeliveryResult:
        """Return the exact post-transition Delivery instead of a cached claim."""

        with self._sqlite_engine().connect() as conn:
            delivery = delivery_store.get_delivery(conn, delivery_id)
        if delivery is None:
            raise RuntimeError(f"durable Delivery disappeared after transition: {delivery_id}")
        turn_id = str(
            delivery.get("turn_id")
            or delivery.get("current_target_turn_id")
            or attempted_turn_id
            or ""
        ).strip()
        state = str(delivery["state"])
        return DeliveryResult(
            delivery_id,
            str(delivery.get("message_id") or "").strip() or None,
            state,
            turn_id or None,
            reason,
            # Every caller reaches here right after dispatching a Turn this
            # Delivery participates in, so an owned state means this input
            # started the work rather than joining a Turn already running.
            admission="started" if state in {"claimed", "accepted"} else "",
        )

    def _restart_holds_batch(self, conn: Connection, run_ids: list[str], checked: tuple[int, ...] | None) -> bool:
        from core.scheduled_restart import restart_may_be_pending

        if not run_ids or not restart_may_be_pending(checked):
            return False
        # Manual Task runs also carry trigger_kind=scheduled. Only the
        # durable linked Run distinguishes the scheduler from those callers.
        if not conn.execute(select(agent_runs.c.id).where(
            agent_runs.c.id.in_(run_ids), agent_runs.c.run_type == "scheduled",
            agent_runs.c.source_kind == "scheduler",
        ).limit(1)).first():
            return False
        from storage.harness_delivery import mark_restart_holds

        mark_restart_holds(conn, run_ids)
        self._schedule_delivery_recovery_recheck()
        return True

    @staticmethod
    def _starts_for_person(conn: Connection, rows: list[dict[str, Any]], *, preview: bool = False) -> bool:
        # A continuation may keep a question in context even when every
        # queued row belongs to a Run. Only the writer assembles the batch.
        if rows[0].get('continues_person_words') or any(delivery_store.person_words(conn, row) for row in rows):
            return True
        if preview and rows[0]['id'].endswith('~carry'):
            from storage.session_delegations import turn_took_person_input

            carry = delivery_store.turn_carry(rows[0]) or {}
            if carry.get('context_input'):
                return turn_took_person_input(conn, carry['source_turn_id'])
        return False

    def _waiting_for_start(self, conn: Connection) -> bool:
        pending = self._automatic_start
        if pending is None:
            return False
        turn_id, opened = pending
        remaining = _START_LOT_SECONDS - (time.monotonic() - opened)
        # A rollback leaves no row. A native receipt materializes the initial
        # inputs and changes starting to active in one commit. Never wait for
        # a model response or inspect the history of other Sessions.
        c = session_turn_rows.c
        if remaining <= 0 or conn.scalar(select(c.state).where(c.id == turn_id)) != 'starting':
            return False
        self._schedule_delivery_recovery_recheck(remaining)
        return True

    def _wake_after_start(self, turn_id: str) -> None:
        pending = self._automatic_start
        if pending and pending[0] == turn_id:
            from core.runtime_work import RuntimeWorkLane

            # A hint must not turn a committed receipt into a failed start.
            supervisor = getattr(self.controller, 'runtime_work_supervisor', None)
            if supervisor is not None:
                try:
                    supervisor.notify(RuntimeWorkLane.SESSION_DELIVERIES, reset_cursor=True)
                except Exception:
                    logger.warning('Could not wake queued starts', exc_info=True)

    @track_read_op("delivery_tx")
    def _claim_start_batch(
        self,
        conn: Connection,
        *,
        owner: _RuntimeStartOwner,
        turn_id: str,
        session_id: str,
        backend: str,
        deliveries: list[dict[str, Any]],
        dispatch_text: str,
        attempt_id: str | None = None,
        explicit_retry: bool = False,
        replaying_start: bool = False,
        already_running: bool = False,
        checked_restart: tuple[int, ...] | None = None,
        outage_trial: tuple[tuple[str, str], str] | None = None,
    ) -> dict[str, Any] | None:
        """Claim a Delivery batch and all linked Agent Runs atomically."""
        if self._managed_restart is not None:
            return None
        cls = type(self)

        if owner.session_id != session_id:
            raise RuntimeError("runtime start owner does not match Delivery claim target")
        from core.backend_failure_retry import admission_denial

        if backend == 'vibey' and not (explicit_retry or replaying_start) and deliveries[0]['id'].endswith('~carry'):
            continuation = delivery_store.continuation_batch(
                conn, deliveries[0], held_for=outage_trial[0] if outage_trial else None)
            if continuation and all(self._has_resolvable_delivery_input(conn, row) for row in continuation):
                deliveries[:] = continuation
                dispatch_text = delivery_store.TURN_CARRY_LINES['continue']
            elif not outage_trial and len(deliveries) > 1:
                for index, group in delivery_store.answered_steer_boundaries(conn, deliveries):
                    if all(self._has_resolvable_delivery_input(conn, row) for row in group):
                        del deliveries[index:]
                        dispatch_text = _segment_dispatch_text(deliveries)
                        break
        stale_retries = [
            (delivery, reason)
            for delivery in deliveries
            if (reason := admission_denial(conn, delivery, backend=backend)) is not None
        ]
        if stale_retries:
            for delivery, reason in stale_retries:
                cls._retire_delivery_not_written(
                    conn, session_id, str(delivery["id"]), reason=reason
                )
            return None
        if not outage_trial and not delivery_store.can_start_carried_batch(conn, session_id, deliveries):
            return None
        if not explicit_retry and any(
            delivery_store.requires_explicit_start_retry(delivery)
            for delivery in deliveries
        ):
            return None
        binding = conn.execute(
            select(
                agent_sessions.c.agent_backend,
                agent_sessions.c.session_anchor,
                agent_sessions.c.workdir,
            ).where(agent_sessions.c.id == session_id)
        ).mappings().one_or_none()
        binding_current = bool(
            binding is not None
            and str(binding["agent_backend"] or "").strip() == owner.backend
            and owner.backend == str(backend or "").strip()
            and str(binding["session_anchor"] or "").strip() == owner.session_anchor
            and binding["workdir"] == owner.workdir
        )
        if not owner.admitted or not binding_current:
            for delivery in deliveries:
                if delivery.get("state") != "reserved":
                    continue
                queued = delivery_store.cas_delivery(
                    conn,
                    str(delivery["id"]),
                    expected_version=int(delivery["version"]),
                    expected_states=("reserved",),
                    values={"priority": "p3", "state": "queued"},
                    history_event={
                        "kind": "admission",
                        "turn_id": turn_id,
                        "outcome": "runtime_generation_retired_before_claim",
                    },
                )
                if queued is None:
                    raise RuntimeError("runtime-rejected Delivery queue fallback lost")
            return None

        # Admission can claim an older queued segment, and FIFO may resolve its
        # runtime only after inspecting input. Gate the actual claimed backend
        # here as well, using each durable row rather than the waking request.
        incompatible_resumes = [
            delivery for delivery in deliveries
            if backend != "vibey"
            and delivery_store.is_vibey_retry_payload(delivery_store.delivery_payload(delivery))
        ]
        if incompatible_resumes:
            for delivery in incompatible_resumes:
                cls._retire_delivery_not_written(
                    conn, session_id, str(delivery["id"]), reason="backend_changed"
                )
            return None

        # Shared Bot starts (including recovery and queue promotion) resolve
        # browser authority off-loop at dispatch, never under this writer.
        denied_remote = [
            (delivery, reason)
            for delivery in deliveries
            if delivery_store.web_bot_conversation_identity(delivery) is None
            and (reason := cls._remote_delivery_execution_denial(conn, delivery)) is not None
        ]
        if denied_remote:
            # A quota batch shares one grant and hold. Retiring the leader
            # retires its members under this same writer.
            if delivery_store.is_quota_row(deliveries[0]):
                denied_remote = [(deliveries[0], denied_remote[0][1])]
            for delivery, reason in denied_remote:
                cls._fail_unaccepted_reports(conn, delivery, reason)
                if not cls._retire_delivery_not_written(
                    conn,
                    session_id,
                    str(delivery["id"]),
                    reason=reason,
                ):
                    raise RuntimeError("remote Delivery authorization retirement lost")
                from storage.background_turn_runs import _defer_queue_updated_from_connection
                _defer_queue_updated_from_connection(conn, room_of(delivery))
                logger.warning(
                    "retired remote-origin Delivery=%s before Agent dispatch: %s",
                    delivery["id"],
                    reason,
                )
            return None

        unstartable = [
            delivery
            for delivery in deliveries
            if not cls._delivery_agent_runs_can_start(conn, delivery)
        ]
        if unstartable:
            if delivery_store.is_quota_row(deliveries[0]):
                unstartable = deliveries[:1]
            cls._retire_unstartable_deliveries(conn, session_id, unstartable)
            return None

        # Charge automatic starts, not steers, manual promotions, a replay
        # tied to an existing attempt, or a backend reporting live work.
        automatic = not (already_running or replaying_start or explicit_retry) and (
            outage_trial is not None or not self._starts_for_person(conn, deliveries)
        )
        if automatic and self._waiting_for_start(conn):
            for row in deliveries:
                if row['state'] == 'reserved' and not delivery_store.cas_delivery(
                    conn, row['id'], expected_version=row['version'], expected_states=('reserved',),
                    values={'state': 'queued', 'priority': 'p3'},
                    history_event={'kind': 'queue', 'reason': 'start_lot'},
                ):
                    raise RuntimeError('lost waiting start admission')
            return None

        run_ids = list(
            dict.fromkeys(
                run_id
                for delivery in deliveries
                for run_id in delivery_store.agent_run_ids_for_delivery(conn, delivery)
            )
        )
        if run_ids:
            from storage.background import claim_agent_runs_for_turn_in_connection

            # Unknown-start replay belongs to the existing attempt; parking
            # it in FIFO here would discard its duplicate-action warning.
            # Send Now and explicit retry are manual, not clock admissions.
            if not (replaying_start or explicit_retry) and self._restart_holds_batch(conn, run_ids, checked_restart):
                return None
            claimed_run_ids = claim_agent_runs_for_turn_in_connection(conn, run_ids)
            if claimed_run_ids != run_ids:
                raise RuntimeError(
                    "Delivery batch contains an unclaimable Agent Run: "
                    f"session={session_id} deliveries="
                    f"{','.join(str(delivery.get('id')) for delivery in deliveries)} "
                    f"runs={','.join(run_ids)}"
                )
        claimed = delivery_store.claim_start_batch(
            conn,
            turn_id=turn_id,
            session_id=session_id,
            backend=backend,
            deliveries=deliveries,
            dispatch_text=dispatch_text,
            attempt_id=attempt_id,
        )
        if automatic:
            self._automatic_start = (turn_id, time.monotonic())
        if outage_trial:
            row = claimed["deliveries"][0]
            if not delivery_store.cas_delivery(
                conn, str(row["id"]), expected_version=int(row["version"]), expected_states=("claimed",), values={},
                history_event={"kind": delivery_store.OUTAGE_TRIAL_KIND, "turn_id": turn_id,
                               "route": list(outage_trial[0]), "episode": outage_trial[1]},
            ):
                raise RuntimeError("lost exact held trial handoff")
        return claimed

    @staticmethod
    def _fail_unaccepted_reports(
        conn: Connection, delivery: dict[str, Any], reason: str, *, watch_only: bool = False,
    ) -> None:
        """A system refusal is a failed failure-report handoff, not a user cancel.

        Before retiring this exact Delivery, settle its report Runs in the same
        transaction. This preserves the owed notice without dispatching anything;
        the usual settlement predicate still honors a deliberate cancellation.
        """
        from storage.background import TEARDOWN_CONDEMNED_RUN_STATUSES, settle_agent_runs_for_turn_in_connection

        rows = conn.execute(
            select(agent_runs.c.id, agent_runs.c.run_type, agent_runs.c.source_kind, agent_runs.c.metadata_json)
            .where(agent_runs.c.session_id == delivery["session_id"], agent_runs.c.delivery_id == delivery["id"])
            .where(agent_runs.c.status.in_(TEARDOWN_CONDEMNED_RUN_STATUSES))
        ).mappings()
        report_ids = []
        for row in rows:
            if _is_watch_report_row(row) or (not watch_only and (
                row["source_kind"] == "harness_failure_report" or row["run_type"] == "task_escalation"
            )):
                report_ids.append(row["id"])
        if report_ids:
            settle_agent_runs_for_turn_in_connection(conn, report_ids, ok=False, error=reason)

    @staticmethod
    def _resolve_web_bot_delivery(delivery: dict[str, Any]) -> _WebBotGrant | None:
        """Resolve on a worker before opening the dispatch transaction, never from a saved role alone."""
        from core.services.settings import load_config
        from storage import remote_access_authorization_service as auth, resource_access_service
        from vibe import remote_access

        try:
            config = load_config()
            cloud = config.remote_access.vibe_cloud
            identity = delivery_store.web_bot_conversation_identity(delivery)
            context = resource_access_service.resource_user_context_from_metadata(
                delivery_store.delivery_payload(delivery)["metadata"]
            )
            if not (
                identity and context and context.can_chat and context.subject and context.email
                and cloud.enabled and cloud.instance_id and cloud.instance_id == context.instance_id
                and identity.get("sub") == context.subject and identity.get("browser_session_id")
                and identity.get("_device_binding") == remote_access.device_binding(config)
            ):
                return None
            # The composer kept the verified browser identity separately from the
            # instance and email. Legacy cookies already have a scoped grant at admission.
            principal = {**identity, "instance_id": context.instance_id, "email": context.email}
            with get_cached_sqlite_engine().connect() as conn, _sqlite_read_snapshot(conn):
                revoked, binding, record = auth.live_authority_rows(conn, principal, int(time.time()))
            if revoked or not record or (record["email"] or "").strip().lower() != context.email:
                return None
            principal["authorization_ref"] = record["id"]
            decided_at = int(time.time())
            if decided_at >= remote_access._session_identity_deadline(config, principal):
                return None
            resolution = remote_access.resolve_current_authorization(config, principal)
            if resolution.current or resolution.state == "revoked":
                return _WebBotGrant(identity, binding, resolution, decided_at)
        except Exception:
            logger.warning("Shared Bot delivery authority could not be resolved", exc_info=True)
        return None

    @staticmethod
    def _remote_delivery_execution_denial(
        conn: Connection,
        delivery: dict[str, Any],
        *,
        web_bot_grant: _WebBotGrant | None = None,
    ) -> str | None:
        """Recheck deferred remote chat authority immediately before execution."""

        if not delivery_store.delivery_has_remote_resource_context(delivery):
            return None

        from core.services import sessions as workbench_sessions_service
        from core.vibe_agents import ensure_session_agent_access
        from storage import project_access_service, resource_access_service

        metadata = delivery_store.delivery_payload(delivery).get("metadata")
        try:
            context = resource_access_service.resource_user_context_from_metadata(metadata)
        except resource_access_service.ResourceAccessError as error:
            return error.code
        if context is None or not context.can_chat:
            return "remote_chat_access_forbidden"
        identity = delivery_store.web_bot_conversation_identity(delivery)
        bot_conversation = identity is not None
        if bot_conversation:
            from core.services.settings import load_config
            from storage import remote_access_authorization_service as auth
            from storage.agent_session_rows import visible_bot_session_agent_id
            from vibe import remote_access
            from vibe.authorization import context_from_session_payload

            if not web_bot_grant or identity != web_bot_grant.identity:
                return "remote_chat_access_forbidden"
            if visible_bot_session_agent_id(conn, delivery["session_id"]) is None:
                return "remote_chat_access_forbidden"
            try:
                # A sign-out, re-pairing or revocation may have committed while the
                # resolver was away. Read its witnesses again inside the dispatch fence.
                config = load_config()
                cloud = config.remote_access.vibe_cloud
                answer = web_bot_grant.resolution
                now = int(time.time())
                revoked, binding, record = auth.live_authority_rows(conn, answer.payload or {**identity, "instance_id": context.instance_id}, now)
                if not (cloud.enabled and cloud.instance_id == context.instance_id and binding == web_bot_grant.binding
                        and identity["_device_binding"] == remote_access.device_binding(config) and not revoked
                        and remote_access.session_identity_is_current(identity, now=now)):
                    return "remote_chat_access_forbidden"
                if not (answer.current and record and record["id"] == answer.payload["authorization_ref"]
                        and (record["authorization_state"] == "current" or record == answer.admitted_stale_record)):
                    lost = record and record["authorization_state"] == "revoked" and (answer.state == "revoked" or record["id"] == answer.payload["authorization_ref"])
                    return _RemoteDenial("remote_chat_access_forbidden", "sender_access_lost") if lost else "remote_chat_access_forbidden"
                resolved = context_from_session_payload(answer.payload)
                # Scoped refresh updates the same row in place. Its role can be
                # unchanged even if an ACL principal disappeared after resolution.
                current = context_from_session_payload({
                    **record["claims"], "sub": record["subject"], "email": record["email"],
                })
                if not (web_bot_grant.decided_at <= now < answer.live_deadline(config, identity, record, now=web_bot_grant.decided_at)):
                    return "remote_chat_access_forbidden"
                if not (_covers_web_bot_input(resolved, context) and _covers_web_bot_input(current, context)):
                    return "remote_chat_access_forbidden" if resolved.can_chat and current.can_chat else _RemoteDenial("remote_chat_access_forbidden", "sender_access_lost")
            except Exception:
                logger.warning("Shared Bot delivery authority could not be rechecked", exc_info=True)
                return "remote_chat_access_forbidden"
            # A new grant can veto this conversation, never enlarge the admission
            # carried to the Agent. Keep the original checks and input metadata below.
            if not project_access_service.can_chat_session(conn, current, delivery["session_id"], bot_conversation=True):
                return _RemoteDenial("remote_project_access_forbidden", "sender_access_lost")
        if not project_access_service.can_chat_session(
            conn, context, str(delivery["session_id"]), bot_conversation=bot_conversation,
        ):
            sid = str(delivery["session_id"])
            pid = project_access_service.get_session_project_id(conn, sid)
            active = project_access_service.session_exists(conn, sid) and (not pid or project_access_service.is_active_project(conn, pid))
            return _RemoteDenial("remote_project_access_forbidden", "sender_access_lost") if active else "remote_project_access_forbidden"
        try:
            session = workbench_sessions_service.get_session(
                conn,
                str(delivery["session_id"]),
                authorization_context=context,
                bot_conversation=bot_conversation,
            )
            ensure_session_agent_access(conn, session, user_context=context, bot_conversation=bot_conversation)
        except LookupError:
            return "remote_session_or_agent_not_found"
        except PermissionError:
            return "remote_agent_access_forbidden"
        return None

    @staticmethod
    def _is_remote_person_input(delivery: dict[str, Any]) -> bool:
        """A remote person's Web message admitted as a steer by ``ui.steer_session_messages``.

        Decided by the admission recorded with the Delivery, never by the live setting, so a
        message promoted from the queue by Send Now keeps the path it was admitted on.
        """
        payload = delivery_store.delivery_payload(delivery)
        return (
            payload.get("author") == "user"
            and payload.get("source") == "user"
            and delivery_store.delivery_has_remote_resource_context(delivery)
            and delivery_store.admitted_by_policy_reason(delivery, delivery_store.STEER_SESSION_MESSAGES_REASON)
        )

    @staticmethod
    def _delivery_agent_runs_can_start(
        conn: Connection,
        delivery: dict[str, Any],
    ) -> bool:
        """Whether a Delivery's linked Agent Runs can still be claimed.

        A Run that already settled terminally (or asked to cancel) leaves its
        Delivery permanently unexecutable: every claim fails the Agent Run guard,
        and because recovery drains the same queue on startup, one such row turns
        into a controller crash loop. ``_claim_start_batch`` retires it instead.
        """

        from storage.background import inspect_agent_runs_for_turn_in_connection

        run_ids = delivery_store.agent_run_ids_for_delivery(conn, delivery)
        if not run_ids:
            return True
        eligible_run_ids, stale_run_ids = inspect_agent_runs_for_turn_in_connection(
            conn, run_ids
        )
        return not stale_run_ids and eligible_run_ids == run_ids

    @classmethod
    def _retire_unstartable_deliveries(
        cls,
        conn: Connection,
        session_id: str,
        deliveries: list[dict[str, Any]],
    ) -> None:
        """Retire Deliveries no Agent Run will ever execute, in the claim path.

        Every start claim funnels through ``_claim_start_batch`` — startup drain,
        live FIFO drain, explicit queue promotion, immediate admission — so
        retiring here is what keeps one poisoned row from bricking any of them.
        """

        for delivery in deliveries:
            if not cls._retire_delivery_not_written(
                conn,
                session_id,
                str(delivery["id"]),
                reason="terminal_agent_run_before_start_claim",
            ):
                raise RuntimeError(
                    "unstartable Delivery retirement lost: "
                    f"session={session_id} delivery={delivery['id']}"
                )
            logger.warning(
                "retired Delivery=%s because its Agent Run can no longer start",
                delivery["id"],
            )

    @staticmethod
    def _start_claim_retired_rows(
        conn: Connection,
        deliveries: list[dict[str, Any]],
    ) -> bool:
        """Whether a refused start claim retired rows, so the queue moved on."""

        for delivery in deliveries:
            row = delivery_store.get_delivery(conn, str(delivery["id"]))
            if row is not None and str(row["state"]) == "retired":
                return True
        return False

    @classmethod
    def _settle_runs_for_retired_delivery(
        cls, conn: Connection, delivery: dict[str, Any] | None, *, user_canceled: bool = False,
    ) -> list[str]:
        """Settle in the retirement transaction. System retirement must not
        erase a Watch report by stamping it as a user cancellation.
        """

        # The Turn notifies its owner. A requeue or retirement also changes the
        # room's queue. Coalesce batch members and publish only after commit.
        if delivery and delivery.get("room_id"):
            from storage.background_turn_runs import _defer_queue_updated_from_connection

            _defer_queue_updated_from_connection(conn, delivery["room_id"])
        if delivery is None or delivery.get("state") != "retired":
            return []
        from storage.background import (
            cancel_agent_runs_for_retired_deliveries_in_connection,
        )

        if not user_canceled:
            cls._fail_unaccepted_reports(conn, delivery, "watch_report_not_delivered", watch_only=True)
        return cancel_agent_runs_for_retired_deliveries_in_connection(
            conn,
            session_id=str(delivery["session_id"]),
            delivery_ids=[str(delivery["id"])],
        )

    @classmethod
    def _record_definitive_delivery_attempt(
        cls,
        conn: Connection,
        delivery_id: str,
        *,
        user_canceled: bool = False,
        **kwargs: Any,
    ) -> dict[str, Any] | None:
        delivery = delivery_store.record_definitive_attempt(
            conn,
            delivery_id,
            **kwargs,
        )
        cls._settle_runs_for_retired_delivery(conn, delivery, user_canceled=user_canceled)
        return delivery

    @classmethod
    def _terminalize_detached_run_replacement(
        cls,
        conn: Connection,
        *,
        run_id: str,
        session_id: str,
        current: dict[str, Any],
    ) -> bool:
        """Give the Turn owner sole authority to terminalize a canceled successor."""

        if current.get("control_mode") != "replace" or current.get(
            "control_state"
        ) not in {
            "pending",
            "interrupting",
            "waiting_terminal",
            "reconciling",
        }:
            return False
        run = conn.execute(
            select(agent_runs.c.status, agent_runs.c.delivery_id)
            .where(agent_runs.c.id == run_id)
            .where(agent_runs.c.session_id == session_id)
            .limit(1)
        ).mappings().first()
        successor_delivery_id = str(
            current.get("control_successor_delivery_id") or ""
        )
        successor_turn_id = str(current.get("control_successor_turn_id") or "")
        if (
            run is None
            or normalize_run_status(run["status"]) not in {"queued", "running"}
            or str(run["delivery_id"] or "") != successor_delivery_id
            or not successor_turn_id
        ):
            return False
        successor = delivery_store.get_turn(conn, successor_turn_id)
        successor_delivery = delivery_store.get_delivery(
            conn,
            successor_delivery_id,
        )
        if (
            successor is None
            or successor["session_id"] != session_id
            or successor["state"] != "waiting"
            or successor["initial_delivery_id"] != successor_delivery_id
            or successor_delivery is None
            or successor_delivery["session_id"] != session_id
            or successor_delivery["state"] != "interrupt_waiting"
            or successor_delivery["turn_id"] != successor_turn_id
            or successor_delivery["turn_role"] != "initial"
        ):
            return False
        terminalized = cls._write_terminal_snapshot(
            conn,
            successor_turn_id,
            outcome="not_written",
            settled_by="agent_run_canceled",
            evidence_kind="replacement_run_canceled",
        )
        if not terminalized.get("changed"):
            raise RuntimeError("replacement Run cancellation lost Turn authority")
        return True

    @classmethod
    def retire_waiting_successor(
        cls,
        conn: Connection,
        session_id: str,
        delivery_id: str,
        *,
        reason: str,
    ) -> bool:
        """Retire an ``interrupt_waiting`` replacement Delivery under Turn-owner authority."""
        delivery = delivery_store.get_delivery(conn, delivery_id)
        if (
            delivery is None
            or delivery["session_id"] != session_id
            or delivery["state"] != "interrupt_waiting"
            or delivery_store.is_quota_row(delivery)
        ):
            return False
        successor_turn_id = str(delivery.get("turn_id") or "")
        if successor_turn_id:
            successor = delivery_store.get_turn(conn, successor_turn_id)
            if (
                successor is None
                or successor["session_id"] != session_id
                or successor["initial_delivery_id"] != delivery_id
                or delivery.get("turn_role") != "initial"
                or successor["state"] != "waiting"
            ):
                return False
            terminalized = cls._write_terminal_snapshot(
                conn,
                successor_turn_id,
                outcome="not_written",
                settled_by=reason,
                evidence_kind=reason,
            )
            if not terminalized.get("changed"):
                return False
        return delivery_store.retire_waiting_successor(
            conn,
            session_id,
            delivery_id,
            reason=reason,
        )

    @classmethod
    def _retire_delivery_not_written(
        cls,
        conn: Connection,
        session_id: str,
        delivery_id: str,
        *,
        reason: str,
        stopped_by: str | None = None,
    ) -> bool:
        retired = delivery_store.retire_not_written(
            conn,
            session_id,
            delivery_id,
            reason=reason,
            stopped_by=stopped_by,
        )
        if retired:
            cls._settle_runs_for_retired_delivery(
                conn,
                delivery_store.get_delivery(conn, delivery_id),
            )
        return retired

    def _claim_fifo_batch_in_transaction(
        self,
        conn: Connection,
        *,
        owner: _RuntimeStartOwner | None,
        session_id: str,
        backend: str,
        expected_head_id: str | None = None,
        expected_head_version: int | None = None,
        checked_restart: tuple[int, ...] | None = None,
        owner_factory: Callable[[Connection, list[dict[str, Any]]], ContextManager[_RuntimeStartOwner]] | None = None,
    ) -> str | None:
        """Claim the exact open FIFO head while the caller owns SQLite's writer slot."""

        if owner is None and owner_factory is None:
            raise ValueError("FIFO claim requires a runtime owner or owner factory")

        if (
            delivery_store.active_turn(conn, session_id) is not None
            or self._managed_restart is not None
            or backend in self._draining_backends
            or session_id in self._resetting_conversations
        ):
            return None
        while True:
            head = delivery_store.claimable_fifo_head(conn, session_id)
            queued = delivery_store.claimable_fifo_prefix(conn, session_id)
            if head is None or not queued or str(queued[0]["id"]) != str(head["id"]):
                return None
            if expected_head_id is not None and (
                str(head["id"]) != expected_head_id
                or int(head["version"]) != expected_head_version
            ):
                return None
            segment_payloads = _collect_delivery_segment(queued)
            segment = [
                delivery_store.get_delivery(conn, str(row["id"]))
                for row in segment_payloads
            ]
            if not segment or any(row is None for row in segment):
                return None
            delivery_rows = [row for row in segment if row is not None]
            invalid_rows = [
                row
                for row in delivery_rows
                if not self._has_resolvable_delivery_input(conn, row)
            ]
            if invalid_rows:
                for row in invalid_rows:
                    if not self._retire_delivery_not_written(
                        conn,
                        session_id,
                        str(row["id"]),
                        reason="invalid_input_before_fifo_claim",
                    ):
                        raise RuntimeError("invalid FIFO Delivery retirement lost")
                    logger.warning(
                        "retired queued Delivery=%s because it has no resolvable input",
                        row["id"],
                    )
                continue
            unstartable_rows = [row for row in delivery_rows if not self._delivery_agent_runs_can_start(conn, row)]
            if unstartable_rows:
                self._retire_unstartable_deliveries(
                    conn,
                    session_id,
                    unstartable_rows,
                )
                continue
            turn_id = delivery_store.new_turn_id()
            dispatch_text = _segment_dispatch_text(segment_payloads)
            if owner is not None:
                claimed = self._claim_start_batch(
                    conn,
                    owner=owner,
                    turn_id=turn_id,
                    session_id=session_id,
                    backend=backend,
                    deliveries=delivery_rows,
                    checked_restart=checked_restart,
                    dispatch_text=dispatch_text,
                )
            else:
                assert owner_factory is not None
                with owner_factory(conn, delivery_rows) as prepared_owner:
                    prepared_backend = prepared_owner.backend or backend
                    if prepared_backend in self._draining_backends:
                        self._deferred_restart_sessions.setdefault(
                            prepared_backend,
                            set(),
                        ).add(session_id)
                        return None
                    claimed = self._claim_start_batch(
                        conn,
                        owner=prepared_owner,
                        turn_id=turn_id,
                        session_id=session_id,
                        backend=prepared_backend,
                        deliveries=delivery_rows,
                        checked_restart=checked_restart,
                        dispatch_text=dispatch_text,
                    )
            if claimed is not None:
                return turn_id
            if self._start_claim_retired_rows(conn, delivery_rows):
                continue
            return None

    def _hydrate_delivery_context(
        self,
        context: "MessageContext",
        delivery: dict[str, Any],
    ) -> dict[str, Any]:
        """Restore dispatch inputs only from the durable Delivery snapshot."""

        with self._sqlite_engine().connect() as conn:
            payload = delivery_store.execution_delivery_payload(conn, delivery)
        context.platform = str(payload.get("platform") or context.platform or "avibe")
        native_message_id = _answered_message_id(payload)
        context.message_id = (
            native_message_id
            if context.platform != "avibe" and native_message_id
            else str(delivery["id"])
        )
        if context.platform_specific is None:
            context.platform_specific = {}
        metadata = payload.get("metadata") or {}
        if payload.get("source") != "harness":
            metadata = delivery_store.metadata_without_delegated_owner(metadata)
            metadata.pop(SCHEDULED_PROVENANCE_KEY, None)
            payload["metadata"] = metadata
        raw_snapshot = delivery.get("snapshot_json")
        try:
            snapshot = json.loads(raw_snapshot) if isinstance(raw_snapshot, str) else {}
        except (TypeError, ValueError):
            snapshot = {}
        legacy_workbench = not delivery.get("message_id") and context.platform == "avibe" and (
            not isinstance(snapshot, dict) or "message_kind" not in snapshot
        )
        author_id = payload.get("author_id")
        if legacy_workbench and not author_id:
            author_id = delivery_store.legacy_admitted_user_id(metadata)
        if author_id:
            context.user_id = str(author_id)
        context.message_kind = normalize_message_kind(payload.get("message_kind"))
        context.is_original_human_text = context.message_kind == "original"
        context.platform_specific.update(
            {
                "delivery_id": str(delivery["id"]),
                "delivery_source": payload.get("source"),
                "vibey_resume": delivery_store.is_vibey_resume_payload(payload),
                "vibey_source_turn_id": delivery_store.vibey_retry_source(payload) or None,
                "scope_id": payload.get("scope_id"),
                "display_text": payload.get("text") or "",
                "message_content": dict(payload.get("content") or {}),
                "message_metadata": dict(metadata),
                "author_id": author_id,
                "author_name": payload.get("author_name"),
                "native_message_id": payload.get("native_message_id"),
                "message_kind": context.message_kind,
                "delivery_admission_context": (
                    delivery_store.delivery_admission_context(delivery)
                ),
            }
        )
        from core.workbench_media import (
            file_attachments_from_specs,
            resolve_delivery_attachments,
        )

        attachments = (payload.get("content") or {}).get("attachments") or []
        with self._sqlite_engine().connect() as conn:
            specs = resolve_delivery_attachments(conn, delivery, attachments)
        context.files = file_attachments_from_specs(specs)
        context.is_original_human_attachment = bool(
            context.message_kind == "original" and context.files
        )
        return payload

    @staticmethod
    def _lifecycle_anchor_for_delivery(
        delivery: dict[str, Any],
        session_id: str,
    ) -> str:
        """Use the same raw anchor that capture and `/new` use for this turn."""

        admission_context = delivery_store.delivery_admission_context(delivery)
        route = (
            admission_context.get("message_handler_route")
            if isinstance(admission_context, dict)
            else None
        )
        if isinstance(route, dict):
            raw_session_id = route.get("base_session_id")
            if isinstance(raw_session_id, str) and raw_session_id:
                return raw_session_id
        return session_id

    def _has_resolvable_delivery_input(
        self,
        conn: Connection,
        delivery: dict[str, Any],
    ) -> bool:
        payload = delivery_store.delivery_payload(delivery)
        if delivery_store.is_quota_row(delivery):
            leader = (delivery_store.turn_carry(delivery) or {}).get("quota_leader")
            if leader:
                from storage.quota_callers import participants

                owner = delivery_store.get_delivery(conn, leader)
                return bool(owner and owner["state"] == delivery["state"] == "claimed"
                            and owner["turn_id"] == delivery["turn_id"] and delivery["id"] in participants(owner))
            return quota.executable(delivery, payload)
        if delivery_store.is_vibey_resume_payload(payload):
            return True
        from core.workbench_media import resolve_delivery_attachments

        specs = resolve_delivery_attachments(
            conn,
            delivery,
            (payload.get("content") or {}).get("attachments"),
        )
        return delivery_store.has_substantive_content(
            delivery,
            has_attachments=bool(specs),
        )

    def _answered_todos(self, deliveries) -> tuple[str, ...]:
        """What stands above an input in which the user answers to-dos of the partner. Only a look, and no fault keeps his words back."""
        from core import todos

        try:
            with self._sqlite_engine().connect() as conn:
                return todos.answers(conn, [str(row['id']) for row in deliveries])
        except Exception:
            logger.warning('Could not say which to-do an input answers', exc_info=True)
            return ()

    @staticmethod
    def _plan_lines(conn, session_id, deliveries) -> tuple[str, ...]:
        """What stands before an input: once what of the last slip was not kept, who waits for what the Session has in hand, and
        what it waited for itself with this answer. Only a look."""
        from core import closing_slip
        from storage import matters

        ids = [str(row["id"]) for row in deliveries]
        message = deliveries[0]["message_id"] if deliveries[0]["state"] == "accepted" else None
        try:
            told = closing_slip.untold(conn, session_id, message)
            return tuple([f"[{line}]" for line in told] + matters.waiting_lines(conn, session_id, message_id=message) + matters.before(conn, session_id, ids, message_id=message))
        except Exception:
            logger.warning("Could not read what Session=%s waits for", session_id, exc_info=True)
            return ()

    @staticmethod
    def _topic_place(conn, leader) -> str | None:
        from storage import topic_place

        try:
            return topic_place.told_with(conn, leader)
        except Exception:
            logger.warning("Could not read where Session=%s stands", leader["session_id"], exc_info=True)
            return None

    @staticmethod
    def _sender_authorization_context(payload: Mapping[str, Any]):
        from storage import resource_access_service
        from vibe.authorization import instance_owner_context

        metadata = payload.get("metadata") if isinstance(payload.get("metadata"), Mapping) else None
        if metadata and resource_access_service.RESOURCE_USER_CONTEXT_METADATA_KEY in metadata:
            try:
                return resource_access_service.resource_user_context_from_metadata(metadata)
            except resource_access_service.ResourceAccessError:
                return None
        if payload.get("author_id") == "local":
            return instance_owner_context()
        return None

    @classmethod
    def _input_mentions(
        cls,
        conn: Connection,
        deliveries: list[dict[str, Any]],
        payloads: list[dict[str, Any]],
        receiver_session_id: str,
    ) -> tuple[Any, ...]:
        from core.mention_resolution import resolve_input_mentions

        seen: set[str] = set()
        entries: list[Any] = []
        try:
            for row, payload in zip(deliveries, payloads):
                if payload.get("source") != "user" or payload.get("platform") != "avibe":
                    continue
                text = str(payload.get("text") or row.get("dispatch_text") or "")
                if "#<" not in text and "@<mail:" not in text:
                    continue
                sender = cls._sender_authorization_context(payload)
                if sender is None:
                    continue
                for entry in resolve_input_mentions(
                    conn,
                    text,
                    authorization_context=sender,
                    receiver_session_id=receiver_session_id,
                ):
                    if entry.address not in seen:
                        seen.add(entry.address)
                        entries.append(entry)
        except Exception:
            logger.warning("Could not resolve input mentions for Session=%s", receiver_session_id, exc_info=True)
            return ()
        return tuple(entries)

    def _hydrate_delivery_batch_context(
        self,
        context: "MessageContext",
        deliveries: list[dict[str, Any]],
    ) -> dict[str, Any]:
        if not deliveries:
            raise RuntimeError("a durable Turn has no initial Delivery batch")
        first = self._hydrate_delivery_context(context, deliveries[0])
        payloads = [delivery_store.delivery_payload(row) for row in deliveries]
        if topic_of(deliveries[0]):
            # Before topics took the main chat's road, their words came in a chat app's envelope. They are a person's.
            first, *payloads = ({**payload, "source": "user"} for payload in (first, *payloads))
        # One merged user input can own several independent witnesses. Supply
        # them before native dispatch; the accepted Message keeps the same order.
        from storage import message_quotes, message_reactions, revision_replies

        # Never consume reply facts supplied by an input surface. Resolve only
        # the host's admission ids, including a merged non-leader after restart.
        members = (first.get('metadata') or {}).get(revision_replies.FACTS) if deliveries[0].get('message_id') else (
            revision_replies.member_keys(deliveries))
        context.platform_specific.pop('owner_reply_facts', None)
        context.platform_specific.pop('quoted_words', None)
        context.platform_specific.pop('quotes', None)
        context.platform_specific.pop('input_mentions', None)
        context.platform_specific.pop('ticked_lines', None)
        if first.get('source') == 'user' and first.get('platform') == 'avibe':
            context.platform_specific['ticked_lines'] = [*((first.get('metadata') or {}).get(message_reactions.TICKED) or ()),
                                                         *self._answered_todos(deliveries)]
        whole, inside = ((first.get('content') or {}).get(key) for key in (message_quotes.KEY, message_quotes.PASSAGES))
        if first.get('source') == 'user' and (whole or inside):
            with self._sqlite_engine().connect() as conn:
                context.platform_specific['quotes'] = message_quotes.named(conn, room_of(deliveries[0]), first['content'])
                if whole and whole['span']:  # Sent when selected words still hung above the box: not in his text.
                    context.platform_specific['quoted_words'] = message_quotes.heard(
                        conn, room_of(deliveries[0]), first['content'])
        if isinstance(members, list) and members and first.get('source') == 'user' and first.get('platform') == 'avibe':
            with self._sqlite_engine().connect() as conn:
                context.platform_specific['owner_reply_facts'] = revision_replies.execution_facts(
                    conn, room_of(deliveries[0]), members, user_id=deliveries[0].get('message_id'),
                )
        attachments = [
            attachment
            for payload in payloads
            for attachment in ((payload.get("content") or {}).get("attachments") or [])
        ]
        from core.workbench_media import (
            file_attachments_from_specs,
            resolve_delivery_attachments,
        )

        receiver_session_id = str(context.platform_specific.get("agent_session_id") or "").strip()
        harness_sources = [] if delivery_store.continues_context(deliveries[0]) else _batch_harness_sources(
            first, payloads[:1] if delivery_store.is_quota_row(deliveries[0]) else payloads,
        )
        context.platform_specific["bot_im_origins"] = [spec["im_origin"] for spec in harness_sources if spec.get("im_origin")]
        harness_hints = []
        room_input = None
        plan_lines = ()
        speaks_by_send = slip = False
        with self._sqlite_engine().connect() as conn:
            leader = deliveries[0]
            leader_turn_id = leader.get("turn_id") or leader.get("current_target_turn_id")
            target_sid = receiver_session_id or str(leader["session_id"])
            # Recovery can hydrate one leader for an already materialized batch. The
            # Message retains its members; never label their combined words as a device question.
            context.platform_specific.pop("original_hardware_input", None)
            surface = context.platform_specific["delivery_admission_context"].get("surface_request")
            if (len(deliveries) == 1 and first.get("source") == "user"
                    and isinstance(surface, dict) and surface.get("origin") == "voice_hardware"
                    and not (first.get("metadata") or {}).get("merged_delivery_ids")):
                from storage.surface_text import is_original_hardware_input

                if is_original_hardware_input(conn, leader, target_sid):
                    context.platform_specific["original_hardware_input"] = True
            if leader_turn_id:
                try:
                    from storage import turn_speech

                    speech = turn_speech.facts(conn, leader_turn_id)
                    speaks_by_send, slip = speech.get("speaks_by_send") is True, speech.get("slip") is True
                except Exception:
                    logger.warning("Could not read speaks_by_send mark for Turn=%s", leader_turn_id, exc_info=True)
                    speaks_by_send = False
            if speaks_by_send:
                from core.agent_input import resolve_room_input

                room_input = resolve_room_input(conn, target_sid, leader, first)
                if slip:
                    plan_lines = self._plan_lines(conn, target_sid, deliveries)
                if news := turn_speech.news_above(conn, leader_turn_id, leader["id"]):
                    plan_lines = (news, *plan_lines)
            context.platform_specific["topic_place"] = self._topic_place(conn, leader)
            if first.get("source") == "user" and first.get("platform") == "avibe":
                context.platform_specific["input_mentions"] = self._input_mentions(conn, deliveries, payloads, target_sid)
            specs = [file for row, payload in zip(deliveries, payloads)
                     for file in resolve_delivery_attachments(conn, row, (payload.get("content") or {}).get("attachments"))]
            run_ids = list(
                dict.fromkeys(
                    run_id
                    for row in deliveries
                    for run_id in delivery_store.agent_run_ids_for_delivery(conn, row)
                )
            )
            harness_hints += [harness_hint(spec, receiver=receiver_session_id) for spec in harness_sources]
            late, whose = {}, {}
            warn_for: set[str] = set()
            if run_ids and harness_sources:
                from storage.harness_delivery import late_facts, whose_note

                # A batch read again after a restart has one Delivery here; its Message kept the Run of each letter.
                run_ids = list(dict.fromkeys([*run_ids, *(str(spec.get("task_execution_id") or "") for spec in harness_sources)]))
                if any(spec.get("task_trigger_kind") == "scheduled" for spec in harness_sources):
                    late = late_facts(conn, run_ids, warn_for=warn_for)
                else:
                    # Quota re-entry owns Runs too, but is not a fresh dispatch.
                    trigger = harness_sources[0].get("task_trigger_kind")
                    if trigger in ("watch", "agent_run"):
                        late = late_facts(conn, run_ids, trigger=trigger, warn_for=warn_for)
                if any(spec.get("task_trigger_kind") in ("scheduled", "watch") for spec in harness_sources):
                    whose = whose_note(conn, run_ids, receiver_session_id)
            old = {str(spec.get("task_execution_id")): old_send_fact(command) for spec in harness_sources if (command := spec.get("old_command"))}
            read = turn_speech.final_is_read(conn, target_sid, harness_sources) if leader_turn_id and not speaks_by_send else {}
            harness_members = [(harness_source(spec, speaks_by_send=speaks_by_send), hint,
                                ", ".join(facts[run_id] for facts in (old, whose, late, read) if (run_id := str(spec.get("task_execution_id"))) in facts))
                               for spec, hint in zip(harness_sources, harness_hints)]
            # Carried inputs say so first, in the same Harness lines (approved copy).
            carry_line = delivery_store.turn_carry_line(payloads)
            if carry_line:
                harness_hints.insert(0, carry_line)
        context.files = file_attachments_from_specs(specs)
        context.platform_specific.pop("room_input", None)
        context.platform_specific.pop("plan_lines", None)
        if plan_lines:
            context.platform_specific["plan_lines"] = plan_lines
        context.platform_specific.pop("speaks_by_send", None)
        context.platform_specific.pop("slip", None)
        context.platform_specific.pop("system_authored_input", None)
        if speaks_by_send:
            context.platform_specific["speaks_by_send"] = True
            if slip:
                context.platform_specific["slip"] = True
            if harness_sources and all(
                str(spec.get("task_trigger_kind") or "").strip() in {"quota_continuation", "mail"}
                for spec in harness_sources
            ):
                context.platform_specific["system_authored_input"] = True
        if room_input:
            context.platform_specific["room_input"] = room_input
        context.platform_specific.update(
            {
                "delivery_id": str(deliveries[0]["id"]),
                "delivery_ids": [str(row["id"]) for row in deliveries],
                # Every reaction target this Turn absorbed. Only the first
                # Delivery hydrates the dispatch context, so without this the
                # admission receipts of the merged rest are never cleared.
                "delivery_ack_targets": [
                    target
                    for target in (
                        self._delivery_ack_target(row) for row in deliveries
                    )
                    if target
                ],
                # Every display snapshot this Turn dispatches, in FIFO order.
                # ``_hydrate_delivery_context`` set the singular ``display_text`` from
                # the FIRST Delivery only, while ``_segment_dispatch_text`` sends the
                # whole merged batch to the backend: a consumer that shows one prompt
                # (the IM prompt echo) would announce one instruction for a result that
                # answers several. Snapshots, never ``dispatch_text`` — the replay
                # guards prepended there are backend-only.
                "display_texts": [
                    str(payload.get("text") or "")
                    for payload in payloads
                    if str(payload.get("text") or "").strip()
                ],
                # Same reason, one layer in: for the kinds whose prompt Avibe COMPOSES
                # (watch / webhook / hook) the snapshot above holds the generated
                # evidence too, so the echo shows the definition's stored instruction
                # instead — and an instruction edited between two firings leaves a
                # merged batch dispatching two different ones. Each Delivery's own
                # stamped instruction, from its captured provenance.
                "harness_display_prompts": [
                    instruction
                    for instruction in (
                        str(
                            (
                                (_scheduled_provenance(payload) or {}).get(
                                    "platform_specific"
                                )
                                or {}
                            ).get("harness_display_prompt")
                            or ""
                        ).strip()
                        for payload in payloads
                    )
                    if instruction
                ],
                # One sender label per Delivery, in FIFO order: a merged batch of Agent
                # Runs or callbacks shares a merge key but not a sender, and the leader's
                # provenance alone would attribute every body to the first one.
                "harness_sources": [
                    harness_source(spec, speaks_by_send=speaks_by_send) for spec in harness_sources
                ],
                # And where each one's result goes, named once per distinct hint (``harness_hints``).
                "harness_hints": harness_hints,
                # All of one letter together, so that a merged batch says of each what is so for it.
                "harness_members": harness_members,
                "harness_late_warning": any(str(spec.get("task_execution_id")) in warn_for for spec in harness_sources),
                "message_content": {
                    "text": "\n".join(
                        str(payload.get("text") or "")
                        for payload in payloads
                        if str(payload.get("text") or "")
                    ),
                    **({"attachments": attachments} if attachments else {}),
                },
            }
        )
        self._append_accepted_agent_run_ids(context.platform_specific, run_ids)
        return first

    @staticmethod
    def _insert_delivery(
        conn: Connection,
        request: DeliveryRequest,
        *,
        priority: str,
        state: str,
    ) -> dict[str, Any]:
        from core.input_admission import existing_delivery

        delivery_id = request.delivery_id or delivery_store.new_delivery_id()
        existing = existing_delivery(
            conn,
            session_id=request.session_id,
            delivery_id=delivery_id,
            platform=request.platform,
            native_message_id=request.native_message_id,
            scope_id=request.scope_id,
        )
        if existing is not None:
            return existing
        dedupe_key = delivery_store.native_dedupe_key(
            request.platform,
            request.native_message_id,
            scope_id=request.scope_id,
        )
        return delivery_store.insert_delivery(
            conn,
            delivery_id=delivery_id,
            session_id=request.session_id,
            priority=priority,
            state=state,
            snapshot=SessionTurnManager._delivery_snapshot(request),
            dispatch_text=str(request.content or ""),
            dedupe_key=dedupe_key,
            history_event={
                "kind": "admission",
                "priority": priority,
                "state": state,
                **(
                    {"context": dict(request.admission_context)}
                    if request.admission_context
                    else {}
                ),
            },
        )

    def _active_identity(
        self,
        backend: str,
        session_id: str,
        logical_turn_id: str,
    ) -> tuple[str, str] | None:
        return active_steer_identity(
            self.controller,
            backend,
            session_id,
            expected_logical_turn_id=logical_turn_id,
            include_interrupting=backend == "claude" and logical_turn_id in self._unknown_interrupts,
        )

    async def _steer(self, backend: str, request: SteerRequest):
        return await steer_active_turn(self.controller, backend, request)

    async def _attempt_steer(self, backend: str, request: SteerRequest):
        try:
            return await self._steer(backend, request)
        except Exception as exc:
            logger.exception(
                "native steering outcome is unknown for Session=%s Turn=%s",
                request.target_session_id,
                request.expected_logical_turn_id,
            )
            return steer_result(
                SteerOutcome.UNKNOWN,
                reason="adapter_error",
                error_type=type(exc).__name__,
            )

    async def _dispatch_steer_batch(
        self,
        backend: str,
        deliveries: list[dict[str, Any]],
        *,
        logical_turn_id: str,
        native_turn_id: str,
        attempt_id: str,
        context: "MessageContext",
    ) -> DeliveryResult:
        # Off-loop claims are covered by _inflight_admissions until this
        # handoff (no intervening yield). Pending steers claim on this loop.
        # The adapter alone cannot see preparation or receipt persistence.
        self._dispatching_steers[attempt_id] = str(deliveries[0]["session_id"])
        try:
            return await self._send_steer_batch(
                backend, deliveries, logical_turn_id=logical_turn_id, native_turn_id=native_turn_id,
                attempt_id=attempt_id, context=context,
            )
        finally:
            self._dispatching_steers.pop(attempt_id, None)
            for row in deliveries:
                self._wake_next_input(row["id"])

    async def _send_steer_batch(
        self,
        backend: str,
        deliveries: list[dict[str, Any]],
        *,
        logical_turn_id: str,
        native_turn_id: str,
        attempt_id: str,
        context: "MessageContext",
    ) -> DeliveryResult:
        delivery_id = str(deliveries[0]["id"])
        # The steering claim has committed. Other viewers must see the same
        # read-only pending row while the native write is in flight.
        self._publish_queue_update(room_of(deliveries[0]))
        denied_ids: set[str] | None = set()
        try:
            from core.workbench_media import file_attachments_from_specs, resolve_delivery_attachments

            refs = [(delivery_store.delivery_payload(row).get("content") or {}).get("attachments") or []
                    for row in deliveries]

            def resolve_files():
                with self._sqlite_engine().connect() as conn:
                    specs = [file for row, items in zip(deliveries, refs)
                             for file in resolve_delivery_attachments(conn, row, items)]
                files = tuple(file_attachments_from_specs(specs) or ())
                # Never accept the text while silently losing one of its attachments.
                if len(files) != sum(map(len, refs)) or any(not Path(file.local_path).is_file() for file in files):
                    return None
                return files

            files = await self._run_off_loop(resolve_files) if any(refs) else ()
            if files is None:
                return await self._finish_steer(
                    delivery_id,
                    steer_result(SteerOutcome.REFUSED, reason="attachments_unavailable"),
                    context=context, expected_attempt_id=attempt_id,
                )
            metadata = await self._steer_input_metadata(deliveries)
            request = SteerRequest(
                target_session_id=str(deliveries[0]["session_id"]),
                expected_logical_turn_id=logical_turn_id,
                expected_native_turn_id=native_turn_id,
                text=_segment_dispatch_text(deliveries),
                attempt_id=attempt_id,
                input_ids=tuple(str(row["id"]) for row in deliveries),
                input_metadata=metadata,
                files=files,
            )
            # Run the authorization read immediately before any native write: for a
            # shared Bot input, and for a person's remote Web message steered into an
            # ordinary Session (``ui.steer_session_messages``), whose start would be
            # rechecked the same way.
            remote_inputs = [
                row for row in deliveries
                if delivery_store.web_bot_conversation_identity(row) is not None
                or self._is_remote_person_input(row)
            ]
            if remote_inputs:
                def check_steer() -> dict[str, str] | None:
                    grants = {
                        row["id"]: self._resolve_web_bot_delivery(row) for row in remote_inputs
                        if delivery_store.web_bot_conversation_identity(row) is not None
                    }
                    with self._sqlite_engine().connect() as conn, _sqlite_read_snapshot(conn):
                        if grants:
                            # Recovery or a withdrawal can retire the attempt while the
                            # issuer is answering. Never write an obsolete attempt.
                            pending = delivery_store.attempt_deliveries(conn, attempt_id)
                            if {row["id"]: row["version"] for row in pending} != {
                                row["id"]: row["version"] for row in deliveries
                            }:
                                return None
                            target = delivery_store.get_turn(conn, logical_turn_id)
                            # A stopped Turn cannot take this addition. Keep it in
                            # FIFO for the next start, with a fresh access check.
                            if (not target or target["state"] != "active"
                                    or target["control_state"] in {"pending", "interrupting", "waiting_terminal"}):
                                return None
                        return {
                            str(row["id"]): reason for row in remote_inputs
                            if (reason := self._remote_delivery_execution_denial(conn, row, web_bot_grant=grants.get(row["id"])))
                        }

                denied_ids = await self._run_off_loop(check_steer)
        except asyncio.CancelledError:
            await self._finish_steer(
                delivery_id,
                steer_result(SteerOutcome.REFUSED, reason="preparation_cancelled"),
                context=context,
                expected_attempt_id=attempt_id,
            )
            raise
        except Exception as exc:
            logger.exception("steering preparation failed before native write for delivery=%s", delivery_id)
            receipt = steer_result(
                SteerOutcome.REFUSED,
                reason="preparation_failed",
                error_type=type(exc).__name__,
            )
        else:
            if denied_ids is None or (remote_inputs and request.target_session_id in self._resetting_conversations):
                return await self._finish_steer(
                    delivery_id, steer_result(SteerOutcome.NOT_ACTIVE),
                    context=context, expected_attempt_id=attempt_id,
                )
            # In a mixed batch a refusal retires only the denied inputs.
            if denied_ids:
                return await self._finish_steer(
                    delivery_id, steer_result(SteerOutcome.REFUSED, reason="remote_chat_access_forbidden", denials=denied_ids),
                    context=context, expected_attempt_id=attempt_id, retire_delivery_ids=set(denied_ids),
                )
            handed_at = delivery_store.turn_now_iso()
            receipt = await self._attempt_steer(backend, request)
            return await self._finish_steer(
                delivery_id, receipt, context=context, expected_attempt_id=attempt_id, handed_at=handed_at,
            )
        return await self._finish_steer(delivery_id, receipt, context=context, expected_attempt_id=attempt_id)

    async def _reconcile_steer_attempt(
        self,
        backend: str,
        request: SteerReconcileRequest,
    ):
        try:
            return await reconcile_steer_attempt(self.controller, backend, request)
        except Exception as exc:
            logger.exception(
                "native steering reconciliation failed for Session=%s Turn=%s Attempt=%s",
                request.target_session_id,
                request.expected_logical_turn_id,
                request.attempt_id,
            )
            return steer_result(
                SteerOutcome.UNKNOWN,
                reason="adapter_reconciliation_error",
                error_type=type(exc).__name__,
            )

    def _observe_active_delivery_turn(
        self,
        session_id: str,
    ) -> tuple[dict[str, Any] | None, tuple[str, str] | None]:
        with self._sqlite_engine().connect() as conn:
            turn = delivery_store.active_turn(conn, session_id)
        if turn is None:
            return turn, None
        identity = self._active_identity(
            str(turn["backend"]),
            session_id,
            str(turn["id"]),
        )
        persisted_native_id = str(turn.get("native_turn_id") or "").strip()
        if identity is None and turn["state"] == "active" and persisted_native_id:
            identity = (str(turn["id"]), persisted_native_id)
        if identity is not None and turn["state"] != "active":
            with self._sqlite_engine().begin() as conn:
                reserve_write_lock(conn)
                latest = delivery_store.get_turn(conn, str(turn["id"]))
                if latest is None or latest["state"] not in delivery_store.TURN_OWNER_STATES:
                    return latest, None
                bound = delivery_store.bind_native_start(
                    conn,
                    str(turn["id"]),
                    expected_version=int(latest["version"]),
                    runtime_key=latest.get("runtime_key"),
                    runtime_turn_id=latest.get("runtime_turn_id"),
                    native_turn_id=identity[1],
                )
                if bound is None:
                    return latest, None
                turn = bound
        return turn, identity

    async def _observe_active_delivery_turn_async(
        self,
        session_id: str,
    ) -> tuple[dict[str, Any] | None, tuple[str, str] | None]:
        def _read_active() -> dict[str, Any] | None:
            with self._sqlite_engine().connect() as conn:
                return delivery_store.active_turn(conn, session_id)

        turn = await self._run_off_loop(_read_active)
        if turn is None:
            return turn, None
        identity = self._active_identity(
            str(turn["backend"]),
            session_id,
            str(turn["id"]),
        )
        persisted_native_id = str(turn.get("native_turn_id") or "").strip()
        if identity is None and turn["state"] == "active" and persisted_native_id:
            identity = (str(turn["id"]), persisted_native_id)
        if identity is not None and turn["state"] != "active":
            observed_turn_id = str(turn["id"])
            observed_native_id = identity[1]

            @track_read_op("delivery_tx")
            def _bind_observed_native() -> tuple[dict[str, Any] | None, tuple[str, str] | None]:
                with self._sqlite_engine().begin() as conn:
                    reserve_write_lock(conn)
                    latest = delivery_store.get_turn(conn, observed_turn_id)
                    if latest is None or latest["state"] not in delivery_store.TURN_OWNER_STATES:
                        return latest, None
                    bound = delivery_store.bind_native_start(
                        conn,
                        observed_turn_id,
                        expected_version=int(latest["version"]),
                        runtime_key=latest.get("runtime_key"),
                        runtime_turn_id=latest.get("runtime_turn_id"),
                        native_turn_id=observed_native_id,
                    )
                    if bound is None:
                        return latest, None
                    return bound, identity

            return await self._run_off_loop(_bind_observed_native)
        return turn, identity

    async def _read_named_delivery(self, delivery_id: str) -> dict[str, Any] | None:
        def read():
            with self._sqlite_engine().connect() as conn:
                return delivery_store.get_delivery(conn, delivery_id)

        return await self._run_off_loop(read)

    async def deliver(
        self,
        request: DeliveryRequest,
        *,
        context: Optional["MessageContext"] = None,
    ) -> DeliveryResult:
        """Execute the private durable P0/P1/P3 ownership state machine."""

        if is_partner_topic(request.session_id):
            return DeliveryResult(None, None, "refused", reason=TOPIC_NOT_RUNNABLE)
        if not request.session_id:
            raise ValueError("Session delivery requires a Session id")
        if request.priority not in {"p0", "p1", "p3"}:
            raise ValueError(f"unsupported delivery priority: {request.priority}")
        await self._join_session_native_start(request.session_id)
        await self._join_session_terminal(request.session_id)
        content_present = (
            request.has_content
            if request.has_content is not None
            else bool(request.content)
        )
        if not content_present and request.content == "":
            request = replace(request, content=None)
        if request.priority == "p3" and not content_present:
            delivery = await self._read_named_delivery(request.delivery_id) if request.delivery_id else None
            # submit() is a wake-up, not the producer of hidden retry provenance.
            # Neither its default user fields nor caller-supplied markers decide
            # whether an empty Delivery is an authorized continuation.
            if not (
                delivery is not None
                and delivery["session_id"] == request.session_id
                and delivery_store.is_vibey_resume_payload(delivery_store.delivery_payload(delivery))
            ):
                raise ValueError("P3 requires content")
        if request.priority == "p1" and not content_present:
            if hold := self._end_queue_holders.get(request.session_id):
                with suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(hold.released.wait(), self.END_ANSWER_SECONDS)
        backend, resolved_context = self._delivery_backend(
            request.session_id,
            context,
        )
        if request.session_id in self._resetting_conversations and request.priority != "p3":
            if content_present:
                request = replace(request, priority="p3")
            elif request.priority == "p1":
                return DeliveryResult(request.expected_delivery_id, None, "refused", reason="session_reset_busy")
        if self._managed_restart is not None and content_present:
            request = replace(request, priority="p3", admission_only=True)
        if request.priority == "p3":
            return await self._admit_p3(request, backend, resolved_context)
        if request.priority == "p1":
            return await self._admit_p1(request, backend, resolved_context)
        return await self._admit_p0(request, backend, resolved_context)

    async def _admit_p3(
        self,
        request: DeliveryRequest,
        backend: str,
        context: "MessageContext",
    ) -> DeliveryResult:
        from core.runtime_work import answer_caught_cancellation, land_step, rearm_caught_cancellation

        early_result: DeliveryResult | None = None
        turn_id: str | None = None
        delivery_turn_id: str | None = None
        start_context: MessageContext | None = None
        retry_denial: str | None = None
        delivery: dict[str, Any]
        cancelled = False
        comp_outcome = _NO_START_COMPENSATION

        async with self._session_delivery_lock(request.session_id):
            inflight_map = getattr(self, "_inflight_admissions", None)
            if inflight_map is None:
                inflight_map = {}
                self._inflight_admissions = inflight_map
            inflight = _InFlightAdmission(
                session_id=request.session_id,
                task=asyncio.current_task(),
                shutdown_fenced=bool(getattr(self, "_shutting_down", False)),
            )
            inflight_map[request.session_id] = inflight
            try:
                start_owner, activation_registry = (
                    await self._resolve_off_loop_start_owner(
                        request.session_id,
                        backend,
                    )
                )

                @track_read_op("delivery_tx")
                def _admit_p3_tx() -> tuple[
                    DeliveryResult | None,
                    dict[str, Any] | None,
                    str | None,
                    str | None,
                    bool,
                    str | None,
                    _StartCompensationOutcome,
                ]:
                    owner = start_owner
                    pre_fenced, pre_retired_generation_only = self._admission_fence_state(
                        request.session_id,
                        backend,
                        inflight,
                        activation_registry,
                        owner.identity,
                    )
                    if pre_fenced:
                        owner = replace(owner, admitted=False)
                    tx_turn_id: str | None = None
                    tx_delivery_turn_id: str | None = None
                    use_caller_context = False
                    tx_retry_denial: str | None = None
                    tx_comp = _NO_START_COMPENSATION
                    with run_update_event_transaction(self._sqlite_engine()) as conn:
                        reserve_write_lock(conn)
                        rehydrate(conn, request.session_id, ancestry=True, reserved=True)
                        status = conn.execute(
                            select(agent_sessions.c.status).where(agent_sessions.c.id == request.session_id)
                        ).scalar_one_or_none()
                        if status != "active":
                            existing = (
                                delivery_store.get_delivery(conn, request.delivery_id)
                                if request.delivery_id
                                else None
                            )
                            if existing is not None and existing["state"] in {"reserved", "queued"}:
                                self._retire_delivery_not_written(
                                    conn,
                                    request.session_id,
                                    str(existing["id"]),
                                    reason="session_archived",
                                )
                                return DeliveryResult(str(existing["id"]), None, "retired"), None, None, None, False, None, _NO_START_COMPENSATION
                            raise ValueError("Session is archived")
                        if request.reserve_when_idle is not None:
                            if (delivery_store.active_turn(conn, request.session_id) is not None
                                    or delivery_store.ordering_head(conn, request.session_id) is not None):
                                raise IdleReservationDeferred
                            tx_delivery = request.reserve_when_idle(conn)
                            if tx_delivery is None:
                                raise IdleReservationDeferred
                        else:
                            tx_delivery = self._insert_delivery(conn, request, priority="p3", state="queued")
                        if (
                            delivery_store.is_vibey_retry_payload(delivery_store.delivery_payload(tx_delivery))
                            and backend != "vibey"
                            and tx_delivery["state"] in {"queued", "reserved"}
                        ):
                            self._retire_delivery_not_written(
                                conn,
                                request.session_id,
                                str(tx_delivery["id"]),
                                reason="backend_changed",
                            )
                            tx_delivery = delivery_store.get_delivery(conn, str(tx_delivery["id"])) or tx_delivery
                            return (
                                DeliveryResult(
                                    str(tx_delivery["id"]),
                                    str(tx_delivery.get("message_id") or "") or None,
                                    "retired",
                                    reason="backend_changed",
                                ),
                                None,
                                None,
                                None,
                                False,
                                None,
                                _NO_START_COMPENSATION,
                            )
                        if tx_delivery["state"] not in {"queued", "reserved"}:
                            return (
                                DeliveryResult(
                                    str(tx_delivery["id"]),
                                    str(tx_delivery.get("message_id") or "") or None,
                                    str(tx_delivery["state"]),
                                    str(
                                        tx_delivery.get("turn_id")
                                        or tx_delivery.get("current_target_turn_id")
                                        or ""
                                    )
                                    or None,
                                ),
                                None,
                                None,
                                None,
                                False,
                                None,
                                _NO_START_COMPENSATION,
                            )
                        from core.backend_failure_retry import admission_denial

                        if reason := admission_denial(conn, tx_delivery):
                            self._retire_delivery_not_written(
                                conn, request.session_id, str(tx_delivery["id"]), reason=reason
                            )
                            tx_retry_denial = reason
                            tx_delivery = delivery_store.get_delivery(conn, str(tx_delivery["id"])) or tx_delivery
                            # Removing this reservation may unblock a newer P3 input.
                            # Keep driving the existing FIFO, never leave that input idle
                            # behind the fence that this rejection just removed.
                        if tx_delivery["state"] == "reserved" or (
                            delivery_store.failure_retry_binding(tx_delivery, unclaimed_only=True)
                            and delivery_store.failure_retry_state(tx_delivery) == "reserved"
                        ):
                            queued = delivery_store.cas_delivery(
                                conn,
                                str(tx_delivery["id"]),
                                expected_version=int(tx_delivery["version"]),
                                expected_states=(str(tx_delivery["state"]),),
                                # A held admission fence queues the input; the store
                                # preserves a person's Bot priority across fallback.
                                values={
                                    "state": "queued",
                                    **({"priority": "p3"} if tx_delivery["priority"] != "p3" else {}),
                                },
                                history_event={"kind": "queue", "reason": "p3_admission"},
                            )
                            if queued is None:
                                raise RuntimeError("P3 queue claim lost after writer reservation")
                            tx_delivery = queued
                        active = delivery_store.active_turn(conn, request.session_id)
                        while (
                            active is None
                            and self._managed_restart is None
                            and backend not in self._draining_backends
                            and not request.admission_only
                            and request.session_id not in self._resetting_conversations
                            and not getattr(self, "_shutting_down", False)
                            and not inflight.shutdown_fenced
                        ):
                            queued_payloads = delivery_store.claimable_fifo_prefix(
                                conn, request.session_id
                            )
                            segment_payloads = _collect_delivery_segment(queued_payloads)
                            segment = [
                                delivery_store.get_delivery(conn, str(row["id"]))
                                for row in segment_payloads
                            ]
                            if not segment or any(row is None for row in segment):
                                break
                            delivery_rows = [row for row in segment if row is not None]
                            tx_turn_id = delivery_store.new_turn_id()
                            claimed_batch = self._claim_start_batch(
                                conn,
                                owner=owner,
                                turn_id=tx_turn_id,
                                session_id=request.session_id,
                                backend=backend,
                                deliveries=delivery_rows,
                                dispatch_text=_segment_dispatch_text(segment_payloads),
                            )
                            if claimed_batch is None:
                                tx_turn_id = None
                                # The claim path retired rows no Agent Run can execute; this
                                # admission still deserves its turn, so re-derive and retry.
                                if not self._start_claim_retired_rows(conn, delivery_rows):
                                    if (
                                        pre_retired_generation_only
                                        and start_owner.admitted
                                        and not any(
                                            delivery_store.requires_explicit_start_retry(row)
                                            for row in delivery_rows
                                        )
                                        and delivery_store.can_start_carried_batch(
                                            conn,
                                            request.session_id,
                                            delivery_rows,
                                        )
                                    ):
                                        tx_comp = _StartCompensationOutcome(
                                            compensated=True,
                                            retired_generation_only=True,
                                        )
                                    break
                                tx_delivery = (
                                    delivery_store.get_delivery(conn, str(tx_delivery["id"])) or tx_delivery
                                )
                                if tx_delivery["state"] != "queued" and not tx_retry_denial:
                                    break
                                continue
                            for claimed in claimed_batch.get("deliveries", []):
                                if str(claimed["id"]) == str(tx_delivery["id"]):
                                    tx_delivery = claimed
                                    tx_delivery_turn_id = tx_turn_id
                                    if int(claimed.get("turn_position") or 0) == 0:
                                        use_caller_context = True
                                    break
                            break
                        # The idle checks avoid useless reservations; this guard enforces claim or rollback.
                        if request.reserve_when_idle is not None and not tx_delivery_turn_id:
                            raise IdleReservationDeferred
                    fenced_during_commit, tx_retired_generation_only = (
                        self._admission_fence_state(
                            request.session_id,
                            backend,
                            inflight,
                            activation_registry,
                            owner.identity,
                        )
                        if tx_turn_id
                        else (False, False)
                    )
                    if fenced_during_commit and tx_turn_id:
                        compensated, reloaded = self._compensate_retired_start_claim_and_reload(
                            tx_turn_id,
                            str(tx_delivery["id"]),
                        )
                        if reloaded is not None:
                            tx_delivery = reloaded
                        if compensated and not _delivery_still_claimed_for_turn(tx_delivery, tx_turn_id):
                            tx_turn_id = None
                            tx_delivery_turn_id = None
                            use_caller_context = False
                            tx_comp = _StartCompensationOutcome(
                                compensated=True,
                                retired_generation_only=tx_retired_generation_only,
                            )
                        else:
                            use_caller_context = False
                            tx_comp = _StartCompensationOutcome(
                                failed=True,
                                retired_generation_only=tx_retired_generation_only,
                            )
                    return (
                        None,
                        tx_delivery,
                        tx_turn_id,
                        tx_delivery_turn_id,
                        use_caller_context,
                        tx_retry_denial,
                        tx_comp,
                    )

                step, cancelled = await land_step(self._run_off_loop(_admit_p3_tx))
                if cancelled and (step.cancelled() or step.exception() is not None):
                    answer_caught_cancellation(step)
                (
                    early_result,
                    committed_delivery,
                    turn_id,
                    delivery_turn_id,
                    use_caller_context,
                    retry_denial,
                    comp_outcome,
                ) = step.result()
                if turn_id and not comp_outcome.failed:
                    fenced_after_step, step_retired_generation_only = self._admission_fence_state(
                        request.session_id,
                        backend,
                        inflight,
                        activation_registry,
                        start_owner.identity,
                    )
                    if fenced_after_step:
                        comp_step, comp_cancelled = await land_step(
                            self._run_off_loop(
                                partial(
                                    self._compensate_retired_start_claim_and_reload,
                                    turn_id,
                                    str(committed_delivery["id"]) if committed_delivery is not None else None,
                                )
                            )
                        )
                        cancelled = cancelled or comp_cancelled
                        if cancelled and (comp_step.cancelled() or comp_step.exception() is not None):
                            answer_caught_cancellation(comp_step)
                        compensated, reloaded = comp_step.result()
                        if reloaded is not None:
                            committed_delivery = reloaded
                        if compensated and not _delivery_still_claimed_for_turn(committed_delivery, turn_id):
                            turn_id = None
                            delivery_turn_id = None
                            use_caller_context = False
                            comp_outcome = _StartCompensationOutcome(
                                compensated=True,
                                retired_generation_only=step_retired_generation_only,
                            )
                        else:
                            use_caller_context = False
                            comp_outcome = _StartCompensationOutcome(
                                failed=True,
                                retired_generation_only=step_retired_generation_only,
                            )
                if use_caller_context:
                    start_context = context
            finally:
                if inflight_map.get(request.session_id) is inflight:
                    inflight_map.pop(request.session_id, None)
                inflight.done.set()

        if backend in self._draining_backends:
            self._deferred_restart_sessions.setdefault(backend, set()).add(
                request.session_id
            )
        if early_result is not None:
            if cancelled:
                rearm_caught_cancellation()
            return early_result
        assert committed_delivery is not None
        delivery = committed_delivery
        if comp_outcome.failed:
            if cancelled:
                rearm_caught_cancellation()
                return DeliveryResult(
                    str(delivery["id"]),
                    str(delivery.get("message_id") or "") or None,
                    str(delivery["state"]),
                    delivery_turn_id,
                    reason=retry_denial,
                )
            if comp_outcome.retired_generation_only and await self._recover_uncompensated_retired_generation_start(
                request.session_id,
                backend,
                inflight,
            ):
                live_result = await self._reload_committed_delivery_result_off_loop(
                    str(delivery["id"]),
                    attempted_turn_id=turn_id if not retry_denial else None,
                    reason=retry_denial,
                )
                if live_result is not None:
                    return live_result
            return DeliveryResult(
                str(delivery["id"]),
                str(delivery.get("message_id") or "") or None,
                str(delivery["state"]),
                delivery_turn_id,
                reason=retry_denial,
            )
        if comp_outcome.compensated:
            if (
                not cancelled
                and comp_outcome.retired_generation_only
                and not request.admission_only
            ):
                wake_outcome = await self._wake_retired_generation_delivery_off_loop(
                    request.session_id,
                    backend,
                    shutdown_fenced=inflight.shutdown_fenced,
                )
                live_result = await self._reload_committed_delivery_result_off_loop(
                    str(delivery["id"]),
                    reason=retry_denial,
                )
                if live_result is not None:
                    if live_result.state in ENQUEUED_SUBMISSION_STATES:
                        self._publish_queue_update(room_of(delivery))
                        return replace(live_result, queue_update_published=True)
                    return live_result
                if wake_outcome.turn_id and str(delivery["id"]) in wake_outcome.claimed_delivery_ids:
                    return DeliveryResult(
                        str(delivery["id"]),
                        str(delivery.get("message_id") or "") or None,
                        str(delivery["state"]) if retry_denial else "claimed",
                        None if retry_denial else wake_outcome.turn_id,
                        reason=retry_denial,
                    )
            self._publish_queue_update(room_of(delivery))
            if cancelled:
                rearm_caught_cancellation()
            return DeliveryResult(
                str(delivery["id"]),
                str(delivery.get("message_id") or "") or None,
                str(delivery["state"]),
                delivery_turn_id,
                reason=retry_denial,
                queue_update_published=True,
            )
        if cancelled:
            rearm_caught_cancellation()
        if turn_id:
            await self._start_persisted_turn(turn_id, context=start_context)
            live_result = self._reload_committed_delivery_result_best_effort(
                str(delivery["id"]),
                attempted_turn_id=turn_id if not retry_denial else None,
                reason=retry_denial,
            )
            if live_result is not None:
                return live_result
            return DeliveryResult(
                str(delivery["id"]),
                str(delivery.get("message_id") or "") or None,
                str(delivery["state"]),
                delivery_turn_id,
                reason=retry_denial,
            )
        return DeliveryResult(
            str(delivery["id"]),
            str(delivery.get("message_id") or "") or None,
            str(delivery["state"]),
            delivery_turn_id,
            reason=retry_denial,
        )

    def _wake_next_input(self, delivery_id: str) -> None:
        if event := self._input_waiters.pop(delivery_id, None):
            event.set()

    async def _wait_for_input(self, previous: str, deadline: float) -> None:
        # A withdrawal, another process or a failed wake may give us no signal.
        # Poll the one predecessor, not the Session queue, outside both locks.
        def still_waiting() -> bool:
            with self._sqlite_engine().connect() as conn:
                row = delivery_store.get_delivery(conn, previous)
                return bool(row and delivery_store.holds_partner_input(row, conn=conn))

        event = self._input_waiters.setdefault(previous, asyncio.Event())
        while not event.is_set() and time.monotonic() < deadline:
            if not await self._run_off_loop(still_waiting):
                break
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(event.wait(), min(0.1, deadline - time.monotonic()))

    async def _admit_p1(
        self,
        request: DeliveryRequest,
        backend: str,
        context: "MessageContext",
    ) -> DeliveryResult:
        deadline = time.monotonic() + self.INPUT_ORDER_SECONDS
        try:
            if backend == 'vibey' and request.content is not None:
                await self._resume_unread_steers(request.session_id, incoming=request, deadline=deadline)
            while True:
                result = await self._claim_p1(request, backend, context, deadline)
                if isinstance(result, DeliveryResult):
                    return result
                await self._wait_for_input(result, deadline)
                # The previous native Turn may have ended or reset while we waited.
                await self._join_session_native_start(request.session_id)
                await self._join_session_terminal(request.session_id)
                backend, context = self._delivery_backend(request.session_id, context)
                if request.session_id in self._resetting_conversations:
                    return await self._admit_p3(replace(request, priority="p3"), backend, context)
        finally:
            if request.delivery_id:
                self._wake_next_input(request.delivery_id)

    async def _claim_p1(
        self, request: DeliveryRequest, backend: str, context: "MessageContext", deadline: float,
    ) -> DeliveryResult | str:
        """Claim this input or return the earlier Delivery id to wait for."""
        if request.content is None:
            if request.delivery_id is not None:
                # Acceptance drops dispatch_text. Redelivering a named input is
                # a receipt lookup, not the separate empty-P1 Send now command.
                existing = await self._read_named_delivery(request.delivery_id)
                if existing is None or existing["session_id"] != request.session_id:
                    raise ValueError("Delivery does not belong to the target Session")
                return DeliveryResult(
                    request.delivery_id, existing.get("message_id"), existing["state"],
                    existing.get("turn_id") or existing.get("current_target_turn_id"),
                )
            return await self._promote_fifo_head(
                request.session_id,
                backend,
                context,
                expected_delivery_id=request.expected_delivery_id,
            )

        from core.runtime_work import answer_caught_cancellation, land_step, rearm_caught_cancellation

        early_result: DeliveryResult | None = None
        attempt_id: str | None = None
        native_id: str | None = None
        turn_id: str | None = None
        steer_backend = backend
        delivery: dict[str, Any]
        cancelled = False
        comp_outcome = _NO_START_COMPENSATION

        async with self._session_delivery_lock(request.session_id):
            inflight_map = getattr(self, "_inflight_admissions", None)
            if inflight_map is None:
                inflight_map = {}
                self._inflight_admissions = inflight_map
            inflight = _InFlightAdmission(
                session_id=request.session_id,
                task=asyncio.current_task(),
                shutdown_fenced=bool(getattr(self, "_shutting_down", False)),
            )
            inflight_map[request.session_id] = inflight
            try:
                observed, identity = await self._observe_active_delivery_turn_async(request.session_id)
                observed_id = str((observed or {}).get("id") or "") or None
                start_owner, activation_registry = (
                    await self._resolve_off_loop_start_owner(
                        request.session_id,
                        backend,
                    )
                )
                if (
                    request.session_id in self._resetting_conversations
                    or backend in self._draining_backends
                    or getattr(self, "_shutting_down", False)
                    or inflight.shutdown_fenced
                ):
                    start_owner = replace(start_owner, admitted=False)

                @track_read_op("delivery_tx")
                def _admit_p1_tx() -> str | tuple[
                    DeliveryResult | None,
                    dict[str, Any] | None,
                    str | None,
                    str | None,
                    str | None,
                    str,
                    _StartCompensationOutcome,
                ]:
                    owner = start_owner
                    pre_fenced, pre_retired_generation_only = self._admission_fence_state(
                        request.session_id,
                        backend,
                        inflight,
                        activation_registry,
                        owner.identity,
                    )
                    if pre_fenced:
                        owner = replace(owner, admitted=False)
                    tx_attempt_id: str | None = None
                    tx_native_id: str | None = None
                    tx_turn_id: str | None = None
                    tx_steer_backend = backend
                    claimed_new_turn = False
                    tx_comp = _NO_START_COMPENSATION
                    with run_update_event_transaction(self._sqlite_engine()) as conn:
                        reserve_write_lock(conn)
                        rehydrate(conn, request.session_id, ancestry=True, reserved=True)
                        status = conn.execute(
                            select(agent_sessions.c.status).where(agent_sessions.c.id == request.session_id)
                        ).scalar_one_or_none()
                        if status != "active":
                            existing = (
                                delivery_store.get_delivery(conn, request.delivery_id)
                                if request.delivery_id
                                else None
                            )
                            if existing is not None and existing["state"] == "reserved":
                                self._retire_delivery_not_written(
                                    conn,
                                    request.session_id,
                                    str(existing["id"]),
                                    reason="session_archived",
                                )
                                return (
                                    DeliveryResult(str(existing["id"]), None, "retired"),
                                    None,
                                    None,
                                    None,
                                    None,
                                    tx_steer_backend,
                                    _NO_START_COMPENSATION,
                                )
                            raise ValueError("Session is archived")
                        current = delivery_store.active_turn(conn, request.session_id)
                        tx_delivery = self._insert_delivery(
                            conn,
                            request,
                            priority="p1",
                            state="reserved",
                        )
                        if tx_delivery["state"] != "reserved":
                            return (
                                DeliveryResult(
                                    str(tx_delivery["id"]),
                                    str(tx_delivery.get("message_id") or "") or None,
                                    str(tx_delivery["state"]),
                                    str(tx_delivery.get("current_target_turn_id") or "") or None,
                                ),
                                None,
                                None,
                                None,
                                None,
                                tx_steer_backend,
                                _NO_START_COMPENSATION,
                            )
                        same_active = bool(
                            current is not None
                            and observed_id
                            and str(current["id"]) == observed_id
                            and current["state"] == "active"
                            and identity is not None
                            and identity[0] == observed_id
                        )
                        if self._managed_restart is not None:
                            tx_delivery = delivery_store.cas_delivery(
                                conn, str(tx_delivery["id"]), expected_version=int(tx_delivery["version"]),
                                expected_states=("reserved",), values={"priority": "p3", "state": "queued"},
                                history_event={"kind": "queue", "reason": "managed_restart"},
                            ) or tx_delivery
                        elif current is not None and _answers_elsewhere(conn, tx_delivery, current):
                            waits = delivery_store.cas_delivery(
                                conn,
                                str(tx_delivery["id"]),
                                expected_version=int(tx_delivery["version"]),
                                expected_states=("reserved",),
                                values={"priority": "p3", "state": "queued"},
                                history_event={"kind": "admission", "turn_id": str(current["id"]), "outcome": "waits_for_next_turn"},
                            )
                            if waits is None:
                                raise RuntimeError("Topic input lost after writer reservation")
                            tx_delivery = waits
                        elif time.monotonic() < deadline and (previous := delivery_store.earlier_partner_input(
                            conn, tx_delivery, observed_id if same_active else None,
                        )):
                            return previous
                        elif same_active:
                            tx_attempt_id = delivery_store.new_attempt_id()
                            inflight.steer_attempt_id = tx_attempt_id
                            tx_native_id = str(identity[1])
                            tx_turn_id = observed_id
                            tx_steer_backend = str(current["backend"])
                            claimed = delivery_store.open_steer_attempt(
                                conn,
                                str(tx_delivery["id"]),
                                expected_version=int(tx_delivery["version"]),
                                turn_id=tx_turn_id,
                                attempt_id=tx_attempt_id,
                                expected_native_turn_id=tx_native_id,
                            )
                            if claimed is None:
                                raise RuntimeError("P1 steer claim lost after writer reservation")
                            tx_delivery = claimed
                        elif current is None:
                            tx_turn_id = delivery_store.new_turn_id()
                            if observed_id:
                                tx_delivery = delivery_store.cas_delivery(
                                    conn,
                                    str(tx_delivery["id"]),
                                    expected_version=int(tx_delivery["version"]),
                                    expected_states=("reserved",),
                                    values={},
                                    history_event={
                                        "kind": "admission",
                                        "turn_id": observed_id,
                                        "outcome": "observed_turn_settled_before_claim",
                                    },
                                ) or tx_delivery
                            claimed_batch = self._claim_start_batch(
                                conn,
                                owner=owner,
                                turn_id=tx_turn_id,
                                session_id=request.session_id,
                                backend=backend,
                                deliveries=[tx_delivery],
                                dispatch_text=str(tx_delivery.get("dispatch_text") or ""),
                            )
                            if claimed_batch is None:
                                tx_delivery = delivery_store.get_delivery(conn, str(tx_delivery["id"])) or tx_delivery
                                if self._managed_restart is not None and tx_delivery["state"] == "reserved":
                                    tx_delivery = delivery_store.cas_delivery(
                                        conn, str(tx_delivery["id"]), expected_version=int(tx_delivery["version"]),
                                        expected_states=("reserved",), values={"priority": "p3", "state": "queued"},
                                        history_event={"kind": "queue", "reason": "managed_restart"},
                                    ) or tx_delivery
                                tx_turn_id = None
                                if (
                                    pre_retired_generation_only
                                    and start_owner.admitted
                                    and tx_delivery.get("state") == "queued"
                                    and not delivery_store.requires_explicit_start_retry(tx_delivery)
                                    and delivery_store.can_start_carried_batch(
                                        conn,
                                        request.session_id,
                                        [tx_delivery],
                                    )
                                ):
                                    tx_comp = _StartCompensationOutcome(
                                        compensated=True,
                                        retired_generation_only=True,
                                    )
                            else:
                                tx_delivery = claimed_batch["deliveries"][0]
                                claimed_new_turn = True
                        elif observed_id and str(current["id"]) == observed_id:
                            tx_attempt_id = delivery_store.new_attempt_id()
                            pending_rows = delivery_store.open_pending_steer_batch(
                                conn,
                                deliveries=[tx_delivery],
                                turn_id=str(current["id"]),
                                attempt_id=tx_attempt_id,
                            )
                            tx_delivery = pending_rows[0]
                            tx_turn_id = str(current["id"])
                        else:
                            claimed = delivery_store.cas_delivery(
                                conn,
                                str(tx_delivery["id"]),
                                expected_version=int(tx_delivery["version"]),
                                expected_states=("reserved",),
                                values={"priority": "p3", "state": "queued"},
                                history_event={
                                    "kind": "steer",
                                    "turn_id": observed_id,
                                    "outcome": "target_changed_before_claim",
                                    "current_turn_id": str(current["id"]),
                                },
                            )
                            if claimed is None:
                                raise RuntimeError("P1 stale-target fallback claim lost")
                            tx_delivery = claimed

                    fenced_p1_start, tx_retired_generation_only = (
                        self._admission_fence_state(
                            request.session_id,
                            backend,
                            inflight,
                            activation_registry,
                            owner.identity,
                        )
                        if claimed_new_turn and tx_turn_id
                        else (False, False)
                    )
                    if fenced_p1_start and tx_turn_id:
                        compensated, reloaded = self._compensate_retired_start_claim_and_reload(
                            tx_turn_id,
                            str(tx_delivery["id"]),
                        )
                        if reloaded is not None:
                            tx_delivery = reloaded
                        if compensated and not _delivery_still_claimed_for_turn(tx_delivery, tx_turn_id):
                            tx_turn_id = None
                            tx_comp = _StartCompensationOutcome(
                                compensated=True,
                                retired_generation_only=tx_retired_generation_only,
                            )
                        else:
                            tx_comp = _StartCompensationOutcome(
                                failed=True,
                                retired_generation_only=tx_retired_generation_only,
                            )
                    return (
                        None,
                        tx_delivery,
                        tx_turn_id,
                        tx_attempt_id,
                        tx_native_id,
                        tx_steer_backend,
                        tx_comp,
                    )

                step, cancelled = await land_step(self._run_off_loop(_admit_p1_tx))
                if cancelled and (step.cancelled() or step.exception() is not None):
                    answer_caught_cancellation(step)
                if isinstance(step.result(), str):
                    if cancelled:
                        answer_caught_cancellation(step)
                    return step.result()
                (
                    early_result,
                    committed_delivery,
                    turn_id,
                    attempt_id,
                    native_id,
                    steer_backend,
                    comp_outcome,
                ) = step.result()
                if (
                    committed_delivery is not None
                    and committed_delivery.get("state") == "claimed"
                    and turn_id
                    and not comp_outcome.failed
                ):
                    fenced_after_step, step_retired_generation_only = self._admission_fence_state(
                        request.session_id,
                        backend,
                        inflight,
                        activation_registry,
                        start_owner.identity,
                    )
                    if fenced_after_step:
                        comp_step, comp_cancelled = await land_step(
                            self._run_off_loop(
                                partial(
                                    self._compensate_retired_start_claim_and_reload,
                                    turn_id,
                                    str(committed_delivery["id"]),
                                )
                            )
                        )
                        cancelled = cancelled or comp_cancelled
                        if cancelled and (comp_step.cancelled() or comp_step.exception() is not None):
                            answer_caught_cancellation(comp_step)
                        compensated, reloaded = comp_step.result()
                        if reloaded is not None:
                            committed_delivery = reloaded
                        if compensated and not _delivery_still_claimed_for_turn(committed_delivery, turn_id):
                            turn_id = None
                            comp_outcome = _StartCompensationOutcome(
                                compensated=True,
                                retired_generation_only=step_retired_generation_only,
                            )
                        else:
                            comp_outcome = _StartCompensationOutcome(
                                failed=True,
                                retired_generation_only=step_retired_generation_only,
                            )
            finally:
                if inflight_map.get(request.session_id) is inflight:
                    inflight_map.pop(request.session_id, None)
                inflight.done.set()

        if backend in self._draining_backends:
            self._deferred_restart_sessions.setdefault(backend, set()).add(
                request.session_id
            )

        if early_result is not None:
            if cancelled:
                rearm_caught_cancellation()
            return early_result
        assert committed_delivery is not None
        delivery = committed_delivery
        if comp_outcome.failed:
            if cancelled:
                rearm_caught_cancellation()
                return DeliveryResult(
                    str(delivery["id"]),
                    str(delivery.get("message_id") or "") or None,
                    str(delivery["state"]),
                    turn_id,
                )
            if comp_outcome.retired_generation_only and await self._recover_uncompensated_retired_generation_start(
                request.session_id,
                backend,
                inflight,
            ):
                live_result = await self._reload_committed_delivery_result_off_loop(
                    str(delivery["id"]),
                    attempted_turn_id=turn_id,
                )
                if live_result is not None:
                    return live_result
            return DeliveryResult(
                str(delivery["id"]),
                str(delivery.get("message_id") or "") or None,
                str(delivery["state"]),
                turn_id,
            )
        if comp_outcome.compensated:
            if not cancelled and comp_outcome.retired_generation_only:
                wake_outcome = await self._wake_retired_generation_delivery_off_loop(
                    request.session_id,
                    backend,
                    shutdown_fenced=inflight.shutdown_fenced,
                )
                live_result = await self._reload_committed_delivery_result_off_loop(
                    str(delivery["id"]),
                )
                if live_result is not None:
                    if live_result.state in ENQUEUED_SUBMISSION_STATES:
                        self._publish_queue_update(room_of(delivery))
                        return replace(live_result, queue_update_published=True)
                    return live_result
                if wake_outcome.turn_id and str(delivery["id"]) in wake_outcome.claimed_delivery_ids:
                    return DeliveryResult(
                        str(delivery["id"]),
                        str(delivery.get("message_id") or "") or None,
                        "claimed",
                        wake_outcome.turn_id,
                    )
            self._publish_queue_update(room_of(delivery))
            if cancelled:
                rearm_caught_cancellation()
            return DeliveryResult(
                str(delivery["id"]),
                str(delivery.get("message_id") or "") or None,
                str(delivery["state"]),
                turn_id,
                queue_update_published=True,
            )
        if cancelled:
            rearm_caught_cancellation()
        if delivery["state"] == "claimed" and turn_id:
            await self._start_persisted_turn(turn_id, context=context)
            live_result = await self._reload_committed_delivery_result_off_loop(
                str(delivery["id"]),
                attempted_turn_id=turn_id,
            )
            if live_result is not None:
                return live_result
            return DeliveryResult(
                str(delivery["id"]),
                str(delivery.get("message_id") or "") or None,
                str(delivery["state"]),
                turn_id,
            )
        elif delivery["state"] == "steering" and turn_id and attempt_id and native_id:
            return await self._dispatch_steer_batch(
                steer_backend,
                [delivery],
                logical_turn_id=turn_id,
                native_turn_id=native_id,
                attempt_id=attempt_id,
                context=context,
            )
        return DeliveryResult(str(delivery["id"]), None, str(delivery["state"]), turn_id)

    async def _promote_fifo_head(
        self,
        session_id: str,
        backend: str,
        context: "MessageContext",
        *,
        expected_delivery_id: str | None = None,
        unread_turn: str | None = None,
    ) -> DeliveryResult:
        from core.runtime_work import answer_caught_cancellation, land_step, rearm_caught_cancellation

        early_result: DeliveryResult | None = None
        delivery_id = ""
        turn_id: str | None = None
        attempt_id: str | None = None
        native_id: str | None = None
        steer_backend = backend
        claimed_rows: list[dict[str, Any]] = []
        cancelled = False
        comp_outcome = _NO_START_COMPENSATION

        async with self._session_delivery_lock(session_id):
            inflight_map = getattr(self, "_inflight_admissions", None)
            if inflight_map is None:
                inflight_map = {}
                self._inflight_admissions = inflight_map
            inflight = _InFlightAdmission(
                session_id=session_id,
                task=asyncio.current_task(),
                shutdown_fenced=bool(getattr(self, "_shutting_down", False)),
            )
            inflight_map[session_id] = inflight
            try:
                def _read_observed_head() -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
                    with self._sqlite_engine().connect() as conn:
                        head = delivery_store.ordering_head(conn, session_id, automatic=bool(unread_turn))
                        segment_payloads = _collect_delivery_segment(
                            delivery_store.claimable_fifo_prefix(conn, session_id, automatic=bool(unread_turn))
                        )
                    return head, segment_payloads

                observed_head, observed_segment_payloads = await self._run_off_loop(_read_observed_head)
                if observed_head is None:
                    return DeliveryResult(None, None, "empty")
                observed_owner_id = str(observed_head["id"])
                if expected_delivery_id and observed_owner_id != expected_delivery_id:
                    return DeliveryResult(
                        expected_delivery_id,
                        None,
                        "refused",
                        reason="stale_head",
                    )
                if observed_head["state"] != "queued":
                    return DeliveryResult(
                        observed_owner_id,
                        None,
                        "refused",
                        reason="ordering_fence",
                    )
                observed_turn, identity = await self._observe_active_delivery_turn_async(session_id)
                observed_turn_id = str((observed_turn or {}).get("id") or "") or None
                observed_segment_ids = [str(row["id"]) for row in observed_segment_payloads]
                if not observed_segment_ids or observed_segment_ids[0] != observed_owner_id:
                    return DeliveryResult(observed_owner_id, None, "refused", reason="stale_head")
                delivery_id = observed_owner_id
                dispatch_text = _segment_dispatch_text(observed_segment_payloads)
                start_owner, activation_registry = await self._resolve_off_loop_start_owner(
                    session_id,
                    backend,
                )
                if (
                    session_id in self._resetting_conversations
                    or backend in self._draining_backends
                    or getattr(self, "_shutting_down", False)
                    or inflight.shutdown_fenced
                ):
                    start_owner = replace(start_owner, admitted=False)

                @track_read_op("delivery_tx")
                def _promote_fifo_head_tx() -> tuple[
                    DeliveryResult | None,
                    list[dict[str, Any]],
                    str | None,
                    str | None,
                    str | None,
                    str,
                    bool,
                    _StartCompensationOutcome,
                ]:
                    owner = start_owner
                    pre_fenced, pre_retired_generation_only = self._admission_fence_state(
                        session_id,
                        backend,
                        inflight,
                        activation_registry,
                        owner.identity,
                    )
                    if pre_fenced:
                        owner = replace(owner, admitted=False)
                    tx_turn_id: str | None = None
                    tx_attempt_id: str | None = None
                    tx_native_id: str | None = None
                    tx_steer_backend = backend
                    tx_claimed_rows: list[dict[str, Any]] = []
                    claimed_new_turn = False
                    with run_update_event_transaction(self._sqlite_engine()) as conn:
                        reserve_write_lock(conn)
                        if self._managed_restart is not None:
                            return (DeliveryResult(delivery_id, None, "queued"), [], None, None, None,
                                    backend, False, _NO_START_COMPENSATION)
                        status = conn.execute(
                            select(agent_sessions.c.status).where(agent_sessions.c.id == session_id)
                        ).scalar_one_or_none()
                        if status != "active":
                            return (
                                DeliveryResult(observed_owner_id, None, "refused", reason="session_archived"),
                                [],
                                None,
                                None,
                                None,
                                tx_steer_backend,
                                False,
                                _NO_START_COMPENSATION,
                            )
                        current_head = delivery_store.ordering_head(conn, session_id, automatic=bool(unread_turn))
                        if (
                            current_head is None
                            or str(current_head["id"]) != observed_owner_id
                            or (
                                expected_delivery_id
                                and str(current_head["id"]) != expected_delivery_id
                            )
                        ):
                            return (
                                DeliveryResult(
                                    delivery_id,
                                    None,
                                    "refused",
                                    reason="stale_head",
                                ),
                                [],
                                None,
                                None,
                                None,
                                tx_steer_backend,
                                False,
                                _NO_START_COMPENSATION,
                            )
                        if current_head["state"] != "queued":
                            return (
                                DeliveryResult(delivery_id, None, "refused", reason="ordering_fence"),
                                [],
                                None,
                                None,
                                None,
                                tx_steer_backend,
                                False,
                                _NO_START_COMPENSATION,
                            )
                        current_segment_payloads = _collect_delivery_segment(
                            delivery_store.claimable_fifo_prefix(conn, session_id, automatic=bool(unread_turn))
                        )
                        if [str(row["id"]) for row in current_segment_payloads[: len(observed_segment_ids)]] != observed_segment_ids:
                            return (
                                DeliveryResult(delivery_id, None, "refused", reason="stale_head"),
                                [],
                                None,
                                None,
                                None,
                                tx_steer_backend,
                                False,
                                _NO_START_COMPENSATION,
                            )
                        segment = [
                            delivery_store.get_delivery(conn, candidate_id)
                            for candidate_id in observed_segment_ids
                        ]
                        if any(row is None or row["state"] != "queued" for row in segment):
                            return (
                                DeliveryResult(delivery_id, None, "refused", reason="stale_head"),
                                [],
                                None,
                                None,
                                None,
                                tx_steer_backend,
                                False,
                                _NO_START_COMPENSATION,
                            )
                        delivery_rows = [row for row in segment if row is not None]
                        current_turn = delivery_store.active_turn(conn, session_id)
                        if unread_turn and (
                            not current_turn or current_turn['id'] != unread_turn or current_turn['state'] != 'active'
                            or current_head['priority'] != 'p1' or not (delivery_store.turn_carry(current_head) or {}).get('unread')
                            or delivery_store.pending_control_for_turn(conn, unread_turn) or session_id in self._end_queue_holders
                        ):
                            return (DeliveryResult(delivery_id, None, 'refused', reason='stale_turn'), [], None, None, None,
                                    backend, False, _NO_START_COMPENSATION)
                        if current_turn is None:
                            tx_turn_id = delivery_store.new_turn_id()
                            claimed = self._claim_start_batch(
                                conn,
                                owner=owner,
                                turn_id=tx_turn_id,
                                session_id=session_id,
                                backend=backend,
                                deliveries=delivery_rows,
                                dispatch_text=dispatch_text,
                                explicit_retry=True,
                            )
                            if claimed is None:
                                tx_turn_id = None
                                # The claim path retired rows no Agent Run can execute, so the
                                # promoted segment no longer exists as the caller observed it.
                                if self._start_claim_retired_rows(conn, delivery_rows):
                                    return (
                                        DeliveryResult(
                                            delivery_id,
                                            None,
                                            "refused",
                                            reason="stale_head",
                                        ),
                                        [],
                                        None,
                                        None,
                                        None,
                                        tx_steer_backend,
                                        False,
                                        _NO_START_COMPENSATION,
                                    )
                                if (
                                    pre_retired_generation_only
                                    and start_owner.admitted
                                    and delivery_store.can_start_carried_batch(
                                        conn,
                                        session_id,
                                        delivery_rows,
                                    )
                                ):
                                    reloaded_head = delivery_store.get_delivery(conn, delivery_id)
                                    if (
                                        reloaded_head is not None
                                        and reloaded_head.get("state") == "queued"
                                        and not delivery_store.requires_explicit_start_retry(reloaded_head)
                                    ):
                                        return (
                                            DeliveryResult(delivery_id, None, "refused", reason="claim_lost"),
                                            [],
                                            None,
                                            None,
                                            None,
                                            tx_steer_backend,
                                            False,
                                            _StartCompensationOutcome(
                                                compensated=True,
                                                retired_generation_only=True,
                                                reloaded_head_version=int(reloaded_head["version"]),
                                            ),
                                        )
                            else:
                                tx_claimed_rows = claimed["deliveries"]
                                claimed_new_turn = True
                        elif _answers_elsewhere(conn, delivery_rows[0], current_turn):
                            return (
                                DeliveryResult(delivery_id, None, "refused", reason="ordering_fence"),
                                [],
                                None,
                                None,
                                None,
                                tx_steer_backend,
                                False,
                                _NO_START_COMPENSATION,
                            )
                        elif (
                            observed_turn_id
                            and str(current_turn["id"]) == observed_turn_id
                            and current_turn["state"] == "active"
                            and identity is not None
                            and identity[0] == observed_turn_id
                        ):
                            tx_turn_id = observed_turn_id
                            tx_attempt_id = delivery_store.new_attempt_id()
                            inflight.steer_attempt_id = tx_attempt_id
                            tx_native_id = str(identity[1])
                            tx_steer_backend = str(current_turn["backend"])
                            tx_claimed_rows = delivery_store.open_steer_attempt_batch(
                                conn,
                                deliveries=delivery_rows,
                                turn_id=tx_turn_id,
                                attempt_id=tx_attempt_id,
                                expected_native_turn_id=tx_native_id,
                            )
                        elif observed_turn_id and str(current_turn["id"]) == observed_turn_id:
                            tx_turn_id = str(current_turn["id"])
                            tx_attempt_id = delivery_store.new_attempt_id()
                            tx_claimed_rows = delivery_store.open_pending_steer_batch(
                                conn,
                                deliveries=delivery_rows,
                                turn_id=tx_turn_id,
                                attempt_id=tx_attempt_id,
                            )
                        else:
                            return (
                                DeliveryResult(
                                    delivery_id,
                                    None,
                                    "refused",
                                    reason="stale_turn",
                                ),
                                [],
                                None,
                                None,
                                None,
                                tx_steer_backend,
                                False,
                                _NO_START_COMPENSATION,
                            )
                        if not tx_claimed_rows:
                            return (
                                DeliveryResult(delivery_id, None, "refused", reason="claim_lost"),
                                [],
                                None,
                                None,
                                None,
                                tx_steer_backend,
                                False,
                                _NO_START_COMPENSATION,
                            )
                    fenced_promote_start, tx_retired_generation_only = (
                        self._admission_fence_state(
                            session_id,
                            backend,
                            inflight,
                            activation_registry,
                            owner.identity,
                        )
                        if claimed_new_turn and tx_turn_id
                        else (False, False)
                    )
                    if fenced_promote_start and tx_turn_id:
                        compensated, reloaded = self._compensate_retired_start_claim_and_reload(
                            tx_turn_id,
                            delivery_id,
                        )
                        leader_after = reloaded if reloaded is not None else tx_claimed_rows[0]
                        if compensated and not _delivery_still_claimed_for_turn(leader_after, tx_turn_id):
                            return (
                                DeliveryResult(delivery_id, None, "refused", reason="claim_lost"),
                                [],
                                None,
                                None,
                                None,
                                tx_steer_backend,
                                False,
                                _StartCompensationOutcome(
                                    compensated=True,
                                    retired_generation_only=tx_retired_generation_only,
                                    reloaded_head_version=(
                                        int(reloaded["version"])
                                        if reloaded is not None and reloaded.get("version") is not None
                                        else None
                                    ),
                                ),
                            )
                        if reloaded is not None:
                            tx_claimed_rows = [reloaded, *tx_claimed_rows[1:]]
                        return (
                            None,
                            tx_claimed_rows,
                            tx_turn_id,
                            tx_attempt_id,
                            tx_native_id,
                            tx_steer_backend,
                            claimed_new_turn,
                            _StartCompensationOutcome(
                                failed=True,
                                retired_generation_only=tx_retired_generation_only,
                            ),
                        )
                    return (
                        None,
                        tx_claimed_rows,
                        tx_turn_id,
                        tx_attempt_id,
                        tx_native_id,
                        tx_steer_backend,
                        claimed_new_turn,
                        _NO_START_COMPENSATION,
                    )

                step, cancelled = await land_step(self._run_off_loop(_promote_fifo_head_tx))
                if cancelled and (step.cancelled() or step.exception() is not None):
                    answer_caught_cancellation(step)
                (
                    early_result,
                    claimed_rows,
                    turn_id,
                    attempt_id,
                    native_id,
                    steer_backend,
                    claimed_new_turn,
                    comp_outcome,
                ) = step.result()
                if (
                    early_result is None
                    and claimed_new_turn
                    and turn_id
                    and not comp_outcome.failed
                ):
                    fenced_after_step, step_retired_generation_only = self._admission_fence_state(
                        session_id,
                        backend,
                        inflight,
                        activation_registry,
                        start_owner.identity,
                    )
                    if fenced_after_step:
                        comp_step, comp_cancelled = await land_step(
                            self._run_off_loop(
                                partial(
                                    self._compensate_retired_start_claim_and_reload,
                                    turn_id,
                                    delivery_id,
                                )
                            )
                        )
                        cancelled = cancelled or comp_cancelled
                        if cancelled and (comp_step.cancelled() or comp_step.exception() is not None):
                            answer_caught_cancellation(comp_step)
                        compensated, reloaded = comp_step.result()
                        leader_after = reloaded if reloaded is not None else (claimed_rows[0] if claimed_rows else None)
                        if compensated and not _delivery_still_claimed_for_turn(leader_after, turn_id):
                            turn_id = None
                            claimed_rows = []
                            comp_outcome = _StartCompensationOutcome(
                                compensated=True,
                                retired_generation_only=step_retired_generation_only,
                                reloaded_head_version=(
                                    int(reloaded["version"])
                                    if reloaded is not None and reloaded.get("version") is not None
                                    else None
                                ),
                            )
                            early_result = DeliveryResult(delivery_id, None, "refused", reason="claim_lost")
                        else:
                            if reloaded is not None and claimed_rows:
                                claimed_rows = [reloaded, *claimed_rows[1:]]
                            comp_outcome = _StartCompensationOutcome(
                                failed=True,
                                retired_generation_only=step_retired_generation_only,
                            )
            finally:
                if inflight_map.get(session_id) is inflight:
                    inflight_map.pop(session_id, None)
                inflight.done.set()

        if backend in self._draining_backends:
            self._deferred_restart_sessions.setdefault(backend, set()).add(session_id)

        if comp_outcome.failed:
            leader = claimed_rows[0]
            if cancelled:
                rearm_caught_cancellation()
                return DeliveryResult(
                    delivery_id,
                    str(leader.get("message_id") or "") or None,
                    str(leader["state"]),
                    turn_id,
                )
            if comp_outcome.retired_generation_only and await self._recover_uncompensated_retired_generation_start(
                session_id,
                backend,
                inflight,
            ):
                live_result = await self._reload_committed_delivery_result_off_loop(
                    delivery_id,
                    attempted_turn_id=turn_id,
                )
                if live_result is not None:
                    return live_result
            return DeliveryResult(
                delivery_id,
                str(leader.get("message_id") or "") or None,
                str(leader["state"]),
                turn_id,
            )
        if comp_outcome.compensated:
            if (
                not cancelled
                and comp_outcome.retired_generation_only
                and comp_outcome.reloaded_head_version is not None
            ):
                wake_outcome = await self._wake_retired_generation_delivery_off_loop(
                    session_id,
                    backend,
                    shutdown_fenced=inflight.shutdown_fenced,
                    expected_head_id=delivery_id,
                    expected_head_version=comp_outcome.reloaded_head_version,
                )
                live_result = await self._reload_committed_delivery_result_off_loop(
                    delivery_id,
                )
                if live_result is not None and live_result.state != "queued":
                    return live_result
                if (
                    live_result is None
                    and wake_outcome.turn_id
                    and delivery_id in wake_outcome.claimed_delivery_ids
                ):
                    return DeliveryResult(delivery_id, None, "claimed", wake_outcome.turn_id)
            self._publish_queue_update(room_of(observed_head))
            if cancelled:
                rearm_caught_cancellation()
            assert early_result is not None
            return DeliveryResult(
                early_result.delivery_id,
                early_result.message_id,
                early_result.state,
                early_result.turn_id,
                reason=early_result.reason,
                queue_update_published=True,
            )

        if early_result is not None:
            if cancelled:
                rearm_caught_cancellation()
            return early_result
        if cancelled:
            rearm_caught_cancellation()
        leader = claimed_rows[0]
        if leader["state"] == "claimed" and turn_id:
            await self._start_persisted_turn(turn_id)
            live_result = self._reload_committed_delivery_result_best_effort(
                delivery_id,
                attempted_turn_id=turn_id,
            )
            if live_result is not None:
                return live_result
            return DeliveryResult(
                delivery_id,
                str(leader.get("message_id") or "") or None,
                str(leader["state"]),
                turn_id,
            )
        elif leader["state"] == "steering" and turn_id and attempt_id and native_id:
            return await self._dispatch_steer_batch(
                steer_backend,
                claimed_rows,
                logical_turn_id=turn_id,
                native_turn_id=native_id,
                attempt_id=attempt_id,
                context=context,
            )
        return DeliveryResult(delivery_id, None, str(leader["state"]), turn_id)

    async def _finish_steer(
        self,
        delivery_id: str,
        receipt: Any,
        *,
        context: Optional["MessageContext"],
        expected_attempt_id: Optional[str] = None,
        retire_delivery_ids: set[str] | None = None,
        handed_at: str | None = None,
    ) -> DeliveryResult:
        from core.runtime_work import land_step, rearm_caught_cancellation

        outcome = getattr(receipt, "outcome", SteerOutcome.UNKNOWN)
        outcome_value = str(getattr(outcome, "value", outcome))
        body = {
            "reason": getattr(receipt, "reason", None),
            "details": dict(getattr(receipt, "details", {}) or {}),
        }
        should_drain = False
        materialized = False
        carried_late = False
        saved: dict[str, Any] | None = None
        accepted_run_ids: list[str] = []
        terminal_target: dict[str, Any] | None = None
        target_turn_id = ""
        session_id = ""
        observed = None
        caught_cancel = False
        browser = getattr(self, "browser_channel", None)
        accepted_delivery_ids: tuple[str, ...] = ()

        @track_read_op("delivery_tx")
        def _persist_steer_receipt() -> tuple[
            DeliveryResult | None,
            bool,
            bool,
            bool,
            dict[str, Any] | None,
            list[str],
            dict[str, Any] | None,
            str,
            str,
        ]:
            nonlocal accepted_delivery_ids, session_id
            tx_should_drain = False
            tx_materialized = False
            tx_carried_late = False
            tx_saved: dict[str, Any] | None = None
            tx_accepted_run_ids: list[str] = []
            tx_terminal_target: dict[str, Any] | None = None
            tx_target_turn_id = ""
            tx_session_id = ""
            with run_update_event_transaction(self._sqlite_engine()) as conn:
                reserve_write_lock(conn)
                delivery = delivery_store.get_delivery(conn, delivery_id)
                if delivery is None:
                    return (
                        DeliveryResult(
                            delivery_id,
                            None,
                            "reconciling_steer",
                            reason="missing_delivery",
                        ),
                        False,
                        False,
                        False,
                        None,
                        [],
                        None,
                        "",
                        "",
                    )
                tx_target_turn_id = str(delivery.get("current_target_turn_id") or "")
                tx_session_id = str(delivery["session_id"])
                session_id = tx_session_id
                attempt_id = str(delivery.get("current_attempt_id") or "")
                if expected_attempt_id is not None and attempt_id != expected_attempt_id:
                    # A receipt for an attempt this Delivery no longer has (settled, or
                    # superseded by a newer attempt) changes nothing.
                    return (
                        DeliveryResult(
                            delivery_id,
                            None,
                            str(delivery.get("state") or "reconciling_steer"),
                            tx_target_turn_id or None,
                            "receipt_cas_lost",
                        ),
                        False,
                        False,
                        False,
                        None,
                        [],
                        None,
                        tx_target_turn_id,
                        tx_session_id,
                    )
                attempt_rows = (
                    delivery_store.attempt_deliveries(conn, attempt_id)
                    if attempt_id
                    else [delivery]
                )
                if outcome_value == SteerOutcome.ACCEPTED.value:
                    tx_accepted_run_ids = list(
                        dict.fromkeys(
                            run_id
                            for row in attempt_rows
                            for run_id in delivery_store.agent_run_ids_for_delivery(conn, row)
                        )
                    )
                    accepted_rows = delivery_store.materialize_steer_acceptance(
                        conn,
                        leader_delivery_id=delivery_id,
                        expected_attempt_id=attempt_id,
                        turn_id=tx_target_turn_id,
                        evidence={"kind": "steer_receipt", "receipt": body},
                        handed_at=handed_at,
                    )
                    if not accepted_rows:
                        return (
                            DeliveryResult(
                                delivery_id,
                                None,
                                "reconciling_steer",
                                tx_target_turn_id or None,
                                "receipt_cas_lost",
                            ),
                            False,
                            False,
                            False,
                            None,
                            [],
                            None,
                            tx_target_turn_id,
                            tx_session_id,
                        )
                    tx_carried_late = self._flush_late_carry_notices(conn, tx_session_id)
                    tx_saved = accepted_rows[0]
                    tx_materialized = True
                    if browser is not None:
                        accepted_delivery_ids = tuple(str(row["id"]) for row in accepted_rows)
                    target_turn = delivery_store.get_turn(conn, tx_target_turn_id)
                    # A receipt that lands after its Turn ended, with or without Runs:
                    # it may have queued a carry or cleared the queue's fence (#4010).
                    if target_turn is not None and target_turn["state"] == "terminal":
                        tx_terminal_target = target_turn
                if outcome_value == SteerOutcome.UNKNOWN.value:
                    unknown_rows = delivery_store.mark_attempt_receipt_batch(
                        conn,
                        leader_delivery_id=delivery_id,
                        outcome="unknown",
                        receipt=body,
                    )
                    tx_saved = unknown_rows[0] if unknown_rows else None
                    if not unknown_rows or not all(unknown_rows):
                        return (
                            DeliveryResult(
                                delivery_id,
                                None,
                                "reconciling_steer",
                                tx_target_turn_id or None,
                                "receipt_cas_lost",
                            ),
                            False,
                            False,
                            False,
                            None,
                            [],
                            None,
                            tx_target_turn_id,
                            tx_session_id,
                        )
                elif not tx_materialized:
                    # A negative receipt is fenced like the ACCEPTED and UNKNOWN branches:
                    # it settles only a current attempt whose Deliveries are still steering
                    # or reconciling. A late or duplicate one for an attempt already settled
                    # would otherwise move a Delivery a newer Turn has since claimed.
                    if not attempt_id or not attempt_rows or any(
                        row["state"] not in {"steering", "reconciling_steer"}
                        or row.get("current_receipt_outcome") == "accepted"
                        for row in attempt_rows
                    ):
                        return (
                            DeliveryResult(
                                delivery_id,
                                None,
                                str(delivery.get("state") or "reconciling_steer"),
                                tx_target_turn_id or None,
                                "receipt_cas_lost",
                            ),
                            False,
                            False,
                            False,
                            None,
                            [],
                            None,
                            tx_target_turn_id,
                            tx_session_id,
                        )
                    session_status = conn.execute(
                        select(agent_sessions.c.status).where(
                            agent_sessions.c.id == str(delivery["session_id"])
                        )
                    ).scalar_one_or_none()
                    next_state = "queued" if session_status == "active" else "retired"
                    fallback_rows = [
                        self._record_definitive_delivery_attempt(
                            conn,
                            str(row["id"]),
                            expected_version=int(row["version"]),
                            expected_states=(str(row["state"]),),
                            outcome=outcome_value,
                            next_state="retired" if str(row["id"]) in (retire_delivery_ids or ()) else next_state,
                            next_priority="p3",
                            receipt=body,
                        )
                        for row in attempt_rows
                    ]
                    if not fallback_rows or not all(fallback_rows):
                        return (
                            DeliveryResult(
                                delivery_id,
                                None,
                                "reconciling_steer",
                                tx_target_turn_id or None,
                                "fallback_cas_lost",
                            ),
                            False,
                            False,
                            False,
                            None,
                            [],
                            None,
                            tx_target_turn_id,
                            tx_session_id,
                        )
                    tx_saved = fallback_rows[0]
                    tx_should_drain = any(row is not None and row["state"] == "queued" for row in fallback_rows)
            return (
                None,
                tx_should_drain,
                tx_materialized,
                tx_carried_late,
                tx_saved,
                tx_accepted_run_ids,
                tx_terminal_target,
                tx_target_turn_id,
                tx_session_id,
            )

        @track_read_op("delivery_tx")
        def _persist_steer_recovery_fence() -> None:
            with self._sqlite_engine().begin() as conn:
                reserve_write_lock(conn)
                persisted_outcome = (
                    "accepted"
                    if outcome_value == SteerOutcome.ACCEPTED.value
                    else "unknown"
                )
                if expected_attempt_id is not None:
                    current = delivery_store.get_delivery(conn, delivery_id)
                    if not current or current.get("current_attempt_id") != expected_attempt_id:
                        return
                persisted_rows = delivery_store.mark_attempt_receipt_batch(
                    conn,
                    leader_delivery_id=delivery_id,
                    outcome=persisted_outcome,
                    receipt=(
                        body
                        if persisted_outcome == "accepted"
                        else {"reason": "receipt_persistence_lost"}
                    ),
                )
                if not persisted_rows:
                    raise RuntimeError("steer receipt batch is no longer recoverable")

        try:
            with self._sqlite_engine().connect() as conn:
                observed = delivery_store.get_delivery(conn, delivery_id)
            if observed is not None:
                session_id = str(observed.get("session_id") or "")
            pending = self._pending_terminals.get(str((observed or {}).get("current_target_turn_id") or ""))
            if pending is not None and pending.result is None and outcome_value == SteerOutcome.ACCEPTED.value:
                attempt_id = str((observed or {}).get("current_attempt_id") or "")
                if attempt_id and (expected_attempt_id is None or expected_attempt_id == attempt_id):
                    # Retain proof before yielding. If this join expires, B writes
                    # the accepted recovery fence in its eventual transaction;
                    # recovery need not ask an ended native Turn to remember it.
                    pending.accepted_steers.setdefault((delivery_id, attempt_id), body)
                step, cancelled = await land_step(self._ensure_terminal_completion(pending))
                step.result()
                if cancelled:
                    # The receipt used to commit before this caller's next await.
                    rearm_caught_cancellation()
                if self._pending_terminals.get(pending.turn_id) is pending:
                    return DeliveryResult(delivery_id, None, "reconciling_steer", reason="terminal_commit_pending")
            step, cancelled = await land_step(self._run_off_loop(_persist_steer_receipt))
            caught_cancel = caught_cancel or cancelled
            (
                early_result,
                should_drain,
                materialized,
                carried_late,
                saved,
                accepted_run_ids,
                terminal_target,
                target_turn_id,
                committed_session_id,
            ) = step.result()
            if committed_session_id:
                session_id = committed_session_id
            if early_result is not None:
                if caught_cancel:
                    rearm_caught_cancellation()
                return early_result
        except Exception:
            logger.exception("failed to persist steering receipt for delivery=%s", delivery_id)
            try:
                fence_step, fence_cancelled = await land_step(
                    self._run_off_loop(_persist_steer_recovery_fence)
                )
                caught_cancel = caught_cancel or fence_cancelled
                fence_step.result()
            except Exception:
                logger.exception(
                    "failed to persist steer receipt recovery fence for delivery=%s",
                    delivery_id,
                )
            if session_id:
                self._publish_queue_update(room_of(observed) if observed else session_id)
            if caught_cancel:
                rearm_caught_cancellation()
            return DeliveryResult(
                delivery_id,
                None,
                "reconciling_steer",
                reason="receipt_persistence_lost",
            )

        if materialized:
            dispatcher = getattr(self.controller, 'message_dispatcher', None)
            getattr(dispatcher, '_topic_privacy', {}).pop(target_turn_id, None)
            self._attach_accepted_agent_runs(
                session_id=session_id,
                turn_id=target_turn_id,
                run_ids=accepted_run_ids,
                context=context,
            )
            if terminal_target is not None and accepted_run_ids:
                self._settle_agent_run_ids_from_terminal_turn(accepted_run_ids, terminal_target)
                # The source's snapshot cannot settle a late receipt transferred
                # to a quota successor which has itself already ended.
                ending = delivery_store._json_object(terminal_target.get("terminal_evidence_json")).get("ending")
                if isinstance(ending, dict) and ending.get("quota_delivery_id"):
                    with self._sqlite_engine().connect() as conn:
                        successors = delivery_store.terminal_successors(conn, accepted_run_ids, target_turn_id)
                    for successor, ids in successors:
                        self._settle_agent_run_ids_from_terminal_turn(ids, successor)
            published = self._publish_materialized_delivery(delivery_id, *(saved or {}).get('_successors', ()))
            if (
                (carried_late or terminal_target is not None)
                and getattr(self.controller, "shutdown_requested", False) is not True
                and str((terminal_target or {}).get("backend") or "") not in self._draining_backends
            ):
                # The Turn and its queue drain are over. A receipt landing now may have
                # queued a carry, or cleared the fence that held later inputs: resume the
                # queue rather than leave it for the next input. A shutdown keeps it for
                # startup recovery (#4010 review).
                asyncio.create_task(
                    self._resume_post_terminal(session_id), name=f"late-receipt-resume:{session_id}",
                )
            # Finish the committed receipt's bookkeeping before awaiting anything: a cancel here must not leave the queue lying.
            if published is not None:
                await asyncio.shield(published)
            if (browser is not None and terminal_target is None
                    and self.browser_receiving_turn_live(session_id, target_turn_id)):
                await self._run_browser_hook(
                    browser.resume_reply, session_id, target_turn_id, role="steer",
                    delivery_ids=accepted_delivery_ids,
                )
            if caught_cancel:
                rearm_caught_cancellation()
            return DeliveryResult(
                delivery_id,
                str((saved or {}).get("message_id") or delivery_id),
                "accepted",
                target_turn_id or None,
                admission="steered",
            )
        if saved is not None:
            # Publish only after the receipt transaction commits, including
            # recovery refusal: otherwise a viewer stays stuck in confirming.
            self._publish_queue_update(room_of(observed) if observed else session_id)
        if caught_cancel:
            rearm_caught_cancellation()
        if should_drain:
            await self.drain_delivery_queue(session_id)
            committed = self._committed_delivery_result(delivery_id)
            return replace(committed, reason=body["reason"]) if committed.state == "queued" else committed
        return DeliveryResult(
            delivery_id,
            None,
            str((saved or {}).get("state") or "reconciling_steer"),
            str((saved or {}).get("current_target_turn_id") or "") or None,
        )

    def _supersede_replacement(self, conn: Connection, current: dict[str, Any]) -> dict[str, Any] | None:
        successor = delivery_store.get_turn(conn, current["control_successor_turn_id"])
        delivery = delivery_store.get_delivery(conn, current["control_successor_delivery_id"])
        if not successor or successor["state"] != "waiting" or not delivery or delivery["state"] != "interrupt_waiting":
            return None
        terminalized = self._write_terminal_snapshot(
            conn, successor["id"], outcome="not_written", settled_by="explicit_stop",
            evidence_kind="replacement_superseded_by_stop",
        )
        preserve = delivery_store.person_input(conn, delivery)
        released = self._record_definitive_delivery_attempt(
            conn, delivery["id"], expected_version=delivery["version"], expected_states=("interrupt_waiting",),
            outcome="not_written", next_state="queued" if preserve else "retired",
            next_priority="p1" if preserve else None, user_canceled=not preserve,
            receipt={"kind": "replacement_superseded_by_stop"},
        )
        if not terminalized.get("changed") or released is None:
            raise RuntimeError("replacement supersession lost")
        superseded = delivery_store.cas_turn(
            conn, current["id"], expected_version=current["version"], expected_states=(current["state"],),
            values={"control_mode": "stop_only", "control_successor_delivery_id": None,
                    "control_successor_turn_id": None},
        )
        if superseded is None:
            raise RuntimeError("replacement control supersession lost")
        return superseded

    def _interrupt_owned(self, turn: dict[str, Any]) -> bool:
        # A deferred recovery wake owns the claim even before it can write
        # 'interrupting'. Dispatch retains ownership through a late receipt.
        tid = turn["id"]
        wake = self._control_writers.get(("interrupt", f"{tid}:{turn['control_attempt_id']}"))
        return (tid in self._dispatching_interrupts or tid in self._signaling_stops
                or (turn["control_state"] != "pending" and wake is not None and not wake.done()))

    def _may_retry_interrupt(self, turn: dict[str, Any], target: _EarlyStop | None) -> bool:
        # After restart an orphaned 'interrupting' proves no outcome. As for
        # an unknown receipt, only the same live owner can receive a retry.
        return (turn["state"] == "active" and turn["control_state"] in ("reconciling", "interrupting")
                and turn["control_receipt_outcome"] not in ("accepted", "not_active")
                and turn["session_id"] not in self._end_queue_holders
                and not (target and target.joined) and not self._interrupt_owned(turn))

    @staticmethod
    def _control_in_progress(turn: dict[str, Any]) -> bool:
        return turn.get("control_state") in {"pending", "interrupting", "waiting_terminal", "reconciling"}

    @staticmethod
    def _claim_p0_control(
        conn: Connection, current: dict[str, Any], *, should_interrupt: bool, person_stop: bool,
        delivery_id: str | None = None, successor_id: str | None = None,
    ) -> dict[str, Any]:
        claimed = delivery_store.cas_turn(
            conn, current["id"], expected_version=int(current["version"]), expected_states=(str(current["state"]),),
            values={
                "control_state": "interrupting" if should_interrupt else "pending",
                "control_mode": "replace" if delivery_id else "stop_only",
                "control_attempt_id": delivery_store.new_attempt_id(),
                "control_expected_native_turn_id": current.get("native_turn_id"),
                "control_receipt_outcome": None,
                "control_receipt_json": '{"origin":"person_stop"}' if person_stop and delivery_id is None else "{}",
                "control_successor_delivery_id": delivery_id,
                "control_successor_turn_id": successor_id,
            },
        )
        if claimed is None:
            raise RuntimeError("P0 control-slot claim lost")
        return claimed

    async def _admit_p0(
        self,
        request: DeliveryRequest,
        backend: str,
        context: "MessageContext",
    ) -> DeliveryResult:
        def restore():
            with self._sqlite_engine().begin() as conn:
                rehydrate(conn, request.session_id, ancestry=True)

        while True:
            result = await self._try_admit_p0(request, backend, context)
            if result is not None:
                return result
            # Release the start owner and writer before yielding. Decode, replay,
            # commit and collection all run on the worker, then recheck every
            # admission fence under a fresh reservation (including ancestry).
            await self._run_off_loop(restore)

    async def _try_admit_p0(
        self,
        request: DeliveryRequest,
        backend: str,
        context: "MessageContext",
    ) -> DeliveryResult | None:
        await self._join_session_delivery_admission(request.session_id)
        if self._managed_restart is not None and request.content is not None:
            return await self._admit_p3(replace(request, priority="p3", admission_only=True), backend, context)
        if self.end_lost_its_hold(request.session_id):
            return DeliveryResult(None, None, "refused", reason="stop_failed")
        delivery_id: str | None = None
        successor_id: str | None = None
        early_stop_unknown = request.stop_target.unknown_reason if request.stop_target else None
        interrupt_target_id: str | None = None
        should_interrupt = False
        should_cancel_prewrite = False
        joined = False
        with self._runtime_start_owner(
            request.session_id,
            backend,
        ) as start_owner, run_update_event_transaction(self._sqlite_engine()) as conn:
            if request.person_stop and request.stop_target and (
                early_stop_unknown or request.stop_target.joined or request.stop_target.turn_id in self._unwritten_acceptances
            ):
                # The probe has already waited for SQLite. Never block the
                # controller for another busy_timeout to join an acceptance.
                if not _try_reserve_write_lock(conn):
                    if request.stop_target.turn_id in self._unwritten_acceptances:
                        with suppress(Exception):
                            owner = delivery_store.active_turn(conn, request.session_id)
                            if (owner and owner["id"] == request.stop_target.turn_id and owner["control_mode"] != "replace"
                                    and not owner["control_successor_turn_id"] and not owner["control_successor_delivery_id"]):
                                return DeliveryResult(None, None, "waiting_terminal", owner["id"])
                    return DeliveryResult(None, None, "reconciling", request.stop_target.turn_id, "stop_error")
            else:
                reserve_write_lock(conn)
            if live_for_writer(conn, request.session_id, ancestry=True):
                return None
            session_status = conn.execute(
                select(agent_sessions.c.status).where(
                    agent_sessions.c.id == request.session_id
                )
            ).scalar_one_or_none()
            current = delivery_store.active_turn(conn, request.session_id)
            cancel_run_id = str(
                request.cancel_agent_run_id or ""
            ).strip()
            if request.content is not None and session_status != "active":
                existing = (
                    delivery_store.get_delivery(conn, request.delivery_id)
                    if request.delivery_id
                    else None
                )
                if existing is not None and existing["state"] == "reserved":
                    self._retire_delivery_not_written(
                        conn,
                        request.session_id,
                        str(existing["id"]),
                        reason="session_archived",
                    )
                    return DeliveryResult(str(existing["id"]), None, "retired")
                raise ValueError("Session is archived")
            current_id = str((current or {}).get("id") or "") or None
            if current is None:
                if request.content is None:
                    if cancel_run_id:
                        cancellation = apply_live_agent_run_cancellation_in_connection(
                            conn,
                            cancel_run_id,
                            session_id=request.session_id,
                            detach=True,
                            suppress_callback=request.suppress_agent_run_callback,
                            stopped_by=request.cancel_agent_run_by,
                        )
                        return DeliveryResult(
                            None,
                            None,
                            (
                                "run_detached"
                                if cancellation == "run_detached"
                                else "settled"
                            ),
                            reason=cancellation,
                        )
                    return DeliveryResult(None, None, "settled", reason="not_active")
                delivery = self._insert_delivery(
                    conn,
                    request,
                    priority="p0",
                    state="reserved",
                )
                delivery_id = str(delivery["id"])
                successor_id = delivery_store.new_turn_id()
                claimed = self._claim_start_batch(
                    conn,
                    owner=start_owner,
                    turn_id=successor_id,
                    session_id=request.session_id,
                    backend=backend,
                    deliveries=[delivery],
                    dispatch_text=str(delivery.get("dispatch_text") or ""),
                )
                if claimed is None:
                    successor_id = None
            else:
                interrupt_target_id = current_id
                delivery = None
                expected_turn_id = str(request.expected_turn_id or "").strip()
                if (
                    request.content is None
                    and expected_turn_id
                    and not cancel_run_id
                    and not (request.stop_target.matches(current) if request.stop_target else current_id == expected_turn_id)
                ):
                    return DeliveryResult(
                        None,
                        None,
                        "settled",
                        current_id,
                        "target_turn_changed",
                    )
                if request.content is None and cancel_run_id:
                    stops_turn, reason = delivery_store.agent_run_input_reached_turn(
                        conn,
                        run_id=cancel_run_id,
                        turn_id=str(current_id or ""),
                    )
                    replacement_terminalized = False
                    if stops_turn and current.get("control_state") in {
                        "pending",
                        "interrupting",
                        "reconciling",
                    }:
                        # A Stop without a receipt may still be refused. Record
                        # nothing so a refused Stop cannot leave this Run
                        # marked canceled while its backend keeps running.
                        return DeliveryResult(
                            None,
                            None,
                            "reconciling",
                            current_id,
                            "joined_unconfirmed_interrupt",
                        )
                    if not stops_turn:
                        replacement_terminalized = (
                            self._terminalize_detached_run_replacement(
                                conn,
                                run_id=cancel_run_id,
                                session_id=request.session_id,
                                current=current,
                            )
                        )
                    cancellation = apply_live_agent_run_cancellation_in_connection(
                        conn,
                        cancel_run_id,
                        session_id=request.session_id,
                        detach=not stops_turn,
                        suppress_callback=request.suppress_agent_run_callback,
                        stopped_by=request.cancel_agent_run_by,
                    )
                    if replacement_terminalized and cancellation != "run_detached":
                        raise RuntimeError(
                            "replacement Run terminalized without cancellation ownership"
                        )
                    if not stops_turn:
                        return DeliveryResult(
                            None,
                            None,
                            (
                                "run_detached"
                                if cancellation == "run_detached"
                                else "settled"
                            ),
                            current_id,
                            reason if cancellation == "run_detached" else cancellation,
                        )
                    if cancellation != "cancel_requested":
                        return DeliveryResult(
                            None,
                            None,
                            "settled",
                            current_id,
                            cancellation,
                        )
                early = self._early_stops.get(current_id)
                control_in_progress = (early is not None and not request.person_stop) or self._control_in_progress(current)
                if request.content is not None:
                    delivery = self._insert_delivery(
                        conn,
                        request,
                        priority="p0",
                        state="reserved",
                    )
                    delivery_id = str(delivery["id"])
                    if delivery["state"] != "reserved":
                        return DeliveryResult(
                            delivery_id,
                            str(delivery.get("message_id") or "") or None,
                            str(delivery["state"]),
                            str(delivery.get("current_target_turn_id") or "") or None,
                        )
                if (request.person_stop and request.stop_target and request.stop_target.joined and early is None
                        and current["control_state"] not in {"pending", "interrupting", "waiting_terminal"}):
                    return DeliveryResult(None, None, "reconciling", current_id, "joined_unconfirmed_interrupt")
                if control_in_progress:
                    joined = True
                    if request.content is None and current.get("control_mode") == "replace":
                        updated = self._supersede_replacement(conn, current)
                        if updated is None:
                            return DeliveryResult(None, None, "refused", current_id, "replacement_supersede_lost")
                        current = updated
                    if request.person_stop and (
                        self._may_retry_interrupt(current, request.stop_target)
                        or (current["control_state"] in {"pending", "reconciling", "interrupting"}
                            and (early_stop_unknown or early is not None) and not self._interrupt_owned(current))
                    ):
                        # A fresh signal belongs to this person, not an earlier
                        # failed replacement. A joined receipt keeps its origin.
                        values = {"control_state": "interrupting"}
                        if current_id not in self._unwritten_acceptances and (
                            (early is None and not early_stop_unknown)
                            or (early is not None and request.stop_target is early and current["control_state"] != "pending")
                        ):
                            values["control_receipt_json"] = '{"origin":"person_stop"}'
                        if not delivery_store.cas_turn(
                            conn, current_id, expected_version=current["version"], expected_states=(current["state"],),
                            values=values,
                        ):
                            raise RuntimeError("pending interrupt claim lost")
                        attempt_id = current["control_attempt_id"]
                        joined, should_interrupt = False, True
                    if delivery is not None:
                        # Only the control-slot winner may replace the active Turn.
                        # A content loser remains one FIFO submission and never calls Stop.
                        queued = delivery_store.cas_delivery(
                            conn,
                            delivery_id,
                            expected_version=int(delivery["version"]),
                            expected_states=("reserved",),
                            values={"priority": "p3", "state": "queued"},
                            history_event={
                                "kind": "interrupt_join",
                                "target_turn_id": current_id,
                                "outcome": "coalesced_to_queue",
                            },
                        )
                        if queued is None:
                            raise RuntimeError("concurrent P0 loser queue claim lost")
                else:
                    if delivery_id is not None:
                        successor_id = delivery_store.new_turn_id()
                        delivery_store.insert_turn(
                            conn,
                            turn_id=successor_id,
                            session_id=request.session_id,
                            initial_delivery_id=delivery_id,
                            state="waiting",
                            backend=backend,
                        )
                        claimed_delivery = delivery_store.cas_delivery(
                            conn,
                            delivery_id,
                            expected_version=int(delivery["version"]),
                            expected_states=("reserved",),
                            values={
                                "priority": "p0",
                                "state": "interrupt_waiting",
                                "turn_id": successor_id,
                                "turn_role": "initial",
                                "turn_position": 0,
                            },
                            history_event={
                                "kind": "interrupt_join",
                                "target_turn_id": current_id,
                                "successor_turn_id": successor_id,
                                "outcome": "control_slot_claimed",
                            },
                        )
                        if claimed_delivery is None:
                            raise RuntimeError("P0 successor reservation claim lost")
                    should_interrupt = bool(current["state"] == "active" or early or early_stop_unknown)
                    claimed_control = self._claim_p0_control(
                        conn, current, should_interrupt=should_interrupt, person_stop=request.person_stop,
                        delivery_id=delivery_id, successor_id=successor_id,
                    )
                    attempt_id = claimed_control["control_attempt_id"]
                    projected = self.in_flight.get(request.session_id)
                    should_cancel_prewrite = bool(
                        (current["state"] == "starting" or (
                            current["backend"] in delivery_store.NATIVE_RESTART_BACKENDS and delivery_store.restart_receipt(current)
                            and not current["native_turn_id"]
                        ))
                        and projected is not None
                        and projected.logical_turn_id == current_id
                        and not projected.task.done()
                        and backend_dispatch_attempted(projected.context) is False
                    )
                    if should_cancel_prewrite:
                        claimed_control = delivery_store.cas_turn(
                            conn,
                            current_id,
                            expected_version=int(claimed_control["version"]),
                            expected_states=(current["state"],),
                            values={"control_state": "interrupting"},
                        )
                        if claimed_control is None:
                            raise RuntimeError("pre-write P0 control claim lost")

        if current is None and successor_id:
            await self._start_persisted_turn(successor_id, context=context)
            return self._committed_delivery_result(
                str(delivery_id),
                attempted_turn_id=successor_id,
            )
        if current is None and delivery_id:
            return self._committed_delivery_result(delivery_id)
        if joined:
            # Use the receipt at the join, not a later read that might see a different Turn.
            unconfirmed = (request.person_stop and delivery_id is None and early is None
                           and current["control_receipt_outcome"] != "accepted")
            return DeliveryResult(
                delivery_id,
                None,
                "queued" if delivery_id else "interrupt_waiting",
                interrupt_target_id,
                "joined_unconfirmed_interrupt" if unconfirmed else "joined_existing_interrupt",
                joined_attempt_id=current["control_attempt_id"] if unconfirmed and current["control_state"] in (
                    "pending", "interrupting") else None,
            )
        if should_cancel_prewrite:
            canceled = await self._cancel_prewrite_durable_turn(
                request.session_id,
                interrupt_target_id,
                person_stop=bool(delivery_store.person_stop_origin(claimed_control)),
            )
            if delivery_id is not None:
                return self._committed_delivery_result(
                    delivery_id,
                    attempted_turn_id=successor_id,
                    reason=canceled.get("reason"),
                )
            return DeliveryResult(
                delivery_id,
                None,
                str(canceled.get("state") or "reconciling"),
                interrupt_target_id,
                canceled.get("reason"),
            )
        if not should_interrupt:
            return DeliveryResult(
                delivery_id,
                None,
                "interrupt_waiting",
                interrupt_target_id,
            )
        interrupted = await self._interrupt_durable_turn(
            request.session_id,
            interrupt_target_id,
            conversation_reset=request.conversation_reset,
            person_stop=request.person_stop,
            unknown=early_stop_unknown,
            attempt_id=attempt_id,
            recovery=request.recovering_reservation,
        )
        return DeliveryResult(
            delivery_id,
            None,
            str(interrupted.get("state") or "reconciling"),
            interrupt_target_id,
            interrupted.get("reason"),
        )

    async def _cancel_prewrite_durable_turn(
        self,
        session_id: str,
        logical_turn_id: str | None,
        *,
        person_stop: bool,
    ) -> dict[str, Any]:
        """Cancel a live Turn that has definitive evidence of no native write."""

        projected = self.in_flight.get(session_id)
        if (
            projected is None
            or not logical_turn_id
            or projected.logical_turn_id != logical_turn_id
            or projected.task.done()
            or backend_dispatch_attempted(projected.context) is not False
        ):
            return {"state": "reconciling", "reason": "prewrite_owner_changed"}

        self._close_turn_computer_use_admission(projected)
        projected.cancel_settled_by = SETTLED_BY_STOPPED
        mark_prewrite_user_stop(projected.context, person=person_stop)
        projected.task.cancel()
        await asyncio.gather(projected.task, return_exceptions=True)

        await self._join_pending_native_start(logical_turn_id)
        await self._join_terminal_cleanup(logical_turn_id)
        with self._sqlite_engine().connect() as conn:
            turn = delivery_store.get_turn(conn, logical_turn_id)
            initial_delivery_ids = {
                str(row["id"])
                for row in delivery_store.initial_deliveries_for_turn(
                    conn,
                    logical_turn_id,
                )
                if row["state"] == "claimed"
            }
        if turn is None:
            return {"state": "reconciling", "reason": "turn_missing"}
        if turn["state"] == "terminal":
            return {
                "state": "settled",
                "reason": (
                    "prewrite_canceled"
                    if turn.get("settled_by") == SETTLED_BY_STOPPED
                    else "already_terminal"
                ),
            }

        terminal = await self._terminalize_durable_turn_async(
            logical_turn_id,
            "canceled" if turn["state"] == "active" else "not_written",
            settled_by=SETTLED_BY_STOPPED,
            evidence_kind="user_stop_before_native_write",
            evidence={"reason": "prewrite_canceled"},
            retire_unwritten_delivery_ids=initial_delivery_ids,
            retire_unwritten_attempt_outcome="canceled",
        )
        if not terminal.get("changed"):
            return {"state": "reconciling", "reason": "prewrite_terminal_cas_lost"}

        successor_turn_id = str(terminal.get("successor_turn_id") or "")
        if successor_turn_id:
            await self._start_persisted_turn(successor_turn_id)
            return {"state": "claimed", "reason": "prewrite_canceled"}
        return {"state": "settled", "reason": "prewrite_canceled"}

    def _interrupt_target(
        self, session_id: str, logical_turn_id: str | None,
    ) -> tuple[Turn | None, MessageContext | None, str]:
        turn = self.in_flight.get(session_id)
        runtime_turn = turn
        if (
            turn is None
            or not logical_turn_id
            or turn.logical_turn_id != logical_turn_id
            or turn.task.done()
        ):
            runtime_turn = None
        stop_context = runtime_turn.context if runtime_turn is not None else None
        unavailable_reason = "runtime_owner_unavailable"
        if stop_context is None and logical_turn_id:
            with self._sqlite_engine().connect() as conn:
                durable_turn = delivery_store.get_turn(conn, logical_turn_id)
                active_turn = delivery_store.active_turn(conn, session_id)
            exact_owner = bool(
                durable_turn is not None
                and active_turn is not None
                and str(active_turn["id"]) == logical_turn_id
                and durable_turn["state"] == "active"
                and str(durable_turn.get("native_turn_id") or "").strip()
            )
            identity = (
                self._active_identity(
                    str(durable_turn["backend"]),
                    session_id,
                    logical_turn_id,
                )
                if exact_owner
                else None
            )
            if identity == (
                logical_turn_id,
                str((durable_turn or {}).get("native_turn_id") or "").strip(),
            ):
                try:
                    stop_context = self._delivery_context(session_id)
                except Exception:
                    logger.exception(
                        "failed to rebuild restored interrupt context for Session=%s",
                        session_id,
                    )
                    unavailable_reason = "runtime_context_unavailable"
                else:
                    if stop_context.platform_specific is None:
                        stop_context.platform_specific = {}
                    stop_context.platform_specific["turn_token"] = logical_turn_id
                    runtime = (str(durable_turn.get("runtime_key") or ""), str(durable_turn.get("runtime_turn_id") or ""))
                    # A Turn that outlived its Avibe still names that one's runtime turn. Stamped with it, the Stop's own
                    # ending would be dropped here as a superseded one, and the Turn would never end.
                    owns = getattr(getattr(self.controller, "agent_service", None), "runtime_turn_is_current", None)
                    if not callable(owns) or owns(*runtime):
                        stop_context.platform_specific.update(
                            agent_runtime_turn_key=runtime[0], agent_runtime_turn_token=runtime[1],
                        )
        return runtime_turn, stop_context, unavailable_reason

    async def _signal_interrupt(
        self, session_id: str, runtime_turn: Turn | None, stop_context: MessageContext, *, caller_answers: bool = True,
        person_turn_id: str | None = None,
    ) -> tuple[bool, bool]:
        if stop_context.platform_specific is None:
            stop_context.platform_specific = {}
        stop_context.platform_specific["suppress_stop_no_active_notice"] = True
        stop_context.platform_specific["report_interrupt_failure"] = not caller_answers
        if person_turn_id in self._unknown_interrupts and session_id not in self._end_queue_holders:
            stop_context.platform_specific["retry_interrupt_turn"] = person_turn_id
        stop_context.platform_specific.pop("stop_failure_reason", None)
        stop_context.platform_specific.pop("stop_runtime_exited", None)
        if runtime_turn is not None:
            self._close_turn_computer_use_admission(runtime_turn)
            runtime_turn.cancel_settled_by = SETTLED_BY_STOPPED
            if runtime_turn.logical_turn_id in self._startup_gated_turns:
                # Runner is paused behind the startup dispatch gate and has not
                # entered any backend yet; cancelling the task settles the Stop cleanly.
                runtime_turn.task.cancel()
                return True, False
        stop_error = False
        try:
            stopped = bool(await self.controller.command_handler.handle_stop(stop_context))
        except Exception:
            logger.exception("durable P0 interrupt failed for Session=%s", session_id)
            stopped, stop_error = False, True
        finally:
            stop_context.platform_specific.pop("report_interrupt_failure", None)
            stop_context.platform_specific.pop("retry_interrupt_turn", None)
        if stop_context.platform_specific.pop("stop_runtime_exited", False):
            self._unknown_interrupts.discard(stop_context.platform_specific.get("turn_token"))
        if not stopped and runtime_turn is not None:
            runtime_turn.cancel_settled_by = None
        return stopped, stop_error

    def _definitive_interrupt_failure(self, tid: str | None, reason: str | None, error: bool) -> bool:
        # An ambiguous interrupt cannot turn a later absence into proof of settlement.
        return not error and (reason == "refused" or (reason == "not_active" and tid not in self._unknown_interrupts))

    async def _interrupt_durable_turn(
        self, session_id: str, logical_turn_id: str, *, attempt_id: str | None, recovery: bool = False,
        conversation_reset: bool = False, person_stop: bool = False, unknown: str | None = None,
    ) -> dict[str, Any]:
        early = logical_turn_id in self._early_stops or logical_turn_id in self._unwritten_acceptances
        runtime_turn, stop_context, unavailable_reason = self._interrupt_target(session_id, logical_turn_id)
        token = self._dispatching_interrupts[logical_turn_id] = object()

        def release(*_args):
            if self._dispatching_interrupts.get(logical_turn_id) is token:
                self._dispatching_interrupts.pop(logical_turn_id)

        task = None
        try:
            unavailable = unavailable_reason if stop_context is None and not early and not unknown else None
            stopped, stop_error = early, not early
            if not early and not unknown and not unavailable:
                stopped, stop_error = await self._signal_interrupt(
                    session_id, runtime_turn, stop_context, caller_answers=person_stop or conversation_reset,
                    person_turn_id=logical_turn_id if person_stop else None,
                )
            if stopped:
                self._unknown_interrupts.discard(logical_turn_id)
                self._unwritten_acceptances.add(logical_turn_id)
            reason = unknown or unavailable or ""
            if not stopped and not reason:
                reason = str((stop_context.platform_specific or {}).get("stop_failure_reason") or "")
            # A native signal may be ambiguous even when SQLite never becomes
            # writable. A failed lookup before dispatch is not such a signal.
            if reason == "interrupt_failed":
                self._unknown_interrupts.add(logical_turn_id)

            async def record():
                result = await self._record_interrupt_receipt(
                    session_id, logical_turn_id, attempt_id, person_stop, stopped, stop_error, reason, unavailable,
                )
                # A busy BEGIN or rolled-back transaction leaves acceptance
                # intact. The next claim records it without a native call.
                if result is not None:
                    self._unwritten_acceptances.discard(logical_turn_id)
                return result

            if (result := await record()) is not None:
                return result
            task = self._record_control("receipt", f"{logical_turn_id}:{attempt_id}", record,
                                        bounded=not stopped and not self._definitive_interrupt_failure(
                                            logical_turn_id, reason, stop_error))
            task.add_done_callback(release)
            if recovery:
                return {"state": "interrupt_waiting", "reason": None}
            from storage.db import SQLITE_BUSY_TIMEOUT_MS

            # Bound only the caller. Neither timeout nor cancellation owns the
            # receipt task or its dispatch token. Keep the old busy error shape.
            done, _ = await asyncio.wait({task}, timeout=SQLITE_BUSY_TIMEOUT_MS / 1000)
            if done:
                return task.result()
            if person_stop and not stopped:
                return {"state": "reconciling", "reason": reason or "stop_error"}
            with _interrupt_receipt(person_stop and stopped):
                raise OperationalError("BEGIN IMMEDIATE", (), sqlite3.OperationalError("database is locked"))
        finally:
            if task is None:
                release()

    async def _record_interrupt_receipt(
        self, session_id: str, logical_turn_id: str, attempt_id: str | None,
        person_stop: bool, stopped: bool, stop_error: bool, reason: str, unavailable: str | None,
    ) -> dict[str, Any] | None:
        terminal_proven = False
        with _interrupt_receipt(person_stop and stopped), self._sqlite_engine().begin() as conn:
            if not _try_reserve_write_lock(conn):
                return None
            durable_turn = delivery_store.get_turn(conn, str(logical_turn_id or ""))
            if durable_turn is None:
                return {"state": "reconciling", "reason": "turn_missing"}
            if durable_turn.get("control_state") != "interrupting" or durable_turn.get("control_attempt_id") != attempt_id:
                return {
                    "state": str(durable_turn.get("control_state") or "reconciling"),
                    "reason": None,
                }
            # Recovery may check for a missing terminal by repeating the
            # interrupt. Only positive absence supersedes prior acceptance.
            accepted = durable_turn["control_receipt_outcome"] == "accepted"
            if accepted:
                self._unknown_interrupts.discard(logical_turn_id)
            if stopped or (accepted and (stop_error or reason != "not_active")):
                saved = delivery_store.cas_turn(
                    conn,
                    str(logical_turn_id),
                    expected_version=int(durable_turn["version"]),
                    expected_states=(str(durable_turn["state"]),),
                    values={
                        "control_state": "waiting_terminal",
                        "control_receipt_outcome": "accepted",
                        "control_receipt_json": json.dumps(
                            {**delivery_store.person_stop_origin(durable_turn), "kind": "stop_receipt"}, sort_keys=True
                        ),
                    },
                )
                return {
                    "state": "waiting_terminal" if saved is not None else "reconciling",
                    "reason": None if saved is not None else "receipt_cas_lost",
                }
            definitive = self._definitive_interrupt_failure(logical_turn_id, reason, stop_error)
            terminal_proven = definitive and reason == "not_active"
            fallback_state: str | None = None
            successor_delivery_id = str(
                durable_turn.get("control_successor_delivery_id") or ""
            )
            successor_turn_id = str(
                durable_turn.get("control_successor_turn_id") or ""
            )
            if definitive and not terminal_proven and successor_delivery_id and successor_turn_id:
                successor = delivery_store.get_turn(conn, successor_turn_id)
                successor_delivery = delivery_store.get_delivery(
                    conn,
                    successor_delivery_id,
                )
                if (
                    successor is not None
                    and successor["state"] == "waiting"
                    and successor_delivery is not None
                    and successor_delivery["state"] == "interrupt_waiting"
                ):
                    terminalized = self._write_terminal_snapshot(
                        conn,
                        successor_turn_id,
                        outcome="not_written",
                        settled_by="interrupt_refused",
                        evidence_kind="definitive_stop_receipt",
                        evidence={"reason": reason},
                    )
                    queued = delivery_store.cas_delivery(
                        conn,
                        successor_delivery_id,
                        expected_version=int(successor_delivery["version"]),
                        expected_states=("interrupt_waiting",),
                        values={
                            "state": "queued",
                            "priority": "p3",
                            "turn_id": None,
                            "turn_role": None,
                            "turn_position": None,
                        },
                        history_event={
                            "kind": "interrupt_join",
                            "attempt_id": durable_turn.get("control_attempt_id"),
                            "turn_id": str(durable_turn["id"]),
                            "outcome": "refused_to_p3",
                            "receipt": {"reason": reason},
                        },
                    )
                    if not terminalized.get("changed") or queued is None:
                        raise RuntimeError("definitive P0 refusal fallback lost")
                    fallback_state = "queued"
            saved = delivery_store.cas_turn(
                conn,
                str(logical_turn_id),
                expected_version=int(durable_turn["version"]),
                expected_states=(str(durable_turn["state"]),),
                values={
                    "control_state": (
                        "waiting_terminal"
                        if terminal_proven
                        else "refused"
                        if definitive
                        else "reconciling"
                    ),
                    "control_receipt_outcome": (
                        "not_active"
                        if terminal_proven
                        else "refused"
                        if definitive
                        else "unknown"
                    ),
                    "control_receipt_json": json.dumps(
                        {**({} if definitive and not terminal_proven else delivery_store.person_stop_origin(durable_turn)),
                         "reason": reason or "stop_error"}, sort_keys=True
                    ),
                    **(
                        {
                            "control_mode": None,
                            "control_successor_delivery_id": None,
                            "control_successor_turn_id": None,
                        }
                        if definitive and not terminal_proven
                        else {}
                    ),
                },
            )
            receipt_result = {
                "state": fallback_state or (
                    "waiting_terminal" if terminal_proven and saved is not None else "refused" if definitive else "reconciling"
                ),
                "reason": (
                    reason
                    if definitive
                    else unavailable or "stop_unknown"
                    if saved is not None
                    else "receipt_cas_lost"
                ),
            }
        if terminal_proven and saved is not None and not self._shutting_down:
            terminal = await self._terminalize_durable_turn_async(
                str(logical_turn_id),
                "canceled",
                settled_by="adapter_not_active",
                evidence_kind="stop_not_active",
                evidence={"reason": "not_active"},
            )
            projected = self.in_flight.get(session_id)
            if (
                projected is not None
                and projected.logical_turn_id == logical_turn_id
                and not projected.task.done()
            ):
                projected.cancel_settled_by = "adapter_not_active"
                projected.task.cancel()
                await asyncio.gather(projected.task, return_exceptions=True)
            if (projected is not None and projected.logical_turn_id == logical_turn_id
                    and self.in_flight.get(session_id) is projected):
                self.in_flight.pop(session_id, None)
                from core.inbox_events import bus

                bus.publish(
                    "turn.end",
                    _turn_event_payload(session_id, logical_turn_id),
                )
            # The old runner defers resume on adapter_not_active. A FIFO
            # claim has no replacement link; launch only the transaction's winner.
            claimed = terminal.get("successor_turn_id")
            if claimed and claimed != successor_turn_id:
                await self._start_persisted_turn(str(claimed))
            successor_turn_id = await self._resume_linked_control_successor(
                session_id,
                str(logical_turn_id),
            )
            return {
                "state": "claimed" if successor_turn_id else "settled",
                "reason": "not_active",
            }
        return receipt_result

    def _read_start_owner(
        self,
        turn_id: str,
        expected_start_attempt_id: str | None,
    ) -> tuple[dict[str, Any], list[dict[str, Any]]] | None:
        """The starting Turn and its initial Deliveries; None when it is not this start's to make.

        A plain read, safe on any thread: it writes nothing, and the start's own
        write transaction re-validates every field it reads, under SQLite's
        writer, before the native dispatch.
        """

        with self._sqlite_engine().connect() as conn, _sqlite_read_snapshot(conn):
            turn = delivery_store.get_turn(conn, turn_id)
            if turn is None or turn["state"] != "starting" or opencode_owner.waiting(turn):
                return None
            if (
                expected_start_attempt_id is not None
                and str(turn.get("start_attempt_id") or "")
                != expected_start_attempt_id
            ):
                return None
            deliveries = delivery_store.initial_deliveries_for_turn(conn, turn_id)
            if turn.get("start_receipt_outcome") == "unknown" and any(
                delivery_store.no_automatic_unknown_start_replay(row, turn_id) for row in deliveries
            ):
                return None
            return turn, deliveries

    def _fence_outage_trial_native_start(self, turn_id: str, attempt_id: str) -> bool:
        """A crash after this durable fence can no longer prove no native write."""
        with self._sqlite_engine().begin() as conn:
            reserve_write_lock(conn)
            turn = delivery_store.get_turn(conn, turn_id)
            if (turn is None or turn["state"] != "starting" or turn["start_attempt_id"] != attempt_id
                or turn.get("start_receipt_outcome") is not None):
                return False
            return delivery_store.mark_start_unknown(
                conn, turn_id, expected_version=int(turn["version"]),
                receipt={"reason": "outage_trial_before_native_dispatch"},
            ) is not None

    async def _run_off_loop(self, operation: Callable[[], _T]) -> _T:
        from core.runtime_work import RuntimeWorkSupervisor

        supervisor = getattr(self.controller, "runtime_work_supervisor", None)
        if isinstance(supervisor, RuntimeWorkSupervisor):
            return await supervisor.run_sync(operation)
        return await asyncio.to_thread(operation)

    async def _start_persisted_turn(
        self,
        turn_id: str,
        *,
        context: Optional["MessageContext"] = None,
        expected_start_attempt_id: str | None = None,
        read_owner_off_loop: bool = False,
    ) -> bool:
        # The runtime-work lane's re-entry reads its owner off the loop: on a
        # slow state disk this read held the loop for 3 s (#2706). That Turn
        # was already ``starting`` with no live projection when the lane found
        # it, so the yield exposes nothing new. A shared Bot's final check may
        # yield below as well; it rechecks the launch fence after the worker.
        read = partial(self._read_start_owner, turn_id, expected_start_attempt_id)
        owner = await self._run_off_loop(read) if read_owner_off_loop else read()
        if owner is None:
            return False
        turn, deliveries = owner
        session_id = str(turn["session_id"])
        if session_id in getattr(self, "_inflight_admissions", {}):
            await self._join_session_delivery_admission(session_id)
            owner = await self._run_off_loop(read) if read_owner_off_loop else read()
            if owner is None:
                return False
            turn, deliveries = owner
            session_id = str(turn["session_id"])
        if (
            getattr(self, "_shutting_down", False)
            or self._managed_restart is not None
            or session_id in self._resetting_conversations
            or self._defer_for_pending_terminal(session_id)
        ):
            return False
        backend = str(turn.get("backend") or "").strip()
        if backend in self._draining_backends:
            self._deferred_restart_sessions.setdefault(backend, set()).add(
                str(turn["session_id"])
            )
            return False
        delivery = deliveries[0] if deliveries else None
        if (
            delivery is None
            or any(row["state"] != "claimed" for row in deliveries)
            or not turn.get("start_attempt_id")
            or not turn.get("dispatch_sha256")
        ):
            logger.error("durable Turn has no exact start-attempt owner: %s", turn_id)
            return False
        attempt_id = str(turn["start_attempt_id"])
        # The row stays ``starting`` until native acceptance, so the live
        # projection is the launch fence for concurrent resume callers.
        projected = self.in_flight.get(str(turn["session_id"]))
        if projected is not None and not projected.task.done():
            return projected.logical_turn_id == turn_id
        # Shared Bot validation and launch can yield before in_flight exists.
        if attempt_id in self._dispatching_starts:
            return False
        self._dispatching_starts[attempt_id] = str(turn["session_id"])
        try:
            return await self._launch_persisted_turn(turn, deliveries, context)
        finally:
            self._dispatching_starts.pop(attempt_id, None)

    async def _launch_persisted_turn(
        self, turn: dict[str, Any], deliveries: list[dict[str, Any]], context: Optional["MessageContext"],
    ) -> bool:
        turn_id = str(turn["id"])
        backend = str(turn.get("backend") or "").strip()
        attempt_id = str(turn["start_attempt_id"])
        delivery = deliveries[0]
        try:
            resolved = (
                self._delivery_context(str(turn["session_id"]))
                if self._build_context is not None
                else context
            )
            if resolved is None:
                raise RuntimeError("durable native start has no Session routing context")
        except Exception:
            logger.exception("durable native start failed before dispatch for Turn=%s", turn_id)
            await self._terminalize_durable_turn_async(
                turn_id,
                "not_written",
                settled_by="pre_write_failure",
                evidence_kind="context_build_failed",
            )
            return False
        lifecycle_anchor = self._lifecycle_anchor_for_delivery(
            delivery,
            str(turn["session_id"]),
        )
        lifecycle_snapshot = self.snapshot_session_lifecycle(lifecycle_anchor)

        resolved_backend = self._context_backend(resolved)
        shared_bot_inputs = [row for row in deliveries if delivery_store.web_bot_conversation_identity(row) is not None]

        @track_read_op("delivery_tx")
        def validate_start():
            # Shared Bot starts may need the issuer. Resolve before taking the
            # write lock, then validate the claim and grant together. Ordinary starts
            # only read a consistent WAL snapshot, so they never need to take
            # SQLite's write lock or stall the controller loop on writers.
            grants = {row["id"]: self._resolve_web_bot_delivery(row) for row in shared_bot_inputs}
            conn_ctx = (
                self._sqlite_engine().begin()
                if shared_bot_inputs
                else self._sqlite_engine().connect()
            )
            with conn_ctx as conn:
                if shared_bot_inputs:
                    reserve_write_lock(conn)
                latest = delivery_store.get_turn(conn, turn_id)
                session = conn.execute(select(
                    agent_sessions.c.status, agent_sessions.c.agent_backend, agent_sessions.c.native_session_id,
                ).where(agent_sessions.c.id == session_id)).one_or_none()
                session_status = session.status if session else None
                fresh_deliveries = delivery_store.initial_deliveries_for_turn(conn, turn_id)
                if (
                    latest is None
                    or latest["state"] != "starting"
                    or latest.get("start_attempt_id") != attempt_id
                    or (shared_bot_inputs and latest.get("start_receipt_outcome") != turn.get("start_receipt_outcome"))
                    or not fresh_deliveries
                    or latest.get("initial_delivery_id") != fresh_deliveries[0].get("id")
                    or any(row["state"] != "claimed" for row in fresh_deliveries)
                ):
                    return None
                invalid = {
                    str(row["id"])
                    for row in fresh_deliveries
                    if not self._has_resolvable_delivery_input(conn, row)
                }
                # Admission and launch can be separated by a restart. Check the actual
                # resume target as well as the Session row before releasing a continuation.
                for row in fresh_deliveries:
                    native = (delivery_store.failure_retry_binding(row) or {}).get("claude_native")
                    if native:
                        from core.agent_session_context import resolve_context_agent_session_target

                        target = resolve_context_agent_session_target(resolved) or {}
                        if (not session or session.agent_backend != "claude" or resolved_backend != "claude"
                                or session.native_session_id != native or target.get("native_session_id") != native):
                            invalid.add(row["id"])
                # Both the final routing context and the bound Turn must still
                # support the Vibey retry input.
                if str(latest["backend"]) != "vibey" or resolved_backend != "vibey":
                    invalid.update(
                        str(row["id"]) for row in fresh_deliveries
                        if delivery_store.is_vibey_retry_payload(delivery_store.delivery_payload(row))
                    )
                denials = {
                    str(row["id"]): reason
                    for row in fresh_deliveries
                    if (reason := self._remote_delivery_execution_denial(
                        conn, row, web_bot_grant=grants.get(row["id"]),
                    )) is not None
                }
                run_ids = {
                    run_id for row in fresh_deliveries
                    for run_id in delivery_store.agent_run_ids_for_delivery(conn, row)
                }
                run_terminal = False
                if session_status == "active" and run_ids:
                    run_terminal = any(
                        bool(row.cancel_requested) or normalize_run_status(row.status) not in {"queued", "running"}
                        for row in conn.execute(
                            select(agent_runs.c.status, agent_runs.c.cancel_requested).where(agent_runs.c.id.in_(run_ids))
                        ).all()
                    )
                return latest, fresh_deliveries, session_status != "active", run_terminal, invalid, denials

        session_id = str(turn["session_id"])
        checked = await self._run_off_loop(validate_start) if shared_bot_inputs else validate_start()
        if checked is None:
            return False
        if shared_bot_inputs:
            # A competing launch, reset or backend drain can win while the
            # worker runs. Recheck loop-owned fences before any native dispatch.
            projected = self.in_flight.get(session_id)
            if projected is not None and not projected.task.done():
                return projected.logical_turn_id == turn_id
            if (
                session_id in self._resetting_conversations
                or self._defer_for_pending_terminal(session_id)
                or not self.session_lifecycle_snapshot_matches(lifecycle_anchor, lifecycle_snapshot)
            ):
                return False
            if backend in self._draining_backends:
                self._deferred_restart_sessions.setdefault(backend, set()).add(session_id)
                return False
            # A durable pre-write Stop may win without creating a live projection.
            with self._sqlite_engine().connect() as conn:
                current = delivery_store.get_turn(conn, turn_id)
            if current is None or current["state"] != "starting" or current["version"] != checked[0]["version"]:
                return False
        if self._managed_restart is not None:
            return False
        turn, deliveries, archived_before_dispatch, run_terminal_before_dispatch, invalid_delivery_ids, remote_authorization_denials = checked
        delivery = deliveries[0]
        if archived_before_dispatch:
            await self._terminalize_durable_turn_async(
                turn_id,
                "not_written",
                settled_by="session_archive",
                evidence_kind="archive_won_before_native_dispatch",
            )
            return False
        if run_terminal_before_dispatch:
            terminal = await self._terminalize_durable_turn_async(
                turn_id,
                "not_written",
                settled_by="agent_run_terminal",
                evidence_kind="agent_run_terminal_before_native_dispatch",
                expected_start_attempt_id=attempt_id,
            )
            if terminal.get("changed"):
                await self._resume_post_terminal(str(turn["session_id"]))
            return False
        if shared_bot_inputs and turn["control_state"] == "pending":
            # A Stop or replacement was waiting for a native start. We know
            # this attempt has not written anything, so settle it without one.
            terminal = await self._terminalize_durable_turn_async(
                turn_id, "not_written", settled_by=SETTLED_BY_STOPPED,
                evidence_kind="user_stop_before_native_write", expected_start_attempt_id=attempt_id,
                retire_unwritten_delivery_ids={row["id"] for row in deliveries},
                retire_unwritten_attempt_outcome="canceled",
            )
            if terminal.get("changed") and terminal.get("successor_turn_id"):
                await self._start_persisted_turn(terminal["successor_turn_id"])
            return False
        if remote_authorization_denials:
            logger.warning(
                "durable Turn=%s failed remote authorization before Agent dispatch: %s",
                turn_id,
                remote_authorization_denials,
            )
            terminal = await self._terminalize_durable_turn_async(
                turn_id,
                "not_written",
                settled_by="remote_authorization_denied",
                evidence_kind="remote_authorization_before_native_dispatch",
                evidence={"denials": remote_authorization_denials},
                retire_unwritten_delivery_ids={
                    str(row["id"])
                    for row in deliveries
                },
            )
            if terminal.get("changed"):
                self._publish_queue_update(str(turn["session_id"]))
                await self._resume_post_terminal(str(turn["session_id"]))
            return False
        if invalid_delivery_ids:
            logger.error(
                "durable Turn=%s lost its resolvable input before native dispatch",
                turn_id,
            )
            terminal = await self._terminalize_durable_turn_async(
                turn_id,
                "not_written",
                settled_by="invalid_input",
                evidence_kind="invalid_input_before_native_dispatch",
                retire_unwritten_delivery_ids=invalid_delivery_ids,
            )
            if terminal.get("changed"):
                self._publish_queue_update(str(turn["session_id"]))
                await self._resume_post_terminal(str(turn["session_id"]))
            return False
        try:
            source, text = self._prepare_turn_dispatch(resolved, turn, deliveries)
        except Exception:
            logger.exception(
                "durable native start failed during pre-dispatch preparation for Turn=%s",
                turn_id,
            )
            await self._terminalize_durable_turn_async(
                turn_id,
                "not_written",
                settled_by="pre_write_failure",
                evidence_kind="dispatch_preparation_failed",
            )
            return False
        outage_trial = any(delivery_store.is_outage_trial(row, turn_id) for row in deliveries)
        guarded_start = outage_trial or any(delivery_store.no_automatic_unknown_start_replay(row, turn_id) for row in deliveries)
        if outage_trial:
            def read_route():
                with self._sqlite_engine().connect() as conn:
                    return delivery_store.outage_route(conn, deliveries[0]), self._held_quota_cut(conn, deliveries[0])

            route, cut = await self._run_off_loop(read_route)
            inactive_wait = route is None and deliveries[0].get("dedupe_key") == f"quota:{session_id}"
            wait = quota.native_wait(deliveries[0])
            if inactive_wait or quota.deferred(deliveries[0], False) or (route is not None and (
                not await self._trial_eligible(session_id, route, wait, cut)
            )):
                await self._terminalize_durable_turn_async(
                    turn_id, "not_written", settled_by="pre_write_failure",
                    evidence_kind="outage_route_not_eligible_before_dispatch",
                    expected_start_attempt_id=attempt_id,
                )
                return False
        elif guarded_start:
            scheduler = getattr(self.controller, "scheduled_task_service", None)
            hub = getattr(self.controller, "model_hub_service", None)
            if scheduler is not None and hub is not None:
                selected = await self._run_off_loop(partial(scheduler._failure_notice_route, session_id))
                notice_route = await hub.held_notice_route(*selected)
                if notice_route is not None:
                    # The caller may have cooled after enqueue, while this notice
                    # waited behind another Turn. Park it before crossing native.
                    def _park_notice() -> None:
                        with self._sqlite_engine().begin() as conn:
                            reserve_write_lock(conn)
                            delivery_store.park_outage_action_delivery(
                                conn, deliveries[0]["id"], notice_route, state="claimed"
                            )

                    await self._run_off_loop(_park_notice)
                    await self._terminalize_durable_turn_async(
                        turn_id, "not_written", settled_by="pre_write_failure",
                        evidence_kind="outage_notice_route_cooling", expected_start_attempt_id=attempt_id,
                    )
                    return False
        if guarded_start:
            if not await self._run_off_loop(partial(self._fence_outage_trial_native_start, turn_id, attempt_id)):
                return False
        try:
            async with self._session_launch_lock(session_id):
                projected = self.in_flight.get(session_id)
                if projected is not None and not projected.task.done():
                    return projected.logical_turn_id == turn_id
                if self._managed_restart is not None:
                    return False
                await self._run(
                    str(turn["session_id"]),
                    resolved,
                    text,
                    source=source,
                    logical_turn_id=turn_id,
                    delivery_id=str((delivery or {}).get("id") or "") or None,
                    durable_preallocated=True,
                    lifecycle_snapshot=(
                        lifecycle_snapshot if source == SOURCE_HUMAN else None
                    ),
                )
            if not guarded_start:
                return True
            projected = self.in_flight.get(session_id)
            if projected is not None and projected.logical_turn_id == turn_id and not projected.task.done():
                return True
        except Exception:
            logger.exception("durable native start became ambiguous for Turn=%s", turn_id)
            if not guarded_start:
                with self._sqlite_engine().begin() as conn:
                    reserve_write_lock(conn)
                    latest = delivery_store.get_turn(conn, turn_id)
                    if latest is not None and latest["state"] == "starting" and latest.get("start_attempt_id") == attempt_id:
                        delivery_store.mark_start_unknown(
                            conn, expected_version=int(latest["version"]), turn_id=turn_id,
                            receipt={"reason": "dispatch_may_have_written"},
                        )
                return False
            projected = self.in_flight.get(session_id)
            if projected is not None and projected.logical_turn_id == turn_id and not projected.task.done():
                return True  # The launched runner still owns both dispatch and cleanup.
        settled = await self._settle_unowned_outage_start_async(
            turn_id, definitive_prewrite=backend_dispatch_attempted(resolved) is False,
        )
        if settled and settled.get("changed"):
            await self._resume_post_terminal(session_id)
            return False
        return settled is None

    async def _settle_unowned_outage_start_async(
        self, turn_id: str, *, definitive_prewrite: bool, suppress_cancel_rearm: bool = False,
    ) -> dict[str, Any] | None:
        """Close an ended trial launch off-loop, never a running or restored native Turn."""
        def _read_trial() -> str | None:
            with self._sqlite_engine().connect() as conn:
                turn = delivery_store.get_turn(conn, turn_id)
                if turn is None or turn["state"] != "starting" or turn.get("start_receipt_outcome") != "unknown":
                    return None
                if not any(
                    delivery_store.no_automatic_unknown_start_replay(row, turn_id)
                    for row in delivery_store.initial_deliveries_for_turn(conn, turn_id)
                ):
                    return None
                return str(turn["start_attempt_id"])

        start_attempt_id = await self._run_off_loop(_read_trial)
        if start_attempt_id is None:
            return None
        return await self._terminalize_durable_turn_async(
            turn_id, "not_written" if definitive_prewrite else "failed",
            settled_by=SETTLED_BY_NO_TERMINAL_RESULT,
            evidence_kind="definitive_prewrite_failure" if definitive_prewrite else "trial_acceptance_unconfirmed",
            evidence={"reason": SETTLED_BY_NO_TERMINAL_RESULT} if definitive_prewrite else None,
            expected_start_attempt_id=start_attempt_id,
            replay_unknown_start=not definitive_prewrite,
            resume_successors=False,
            suppress_cancel_rearm=suppress_cancel_rearm,
        )

    def _prepare_turn_dispatch(
        self,
        resolved: "MessageContext",
        turn: dict[str, Any],
        deliveries: list[dict[str, Any]],
    ) -> tuple[str, str]:
        """Hydrate a durable Turn's routing context from its initial Deliveries: its source and text."""

        delivery = deliveries[0]
        resolved._native_quota_trial = quota.native_wait(delivery) if delivery_store.is_quota_row(delivery) else None
        delivery_payload = self._hydrate_delivery_batch_context(resolved, deliveries)
        resolved.platform_specific["turn_token"] = str(turn["id"])
        resolved.platform_specific["delivery_start_attempt_id"] = str(turn["start_attempt_id"])
        provenance = delivery_store.scheduled_delivery_provenance(delivery_payload)
        source = SOURCE_HUMAN
        if isinstance(provenance, dict):
            source = SOURCE_SCHEDULED
            native_message_id = str(provenance.get("message_id") or "").strip()
            resolved.message_id = native_message_id or str(delivery["id"])
            preserved = provenance.get("platform_specific")
            if isinstance(preserved, dict):
                if resolved.platform_specific is None:
                    resolved.platform_specific = {}
                resolved.platform_specific.update(
                    {
                        key: value
                        for key, value in preserved.items()
                        if key not in _EXECUTION_ROUTING_KEYS
                    }
                )
        else:
            native_message_id = _answered_message_id(delivery_payload)
            resolved.message_id = (
                native_message_id
                if resolved.platform != "avibe" and native_message_id
                else str(delivery["id"])
            )
        text = str(turn.get("dispatch_text") or "")
        if source == SOURCE_HUMAN:
            stored = "\n".join(str(row.get("dispatch_text") or "") for row in deliveries if row.get("dispatch_text"))
            if stored and text.endswith(stored):
                text = text[: -len(stored)] + _segment_dispatch_text(deliveries)
        if source == SOURCE_SCHEDULED:
            # Keep the raw prompt until MessageHandler parses an explicit
            # ``subagent: prompt`` prefix. The handler prepares structured
            # metadata; only the native write renders it as text.
            self._restore_scheduled_dispatch_context(resolved, delivery)
        return source, text

    async def _rerun_turn(
        self, turn_id: str, restart_epoch: int, *, defer_status_projection: bool = False,
        native_steps: tuple[str, ...] | None = None, running: frozenset[str] | None = frozenset(),
    ) -> bool | None:
        """Rerun an accepted Turn in place without replaying its consumed input.

        The ordinary runner holds it, so Stop, steers, and its terminal result address
        this Turn as they would any live one (``docs/plans/vibey-restart-auto-resume.md``
        item 2). Its input was consumed before the restart, so the rerun carries none.
        """

        from core.restart_resume import resume_dispatch, resume_dispatch_ready

        if self._resume_dispatch_fenced(restart_epoch):
            return False
        with self._sqlite_engine().connect() as conn:
            turn = delivery_store.get_turn(conn, turn_id)
            deliveries = delivery_store.initial_deliveries_for_turn(conn, turn_id) if turn is not None else []
            receipt = resume_dispatch(conn, turn) if turn is not None else None
        if turn is None or turn["state"] != "active" or not deliveries:
            return False
        session_id = str(turn["session_id"])
        projected = self.in_flight.get(session_id)
        if projected is not None and not projected.task.done():
            return projected.logical_turn_id == turn_id
        resolved = self._delivery_context(session_id)
        lifecycle_snapshot = self.snapshot_session_lifecycle(
            self._lifecycle_anchor_for_delivery(deliveries[0], session_id)
        )
        source, _text = self._prepare_turn_dispatch(resolved, turn, deliveries)
        resolved.files = []
        resolved.platform_specific.update(
            {
                "vibey_resume": True,
                "vibey_source_turn_id": turn_id,
                "display_text": "",
                "display_texts": [],
                "message_content": {},
            }
        )
        self._append_accepted_agent_run_ids(
            resolved.platform_specific, self.accepted_agent_run_ids_for_turn(turn_id)
        )
        execution = delivery_store.recorded_execution(turn)
        known, agent = self._turn_vibe_agent(session_id, turn_id, execution, turn["backend"])
        restart_input = ""
        if turn["backend"] in delivery_store.NATIVE_RESTART_BACKENDS:
            from core.native_dispatch_phase import DISPATCH_PHASE_PREWRITE, set_dispatch_phase
            from core.restart_resume import restart_line

            # Stop is already authoritative while the projected runner waits for admission.
            set_dispatch_phase(resolved, DISPATCH_PHASE_PREWRITE, evidence={})
            if not receipt or not receipt.get("interrupted_turn"):
                return False
            resolved.platform_specific.pop("vibey_resume")
            resolved.platform_specific.pop("vibey_source_turn_id")
            resolved.platform_specific["native_restart"] = {
                **execution, "backend": turn["backend"], "receipt": receipt, "epoch": restart_epoch,
            }
            restart_input = restart_line(native_steps, self._restart_ready_at or datetime.now().astimezone(), running)
        if known is not None and agent is None:
            # No other Agent continues this work.
            return False
        if agent is not None:
            # The Turn keeps the Agent and request it was accepted with, as a live Turn
            # does when the Session's Agent or its settings change: they reach the next Turn.
            resolved.platform_specific.update({"vibe_agent_name": agent.name, "vibe_agent_id": agent.id})
            if execution and turn["backend"] == "vibey":
                resolved.platform_specific["vibey_execution"] = execution
        async with self._session_launch_lock(session_id):
            projected = self.in_flight.get(session_id)
            if projected is not None and not projected.task.done():
                return projected.logical_turn_id == turn_id
            if self._resume_dispatch_fenced(restart_epoch) or not receipt or not resume_dispatch_ready(turn, receipt):
                return None  # The handoff or another recovery invalidated this view; reread on retry.
            await self._run(
                session_id,
                resolved,
                restart_input,
                source=source,
                logical_turn_id=turn_id,
                delivery_id=str(deliveries[0]["id"]),
                durable_preallocated=True,
                lifecycle_snapshot=lifecycle_snapshot if source == SOURCE_HUMAN else None,
                defer_status_projection=defer_status_projection,
                managed_resume=_ManagedResume(receipt, restart_epoch),
            )
        projected = self.in_flight.get(session_id)
        if turn["backend"] == "vibey" and projected is not None and projected.logical_turn_id == turn_id:
            projected.task.add_done_callback(partial(self._after_rerun, session_id, projected))
        return True

    def _after_rerun(self, session_id: str, runner: Turn, _task: "asyncio.Task[None]") -> None:
        """A rerun may end before its adapter owns the command the restart left running:
        cancelled (a Stop, the backend disabled or refreshed) or failed before dispatch. Vibey's
        T2 then ends that command with a canceled Turn, or hands it to a Watch as a failed run's
        is, rather than leaving it running unowned. After the adapter ran it finds nothing; a
        shutdown leaves the command for the next start's rerun."""

        if (getattr(self.controller, "shutdown_requested", False) is True
                or (runner.resume_dispatch_deferred and runner.cancel_settled_by != SETTLED_BY_STOPPED)):
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        loop.create_task(self._settle_vibey_session(session_id), name=f"vibey-rerun-ended:{session_id}")

    def _turn_vibe_agent(self, session_id: str, turn_id: str, execution: dict[str, Any], backend: str) -> tuple[Optional[bool], Any]:
        """``(known, agent)``: the Agent that ran a Turn, still on its original backend.

        Its native start records it with the rest of its request (``execution``); a Turn
        an older release accepted names it only as the author of its committed responses,
        and one cut before any names none (``known`` False). ``known`` is None when no
        Agent store can tell.
        """

        agent_id = str(execution.get("agent_id") or "") or None
        name = str(execution.get("agent_name") or "") or None
        if not agent_id and not name:
            with self._sqlite_engine().connect() as conn:
                response = last_response(conn, session_id)
            name = response.agent_name if response is not None and response.turn_id == turn_id else None
        store = getattr(self.controller, "vibe_agent_store", None)
        if store is None:
            return None, None
        if not (agent_id or name):
            return False, None
        # By its stable id, which survives a rename; the name only where no id was recorded.
        agent = store.get_by_id(agent_id) if agent_id else store.get(name)
        if agent is None or agent.backend != backend or not agent.enabled or agent.archived_at:
            return True, None
        return True, agent

    def begin_computer_use_request(
        self,
        session_id: str,
    ) -> tuple[ComputerUseAdmission | None, str]:
        """Admit one CLI request for a Session with a live active Turn.

        The active Turn is resolved entirely from the Controller-owned
        ``in_flight`` registry. The caller never presents a Turn identifier.
        """

        normalized_session_id = str(session_id or "").strip()
        state = self._session_lifecycle_states.get(normalized_session_id)
        if state is not None and state.computer_use_admission_closed:
            return None, "session_archived"
        turn = self.in_flight.get(normalized_session_id)
        if turn is None or turn.task.done():
            return None, "active_turn_required"
        if turn.computer_use_admission_closed:
            return None, "session_archived"
        context = getattr(turn, "context", None)
        bound_session_id = self.controller._session_id_from_context(context)
        if bound_session_id != normalized_session_id:
            return None, "active_turn_required"
        return (
            ComputerUseAdmission(
                session_id=normalized_session_id,
                turn=turn,
                logical_turn_id=turn.logical_turn_id,
            ),
            "",
        )

    def _close_turn_computer_use_admission(self, turn: Turn) -> None:
        turn.computer_use_admission_closed = True
        try:
            computer_server = getattr(self.controller, "computer_use_server", None)
            interrupt = getattr(computer_server, "interrupt_desktop_input", None)
            if callable(interrupt):
                session_id = self.controller._session_id_from_context(turn.context)
                if session_id and self.in_flight.get(session_id) is turn:
                    interrupt(session_id)
        except Exception:
            logger.warning("Could not interrupt desktop input on Turn closure", exc_info=True)
        script_sessions = getattr(self.controller, "computer_script_sessions", None)
        invalidate_turn = getattr(script_sessions, "invalidate_turn", None)
        if callable(invalidate_turn):
            invalidate_turn(turn)

    def _delivery_runtime_owner_factory(
        self,
        session_id: str,
        context: Optional["MessageContext"],
    ) -> Callable[[Connection, list[dict[str, Any]]], ContextManager[_RuntimeStartOwner]]:
        """Create a claim callback that binds the exact selected FIFO segment."""

        @contextmanager
        def prepare(
            conn: Connection,
            deliveries: list[dict[str, Any]],
        ) -> Iterator[_RuntimeStartOwner]:
            resolved = context
            if resolved is None:
                durable_backend = str(
                    conn.execute(
                        select(agent_sessions.c.agent_backend).where(agent_sessions.c.id == session_id)
                    ).scalar_one_or_none()
                    or ""
                ).strip()
                if durable_backend:
                    with self._runtime_start_owner_in_transaction(
                        conn,
                        session_id,
                        durable_backend,
                    ) as owner:
                        yield owner
                    return
                try:
                    resolved = self._delivery_context(session_id)
                except Exception:
                    logger.exception(
                        "durable queue drain could not rebuild Session context: session=%s",
                        session_id,
                    )
                    yield _RuntimeStartOwner(
                        session_id=session_id,
                        backend="",
                        session_anchor="",
                        workdir=None,
                        admitted=False,
                    )
                    return
            if deliveries:
                self._apply_delivery_binding_provenance(resolved, deliveries[0])
            backend, _ = self._delivery_backend_in_transaction(
                conn,
                session_id,
                resolved,
            )
            with self._runtime_start_owner_in_transaction(
                conn,
                session_id,
                backend,
            ) as owner:
                yield owner

        return prepare

    async def drain_delivery_queue(
        self,
        session_id: str,
        *,
        expected_head_id: str | None = None,
        expected_head_version: int | None = None,
    ) -> bool:
        await self._join_session_delivery_admission(session_id)
        await self._join_session_native_start(session_id)
        if self._defer_for_pending_terminal(session_id):
            return False
        turn_id: str | None = None
        with self._sqlite_engine().connect() as conn:
            # Most drains find nothing to claim -- every Turn end asks. Those answer
            # from a read, as the claim below would, without taking the writer (#2706).
            # A head held for its owner's explicit retry is no claim either: only
            # that retry starts it.
            head = (
                delivery_store.claimable_fifo_head(conn, session_id)
                if delivery_store.active_turn(conn, session_id) is None
                else None
            )
            claimable = head is not None and not delivery_store.requires_explicit_start_retry(head)
        if not claimable:
            return False
        from core.scheduled_restart import check_restart_owner, restart_may_be_pending

        checked_restart = await self._run_off_loop(check_restart_owner) if restart_may_be_pending() else None
        with run_update_event_transaction(self._sqlite_engine()) as conn:
            if expected_head_id is not None:
                # A recovery page of queued letters must not serialize five-second
                # SQLite waits on the controller loop. The lane retries a miss.
                if not _try_reserve_write_lock(conn):
                    return False
            else:
                reserve_write_lock(conn)
            turn_id = self._claim_fifo_batch_in_transaction(
                conn,
                owner=None,
                session_id=session_id,
                backend="",
                expected_head_id=expected_head_id,
                expected_head_version=expected_head_version,
                checked_restart=checked_restart,
                owner_factory=self._delivery_runtime_owner_factory(session_id, None),
            )
            if turn_id is None:
                return False
        return await self._start_persisted_turn(turn_id)

    @staticmethod
    def _write_terminal_snapshot(
        conn: Connection,
        turn_id: str,
        *,
        outcome: str,
        settled_by: str | None,
        evidence_kind: str,
        evidence: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """The only low-level terminal write; callers add reconciliation around it."""

        return delivery_store.terminalize_turn(
            conn,
            turn_id,
            outcome=outcome,
            settled_by=settled_by,
            evidence_kind=evidence_kind,
            evidence=evidence,
        )

    def _pending_terminal_for_session(self, session_id: str) -> _PendingDurableTerminal | None:
        return next(
            (pending for pending in self._pending_terminals.values() if pending.session_id == session_id),
            None,
        )

    def _inflight_terminal_for_session(self, session_id: str) -> _InFlightTerminalize | None:
        inflight_map = getattr(self, "_inflight_terminals", None)
        if not inflight_map:
            return None
        current_task = asyncio.current_task()
        return next(
            (
                entry
                for entry in inflight_map.values()
                if not entry.done.is_set()
                and entry.task is not current_task
                and (entry.session_id == session_id or entry.session_id is None)
            ),
            None,
        )

    def _defer_for_pending_terminal(self, session_id: str) -> bool:
        pending = self._pending_terminal_for_session(session_id)
        if pending is not None:
            # A failed post-commit store step retains its result and fence. Recovery
            # must re-drive that owner, not permanently refuse a claimed successor.
            self._ensure_terminal_completion(pending)
            return True
        return self._inflight_terminal_for_session(session_id) is not None

    def _ensure_terminal_completion(self, pending: _PendingDurableTerminal) -> asyncio.Task[dict[str, Any]]:
        if pending.task is None or pending.task.done():
            pending.task = asyncio.create_task(
                self._complete_pending_terminal(pending),
                name=f"durable-terminal:{pending.turn_id}",
            )
        return pending.task

    async def _join_session_terminal(self, session_id: str) -> None:
        while True:
            inflight = self._inflight_terminal_for_session(session_id)
            if inflight is not None:
                # Waiting on the Event is cancellable without cancelling the
                # in-flight off-loop terminalizer task itself.
                await inflight.done.wait()
                continue
            pending = self._pending_terminal_for_session(session_id)
            if pending is None:
                return
            # Admission is cancellable; cancellation must not cancel the delivered
            # outcome it was waiting for. Never steer into the released native Turn.
            await asyncio.shield(self._ensure_terminal_completion(pending))
            if self._pending_terminals.get(pending.turn_id) is pending:
                raise RuntimeError(f"durable terminal completion is unresolved: {pending.turn_id}")

    async def _join_terminal_cleanup(self, turn_id: str | None) -> dict[str, Any]:
        normalized = str(turn_id or "")
        if not normalized:
            return {}
        inflight = getattr(self, "_inflight_terminals", {}).get(normalized)
        if (
            inflight is not None
            and not inflight.done.is_set()
            and inflight.task is not asyncio.current_task()
        ):
            while not inflight.done.is_set():
                try:
                    await inflight.done.wait()
                except asyncio.CancelledError:
                    pass
        pending = self._pending_terminals.get(normalized)
        if pending is None:
            return {}
        from core.handlers.model_hub.async_owner import await_owned_task

        return await await_owned_task(self._ensure_terminal_completion(pending))

    async def _drain_session_pending_terminals(self, session_id: str | None) -> None:
        if not session_id:
            return
        while True:
            inflight = self._inflight_terminal_for_session(session_id)
            if inflight is not None:
                try:
                    await inflight.done.wait()
                except Exception:
                    return
                continue
            pending = self._pending_terminal_for_session(session_id)
            if pending is None:
                return
            try:
                await asyncio.shield(self._ensure_terminal_completion(pending))
            except Exception:
                return
            if self._pending_terminals.get(pending.turn_id) is pending:
                return

    async def _drain_all_pending_terminals(self) -> None:
        seen_pending: set[int] = set()
        seen_inflight: set[int] = set()
        current_task = asyncio.current_task()
        while True:
            inflight_entries = [
                entry
                for entry in list(getattr(self, "_inflight_terminals", {}).values())
                if id(entry) not in seen_inflight
                and not entry.done.is_set()
                and entry.task is not current_task
            ]
            pending_entries = [
                pending
                for pending in list(self._pending_terminals.values())
                if id(pending) not in seen_pending
            ]
            if not inflight_entries and not pending_entries:
                return
            for entry in inflight_entries:
                seen_inflight.add(id(entry))
            for pending in pending_entries:
                seen_pending.add(id(pending))
            awaitables: list[Awaitable[Any]] = [entry.done.wait() for entry in inflight_entries]
            awaitables.extend(asyncio.shield(self._ensure_terminal_completion(pending)) for pending in pending_entries)
            await asyncio.gather(*awaitables, return_exceptions=True)

    def _resume_delivered_terminal(self, session_id: str, turn_id: str, result: dict[str, Any]) -> None:
        current = self.in_flight.get(session_id)
        should_resume = bool(result.get("successor_turn_id")) or not result.get("defer_queue_resume")
        if (
            result.get("changed")
            and should_resume
            and (current is None or current.logical_turn_id != turn_id)
        ):
            asyncio.create_task(
                self._resume_after_native_terminal(session_id, turn_id),
                name=f"durable-result-resume:{session_id}",
            )

    async def _complete_pending_terminal(self, pending: _PendingDurableTerminal) -> dict[str, Any]:
        """Retry only contention, with no boundary or transaction across an await.

        The latch outlives a failed attempt. A runner, shutdown or recovery that
        subsequently terminalizes this Turn must still use the delivered evidence.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.TERMINAL_WRITE_RETRY_SECONDS
        try:
            while self._pending_terminals.get(pending.turn_id) is pending:
                await self._join_pending_native_start(pending.turn_id)
                if pending.result is not None:
                    if pending.settle_runs is not None:
                        from core.runtime_work import land_step

                        step, _cancelled = await land_step(self._run_off_loop(pending.settle_runs))
                        retired_jobs = step.result() or []
                        pending.settle_runs = None
                        service = getattr(self.controller, "scheduled_task_service", None)
                        for task_id in retired_jobs:
                            service._retire_one_shot_job(task_id)
                    if pending.publish is not None:
                        pending.publish()
                        pending.publish = None
                    self._pending_terminals.pop(pending.turn_id, None)
                    result = pending.result
                else:
                    result = await self._terminalize_durable_turn_async(
                        pending.turn_id, pending.outcome,
                        settled_by=pending.settled_by,
                        evidence_kind=pending.evidence_kind,
                        evidence=pending.evidence,
                        expected_start_attempt_id=pending.expected_start_attempt_id,
                        replay_unknown_start=pending.replay_unknown_start,
                        abandon_unaccepted_start=pending.abandon_unaccepted_start,
                        retire_unwritten_delivery_ids=pending.retire_unwritten_delivery_ids,
                        retire_unwritten_attempt_outcome=pending.retire_unwritten_attempt_outcome,
                        resume_successors=pending.resume_successors,
                        suppress_cancel_rearm=True,
                    )
                    if result.get("contended"):
                        remaining = deadline - loop.time()
                        if remaining <= 0:
                            logger.error("durable terminal writer remains busy for Turn=%s", pending.turn_id)
                            await self._release_pending_quota(pending)
                            return {"defer_queue_resume": True}
                        await asyncio.sleep(min(self.TERMINAL_WRITE_RETRY_DELAY, remaining))
                        continue
                    if result.get("completion_pending"):
                        continue
                if pending.resume_successors and pending.auto_resume_on_complete:
                    self._resume_delivered_terminal(pending.session_id, pending.turn_id, result)
                return result
            # Another owner already made the row terminal, or this attempt
            # could not prove start acceptance. Do not invent a second resume.
            return pending.result or {"changed": False, "defer_queue_resume": False}
        except Exception:
            logger.exception("durable terminal completion deferred for Turn=%s", pending.turn_id)
            await self._release_pending_quota(pending)
            return {"defer_queue_resume": True}

    def _room_stopping(self, sid: str) -> bool:
        return any(owner == sid and until > time.monotonic() for owner, until in self._room_stops.values())

    def _schedule_quota_room(self, sid: str, effect: dict[str, Any]) -> None:
        self.controller._schedule_controller_callback(self._send_quota_room, sid, effect)

    async def _send_quota_room(self, sid: str, effect: dict[str, Any]) -> None:
        from modules.im.base import MessageContext
        from storage import quota_episode

        mid = effect["mid"]
        if mid in self._quota_room_sends:
            return
        self._quota_room_sends.add(mid)
        try:
            engine = self._sqlite_engine()
            if mid in self._room_marks:
                await self._run_off_loop(partial(quota_episode.finish_room, engine, sid, effect, *self._room_marks[mid]))
                self._room_marks.pop(mid, None)
                return
            platform, channel, thread, *direct = effect["room"]
            # claim_room verifies the original address. Only an unthreaded
            # Slack DM may reopen for the same person.
            exact = platform == "discord" or (platform == "slack" and (not direct or bool(thread)))
            context = MessageContext(
                user_id=direct[0] if direct else "workbench", channel_id=channel, platform=platform, thread_id=thread or None,
                platform_specific={"agent_session_id": sid, "is_dm": bool(direct), "exact_room": exact},
            )
            # The ordinary getter may fall back to a different platform.
            client = self.controller.im_clients.get(platform)
            if client is None or self._room_stopping(sid):
                return
            body = await self._run_off_loop(lambda: quota_episode.claim_room(engine, sid, effect))
            if body is None:
                return
            if self._room_stopping(sid):
                await self._run_off_loop(lambda: quota_episode.finish_room(engine, sid, effect, body, None, deferred=True))
                return
            try:
                native_id = await client.send_message(context, body, parse_mode="markdown")
            except Exception:
                native_id = None
            if native_id:
                self._room_marks[mid] = body, native_id
            await self._run_off_loop(lambda: quota_episode.finish_room(engine, sid, effect, body, native_id))
            self._room_marks.pop(mid, None)
        except Exception:
            logger.warning("Quota room hand-over deferred for Message=%s", mid)
        finally:
            self._quota_room_sends.discard(mid)

    async def _release_pending_quota(self, pending: _PendingDurableTerminal) -> None:
        from storage import quota_episode

        if pending.is_delivered_outcome and pending.result is None:
            await self._run_off_loop(lambda: quota_episode.recover(
                self._sqlite_engine(), pending.turn_id, schedule_room=self._schedule_quota_room,
            ))

    def _flush_late_carry_notices(self, conn: Connection, session_id: str) -> bool:
        """What a receipt accepted after its Turn ended owes, in the same transaction.

        Returns whether it carried anything, which then needs a queue resume.
        """
        carried = bool(conn.info.pop(delivery_store.LATE_CARRY_CREATED_KEY, False))
        owed = conn.info.pop(delivery_store.LATE_CARRY_NOTICES_KEY, None) or {}
        for turn_id, notices in owed.items():
            self._record_turn_carry_notices(conn, session_id, turn_id, notices)
        return carried

    # A key range, not LIKE: seek directly to pending work and exclude done tombstones.
    _OUTAGE_ACTION_PREFIX = "harness_outage_action:"
    _BAD_OUTAGE_ACTION_PREFIX = "harness_outage_action_bad:"
    _PENDING_OUTAGE_ACTIONS = and_(
        state_meta.c.key >= _OUTAGE_ACTION_PREFIX, state_meta.c.key < "harness_outage_action;",
    )

    _CARRY_NOTICE_PREFIX = 'harness_carry_notice:'
    _PENDING_NOTICES = or_(_PENDING_OUTAGE_ACTIONS, and_(
        state_meta.c.key >= _CARRY_NOTICE_PREFIX, state_meta.c.key < 'harness_carry_notice;',
    ))

    def has_pending_outage_action_summaries(self) -> bool:
        with self._sqlite_engine().connect() as reader:
            return reader.scalar(select(state_meta.c.key).where(self._PENDING_NOTICES).limit(1)) is not None

    @staticmethod
    def _enqueue_carry_notice(conn, sender, callback_id, first, kind, prompt, metadata, now):
        from core.scheduled_tasks import resolve_session_id_target
        from storage.background import enqueue_run_in_connection

        target = resolve_session_id_target(sender, _serving_conn=conn)
        enqueue_run_in_connection(conn, {
            'id': callback_id, 'run_type': 'agent_run', 'status': 'queued', 'source_kind': 'callback',
            'source_actor': f'{first}{delivery_store.TURN_CARRY_NOTICE_ACTOR_MARKER}{kind}',
            'parent_run_id': first, 'session_policy': 'existing',
            'session_id': target.session_id, 'legacy_session_key': target.session_key.to_key(),
            'agent_id': target.agent_id, 'agent_name': target.agent_name,
            'agent_backend': target.agent_backend, 'model': target.model, 'reasoning_effort': target.reasoning_effort,
            'prompt': prompt, 'metadata_json': json.dumps(metadata), 'created_at': now, 'updated_at': now,
        })

    def _close_recovered_outage(self, conn: Connection, claim: dict[str, Any]) -> None:
        """Last successful trial, under the terminal writer. Pending actions own their own close."""
        episode, route = claim.get("episode"), claim.get("route")
        if not (isinstance(episode, str) and episode and isinstance(route, list) and len(route) == 2
                and all(isinstance(part, str) and part for part in route)):
            return
        # Seek only this episode's caller keys, not other episodes or done/bad markers.
        prefix = f"{self._OUTAGE_ACTION_PREFIX}{episode}"
        if conn.scalar(select(state_meta.c.key).where(
            state_meta.c.key >= f"{prefix}:", state_meta.c.key < f"{prefix};",
        ).limit(1)) is not None:
            return
        if not delivery_store.outage_episode_busy(conn, episode, tuple(route)):
            delivery_store.close_outage_episode(conn, tuple(route), episode)

    def _record_outage_action_summary(
        self, conn: Connection, session_id: str, turn_id: str, *, run_ids: Iterable[str], retained: Iterable[str] = (),
        admitted: Mapping[str, Any] | None = None,
    ) -> None:
        """Accumulate the episode's Run refs transactionally, without waking the caller yet."""
        from storage.background import definition_owner_session_id
        from storage.resource_access_service import RESOURCE_USER_CONTEXT_METADATA_KEY

        wanted = set(run_ids)
        retained_ids = set(retained)
        if not wanted and not retained_ids:
            return
        rows = conn.execute(select(agent_runs).where(agent_runs.c.id.in_(wanted | retained_ids))).mappings().all()
        by_caller: dict[str, list[str]] = {}
        authority_by_run: dict[str, str] = {}
        retained_by_caller: dict[str, list[str]] = {}
        for row in rows:
            run_id = str(row["id"])
            if row["cancel_requested"] or delivery_store.is_failure_notice_run(row["source_kind"], row["source_actor"]):
                continue
            try:
                metadata = json.loads(row["metadata_json"] or "{}")
            except (TypeError, ValueError):
                metadata = {}
            if not isinstance(metadata, dict) or metadata.get("outage_action_summary"):
                continue
            caller = str(
                row["callback_session_id"]
                or (row["source_actor"] if row["source_kind"] == "agent" else "")
                or (metadata.get("source_session_id") if row["source_kind"] == "callback" else "")
                or definition_owner_session_id(metadata) or session_id
            ).strip()
            if caller == session_id:
                continue  # A Session cannot wake itself about the outage it just hit.
            if run_id in retained_ids:
                retained_by_caller.setdefault(caller, []).append(run_id)
            if run_id in wanted:
                by_caller.setdefault(caller, []).append(run_id)
                # Accepted inputs carry their original immutable authorization;
                # an unknown start still has its Delivery snapshot. A Run's own
                # authority is the fallback used by ordinary carry notices.
                delivery = delivery_store.get_delivery(conn, row["delivery_id"]) if row["delivery_id"] else None
                carried = ((admitted or {}).get(run_id) or {}).get("authority")
                snapshot = delivery_store.admitted_authority((delivery or {}).get("snapshot_json"))
                authority = carried if carried is not None else snapshot
                supplied = authority is not None or RESOURCE_USER_CONTEXT_METADATA_KEY in metadata
                if authority is None:
                    authority = metadata.get(RESOURCE_USER_CONTEXT_METADATA_KEY)
                authority_by_run[run_id] = json.dumps(["remote", authority] if supplied else ["local"], sort_keys=True)
        turn = delivery_store.get_turn(conn, turn_id) or {}
        initial = delivery_store.get_delivery(conn, turn.get("initial_delivery_id")) or {}
        claim = delivery_store.outage_trial_claim(initial, turn_id) or {}
        evidence = json.loads(turn.get("terminal_evidence_json") or "{}")
        route = claim.get("route") or (evidence.get("output_provenance") or {}).get("outage_route")
        if isinstance(route, list) and len(route) == 2:
            route_state = delivery_store.outage_route_state(conn, tuple(route))
        else:
            route, route_state = None, {}
        episode = str(claim.get("episode") or (
            route_state.get("episode") if not route_state.get("closed") else None
        ) or turn_id)
        if route is not None and retained_by_caller:
            delivery_store.record_outage_retained_runs(conn, tuple(route), episode, retained_by_caller)
        for caller, refs in by_caller.items():
            # A late contributor cannot wake a caller a second time or fall back
            # to another notice path. Its original Run still records the outcome.
            for row in rows:
                if row["id"] in refs:
                    metadata = json.loads(row["metadata_json"] or "{}")
                    metadata["outage_action_summary"] = episode
                    conn.execute(update(agent_runs).where(agent_runs.c.id == row["id"]).values(
                        metadata_json=json.dumps(metadata), callback_status="skipped",
                    ))
            entry_key = f"{self._OUTAGE_ACTION_PREFIX}{episode}:{caller}"
            finalized_key = f"harness_outage_action_done:{episode}:{caller}"
            bad_key = f"{self._BAD_OUTAGE_ACTION_PREFIX}{episode}:{caller}"
            if conn.scalar(select(state_meta.c.key).where(state_meta.c.key.in_((finalized_key, bad_key)))):
                continue  # Neither reopen nor create a second waking prompt.
            stored = conn.scalar(select(state_meta.c.value_json).where(state_meta.c.key == entry_key))
            entry = json.loads(stored) if stored else {
                "episode": episode, "route": route, "caller": caller, "run_ids": [], "turn_ids": [],
            }
            entry["run_ids"] = sorted(set(entry["run_ids"]) | set(refs))
            entry["turn_ids"] = sorted(set(entry["turn_ids"]) | {turn_id})
            entry["authorities"] = sorted(set(entry.get("authorities", ())) | {authority_by_run[ref] for ref in refs})
            values = {"value_json": json.dumps(entry), "updated_at": delivery_store.turn_now_iso()}
            if stored is None:
                conn.execute(state_meta.insert().values(key=entry_key, **values))
            else:
                conn.execute(update(state_meta).where(state_meta.c.key == entry_key).values(**values))

    def has_ready_outage_action_summaries(self) -> bool:
        """Busy episodes need neither a flush worker nor its completion wake."""
        return self._outage_action_summaries(probe_only=True)

    def flush_outage_action_summaries(self) -> bool:
        """Atomically close eligible episode summaries into the normal caller Run outbox."""
        return self._outage_action_summaries(probe_only=False)

    def _outage_action_summaries(self, *, probe_only: bool) -> bool:
        from core.scheduled_tasks import UnresolvableSessionTarget, resolve_session_id_target
        from storage.background import enqueue_run_in_connection
        from storage.resource_access_service import RESOURCE_USER_CONTEXT_METADATA_KEY

        from storage.session_archive import ArchiveUnavailable

        def decode(key: str, raw: str) -> tuple[dict[str, Any], list[Any]] | str:
            # Return only fixed reasons for malformed payloads. Storage and
            # target failures must still retry, not quarantine valid work.
            def strings(values: Any) -> bool:
                # SQLite text bindings must be encodable even after JSON unescaping.
                return isinstance(values, list) and bool(values) and all(
                    isinstance(value, str) and value.strip().encode("utf-8") for value in values
                )

            try:
                entry = json.loads(raw)
                if not isinstance(entry, dict) or not strings([entry.get("episode"), entry.get("caller")]):
                    return "invalid episode or caller"
                if key != f"{self._OUTAGE_ACTION_PREFIX}{entry['episode']}:{entry['caller']}":
                    return "episode or caller does not match key"
                route = entry.get("route")
                if "route" not in entry or (route is not None and not (strings(route) and len(route) == 2)):
                    return "invalid route"
                if not all(strings(entry.get(field)) for field in ("turn_ids", "run_ids", "authorities")):
                    return "invalid refs or authorities"
                snapshots = [json.loads(value) for value in entry["authorities"]]
                if not all(isinstance(snapshot, list) for snapshot in snapshots):
                    return "invalid authority snapshot"
                return entry, snapshots[0] if len(snapshots) == 1 else []
            except (ValueError, RecursionError):
                return "invalid JSON or text encoding"

        def ready(conn: Connection, entry: dict[str, Any], busy: dict[str, bool]) -> bool:
            episode = entry["episode"]
            if episode not in busy:
                route = tuple(entry["route"]) if entry["route"] else None
                busy[episode] = delivery_store.outage_episode_busy(conn, episode, route, for_summary=True)
            return not busy[episode] and not any(
                delivery_store.turn_has_unresolved_steer(conn, turn) for turn in entry["turn_ids"]
            )

        with self._sqlite_engine().connect() as reader:
            busy: dict[str, bool] = {}
            pending = select(state_meta.c.key, state_meta.c.value_json).where(self._PENDING_NOTICES)
            keys = []
            retry = getattr(self, '_archive_notice_retry', {})
            with reader.execute(pending) as rows:
                for row in rows:
                    # Do not spin the failure-notice worker on a missing sibling.
                    # Periodic drains and a restart still retry the durable debt.
                    if probe_only and retry.get(row.key, 0) > time.monotonic():
                        continue
                    carry = row.key.startswith(self._CARRY_NOTICE_PREFIX)
                    decoded = None if carry else decode(row.key, row.value_json)
                    if carry or isinstance(decoded, str) or ready(reader, decoded[0], busy):
                        if probe_only:
                            return True
                        keys.append(row.key)
        if not keys:
            return False
        enqueued = False
        quarantined = []
        deferred = {}
        with self._sqlite_engine().begin() as conn:
            reserve_write_lock(conn)
            entries = conn.execute(select(state_meta).where(state_meta.c.key.in_(keys))).mappings().all()
            busy = {}
            for row in entries:
                key = row['key']
                if key.startswith(self._CARRY_NOTICE_PREFIX):
                    # Resolve the current recipient again; keep the originating
                    # principal and callback id. Enqueue and ack in this TX.
                    notice = json.loads(row['value_json'])
                    try:
                        self._enqueue_carry_notice(conn, **notice)
                    except ArchiveUnavailable:
                        deferred[key] = time.monotonic() + 30
                        continue
                    except UnresolvableSessionTarget:
                        pass  # Removed since the settlement.
                    else:
                        enqueued = True
                    conn.execute(state_meta.delete().where(state_meta.c.key == key))
                    continue
                decoded = decode(row["key"], row["value_json"])
                if isinstance(decoded, str):
                    # Rechecked under the writer lock. Preserve the original value for diagnosis.
                    bad_key = row["key"].replace(self._OUTAGE_ACTION_PREFIX, self._BAD_OUTAGE_ACTION_PREFIX, 1)
                    if conn.scalar(select(state_meta.c.key).where(state_meta.c.key == bad_key)):
                        bad_key = f"{bad_key}:{uuid.uuid4().hex}"
                    conn.execute(update(state_meta).where(state_meta.c.key == row["key"]).values(key=bad_key))
                    quarantined.append((row["key"], decoded))
                    continue
                entry, snapshot = decoded
                if not ready(conn, entry, busy):
                    continue
                route = tuple(entry["route"]) if entry["route"] else None
                current = delivery_store.outage_route_state(conn, route) if route is not None else {}
                caller = entry["caller"]
                try:
                    target = resolve_session_id_target(caller, _serving_conn=conn)
                except UnresolvableSessionTarget:
                    target = None  # Archived/removed caller: the original Runs remain the record.
                run_ids = entry["run_ids"]
                # A single wake runs as one principal. Do not promote mixed,
                # missing, or malformed authority to trusted local work.
                authority = snapshot[1] if len(snapshot) == 2 and snapshot[0] == "remote" else None
                if target is not None and run_ids and (snapshot == ["local"] or isinstance(authority, dict) and authority):
                    retained = set((current.get("retained") or {}).get(caller, ())) - set(run_ids)
                    notice_metadata = {"outcome_only": True, "outage_action_run_ids": run_ids}
                    if isinstance(authority, dict):
                        notice_metadata[RESOURCE_USER_CONTEXT_METADATA_KEY] = authority
                    kind = "outageRetainedWithAction" if retained else "outageAction"
                    now = datetime.now(timezone.utc).isoformat()
                    values = {
                        "id": uuid.uuid4().hex[:12], "run_type": "agent_run", "status": "queued",
                        "source_kind": "callback",
                        "source_actor": f"{entry['episode']}:{caller}{delivery_store.OUTAGE_ACTION_ACTOR_SUFFIX}",
                        "parent_run_id": run_ids[0], "session_policy": "existing",
                        "session_id": caller, "legacy_session_key": target.session_key.to_key(),
                        "agent_id": target.agent_id, "agent_name": target.agent_name,
                        "agent_backend": target.agent_backend, "model": target.model,
                        "reasoning_effort": target.reasoning_effort,
                        "prompt": i18n_t(f"harness.turnCarry.{kind}", self._controller_language(), runs=", ".join(run_ids)),
                        "metadata_json": json.dumps(notice_metadata),
                        "created_at": now, "updated_at": now,
                    }
                    try:
                        enqueue_run_in_connection(conn, values)
                    except ArchiveUnavailable:
                        deferred[key] = time.monotonic() + 30
                        continue  # No episode close or done tombstone for this recipient.
                    enqueued = True
                if route is not None:
                    delivery_store.close_outage_episode(conn, route, entry["episode"])
                # Tombstone is outside the pending scan: restart cannot send this episode twice.
                conn.execute(update(state_meta).where(state_meta.c.key == row["key"]).values(
                    key=row["key"].replace(self._OUTAGE_ACTION_PREFIX, "harness_outage_action_done:", 1), value_json="{}",
                ))
        self._archive_notice_retry = deferred
        for key, reason in quarantined:
            logger.warning("Quarantined outage summary %r: %s", key, reason)
        return enqueued

    def _settle_outage_action_runs(self, conn: Connection, turn_id: str, run_ids: Iterable[str]) -> None:
        scheduler = getattr(self.controller, "scheduled_task_service", None)
        store = getattr(getattr(scheduler, "request_store", None), "sqlite_backend", None)
        if not isinstance(store, SQLiteBackgroundTaskStore):
            return
        for run_id in run_ids:
            store.record_run_output(
                run_id, output_id=f"outage-action-required:{turn_id}", text="",
                terminal_status="failed", provenance={"turn_id": turn_id},
                error=i18n_t("harness.run.interrupted.noTerminalResult", self._controller_language()),
                _conn=conn,
            )

    @staticmethod
    def _carry_notice_snippet(text: str, *, max_chars: int = 48) -> str:
        """One sanitized single-line excerpt of the opening words of an input."""
        if not text:
            return ""
        cleaned = "".join(
            " " if (ch in "\n\r\t" or not ch.isprintable()) else ch
            for ch in text
        )
        normalized = " ".join(cleaned.split())
        if not normalized:
            return ""
        if len(normalized) <= max_chars:
            return normalized
        ends = [m.start() for m in re.finditer(r"\s|(?<=[。！？；，、])", normalized[:max_chars])]
        cut = normalized[: ends[-1]].rstrip() if ends and ends[-1] > 0 else normalized[:max_chars].rstrip()
        return f"{cut}…"

    @staticmethod
    def _carry_notice_session_display_name(
        conn: Connection,
        target_session_id: str,
        *,
        language: str,
    ) -> str:
        """Human-readable display name for a Bot or Session, never a raw id."""
        from core.bots import bot_display_name, list_bots_in

        for bot in list_bots_in(conn):
            if bot.session_id == target_session_id:
                name = (bot_display_name(bot.agent, language) or bot.display_name or "").strip()
                if name:
                    return " ".join(name.split())
        row = conn.execute(
            select(agent_sessions.c.title).where(agent_sessions.c.id == target_session_id).limit(1)
        ).first()
        title = " ".join(str((row[0] if row else "") or "").split())
        if title and title != target_session_id and not SessionTurnManager._carry_notice_looks_like_raw_id(title):
            return title
        return ""

    @staticmethod
    def _carry_notice_looks_like_raw_id(value: str) -> bool:
        """Reject opaque ids as human-readable sender labels."""
        token = value.strip()
        if not token or any(ch.isspace() for ch in token):
            return False
        return bool(
            re.fullmatch(
                r"(?:msg|ses|trn|atm|run|task|watch|hook|wh|bot|usr|org|proj)_[A-Za-z0-9._-]+|ses[a-z0-9]{8,}",
                token,
            )
        )

    def _describe_exhausted_carry_input(
        self,
        conn: Connection,
        *,
        session_id: str,
        input_id: str,
        info: Mapping[str, Any] | None,
        run_rows: Mapping[str, Mapping[str, Any]],
        language: str,
    ) -> tuple[bool, str]:
        """Describe one exhausted input for the chat owner without raw ids.

        Returns ``(is_owner_message, formatted_item)``.
        """
        from storage.background import definition_owner_session_id

        snapshot_raw = (info or {}).get("snapshot_json")
        snapshot = delivery_store._json_object(snapshot_raw)
        if not snapshot:
            original_delivery = delivery_store.get_delivery(conn, input_id)
            if original_delivery:
                snapshot = delivery_store._json_object(original_delivery.get("snapshot_json"))
        metadata = delivery_store._json_object(snapshot.get("metadata_json"))
        content = delivery_store._json_object(snapshot.get("content_json"))
        provenance = metadata.get("scheduled_provenance")
        spec = provenance.get("platform_specific") if isinstance(provenance, Mapping) else {}
        if not isinstance(spec, Mapping):
            spec = {}

        raw_text = str(
            snapshot.get("content_text")
            or content.get("text")
            or (info or {}).get("dispatch_text")
            or ""
        )
        if not raw_text.strip():
            msg_row = conn.execute(
                select(messages.c.content_text, messages.c.content_json)
                .where(messages.c.id == input_id, messages.c.session_id == session_id)
                .limit(1)
            ).mappings().first()
            if msg_row:
                msg_content = delivery_store._json_object(msg_row.get("content_json"))
                raw_text = str(msg_row.get("content_text") or msg_content.get("text") or "")

        im_origin = spec.get("im_origin") if isinstance(spec.get("im_origin"), Mapping) else None
        if im_origin is not None and raw_text:
            # Strip leading quote marker if dispatch_text was the only available text.
            if not (snapshot.get("content_text") or content.get("text")) and raw_text.startswith("> "):
                raw_text = raw_text[2:]
        snippet = self._carry_notice_snippet(raw_text)

        source = str(snapshot.get("source") or "")
        msg_type = str(snapshot.get("type") or "")
        author = str(snapshot.get("author") or "")
        is_owner = (
            (source != "harness" and msg_type != "harness" and author == "user")
            or snapshot.get("author_name") == "show_intent"
        )
        if is_owner:
            sender_label = i18n_t("harness.turnCarry.senderYou", language)
        elif im_origin is not None:
            from core.agent_input import im_name

            raw_im_name = im_name(im_origin.get("sender_name"))
            sender_id = str(im_origin.get("sender_id") or "").strip()
            if raw_im_name and raw_im_name != sender_id and not self._carry_notice_looks_like_raw_id(raw_im_name):
                sender_label = raw_im_name
            else:
                platform_key = str(im_origin.get("platform") or "").strip()
                platform_label = (
                    i18n_t(f"harness.notice.platform.{platform_key}", language)
                    if platform_key in {"slack", "discord", "telegram", "lark", "wechat"}
                    else ""
                )
                sender_label = platform_label or i18n_t("harness.turnCarry.senderBackground", language)
        else:
            trigger = str(spec.get("task_trigger_kind") or "").strip()
            def_name = " ".join(str(spec.get("task_definition_name") or "").split())
            if self._carry_notice_looks_like_raw_id(def_name):
                def_name = ""
            sender_label = ""
            if trigger == "scheduled":
                kind_label = i18n_t("harness.turnCarry.senderScheduledTask", language)
                sender_label = f"{kind_label} ({def_name})" if def_name else kind_label
            elif trigger == "watch":
                kind_label = i18n_t("harness.turnCarry.senderWatch", language)
                sender_label = f"{kind_label} ({def_name})" if def_name else kind_label
            elif trigger == "webhook":
                kind_label = i18n_t("harness.turnCarry.senderWebhook", language)
                sender_label = f"{kind_label} ({def_name})" if def_name else kind_label
            elif trigger == "hook":
                kind_label = i18n_t("harness.turnCarry.senderHook", language)
                sender_label = f"{kind_label} ({def_name})" if def_name else kind_label
            else:
                source_title = " ".join(str(spec.get("source_session_title") or "").split())
                source_kind = str(spec.get("source_kind") or "").strip()
                source_actor = str(spec.get("source_actor") or "").strip()
                sender_session_id = str(
                    spec.get("source_session_id")
                    or (source_actor if source_kind == "agent" else "")
                    or spec.get("callback_session_id")
                    or ""
                ).strip()
                if not sender_session_id:
                    for run_id in (info or {}).get("run_ids") or ():
                        run = run_rows.get(run_id)
                        if not run:
                            continue
                        try:
                            run_meta = json.loads(run["metadata_json"] or "{}")
                        except (TypeError, ValueError):
                            run_meta = {}
                        if not isinstance(run_meta, dict):
                            run_meta = {}
                        candidate = str(
                            run["callback_session_id"]
                            or (run["source_actor"] if run["source_kind"] == "agent" else "")
                            or (run_meta.get("source_session_id") if run["source_kind"] == "callback" else "")
                            or definition_owner_session_id(run_meta)
                            or ""
                        ).strip()
                        if candidate:
                            sender_session_id = candidate
                            break
                if sender_session_id:
                    sender_label = self._carry_notice_session_display_name(
                        conn, sender_session_id, language=language,
                    )
                if (
                    not sender_label
                    and source_title
                    and source_title != sender_session_id
                    and not self._carry_notice_looks_like_raw_id(source_title)
                ):
                    sender_label = source_title
                if not sender_label:
                    sender_label = (
                        i18n_t("harness.turnCarry.senderAnotherSession", language)
                        if (sender_session_id or trigger == "agent_run")
                        else i18n_t("harness.turnCarry.senderBackground", language)
                    )

        if snippet:
            rendered = i18n_t(
                "harness.turnCarry.exhaustedItem",
                language,
                sender=sender_label,
                snippet=snippet,
            )
        else:
            rendered = i18n_t(
                "harness.turnCarry.exhaustedItemNoSnippet",
                language,
                sender=sender_label,
            )
        return is_owner, rendered

    def _record_turn_carry_notices(
        self, conn: Connection, session_id: str, turn_id: str, settled: dict[str, Any],
    ) -> None:
        """In the terminal transaction, so each notice is written exactly once.

        A Harness input whose carry budget is spent returns to its sender's Session
        as that run's failure callback, with no line in the person's chat. Any
        remaining exhausted input that stays in the chat names who sent it and its
        first words — never a raw id — and asks the person to resend only their own
        messages. Each sender is told once, with its own inputs only: that its input
        waits behind a failing model (parked), or that it will not be retried
        (exhausted). A notice is itself never a cause of another notice, nor new
        work that releases parked inputs.
        """
        action_run_ids = settled.get("outage_runs", ())
        self._record_outage_action_summary(
            conn, session_id, turn_id, run_ids=action_run_ids,
            retained=settled.get("outage_retained_run_ids", ()), admitted=settled.get("outage_runs"),
        )
        self._settle_outage_action_runs(conn, turn_id, action_run_ids)
        from core.scheduled_tasks_models import AGENT_RUN_NO_REPLY_METADATA_KEY
        from storage.background import definition_owner_session_id
        from storage.resource_access_service import RESOURCE_USER_CONTEXT_METADATA_KEY

        runs_by_kind = {
            "parked": dict(settled.get("parked_runs") or {}),
            "exhausted": dict(settled.get("exhausted_runs") or {}),
        }
        rows = {
            str(run["id"]): run
            for run in conn.execute(
                select(
                    agent_runs.c.id, agent_runs.c.callback_session_id, agent_runs.c.metadata_json,
                    agent_runs.c.source_kind, agent_runs.c.source_actor,
                ).where(agent_runs.c.id.in_([run_id for runs in runs_by_kind.values() for run_id in runs]))
            ).mappings().all()
        } if any(runs_by_kind.values()) else {}
        # An internal notice is never named to anyone as something to resend.
        notice_inputs = {
            entry["input"] for runs in runs_by_kind.values() for run_id, entry in runs.items()
            if run_id in rows and delivery_store.is_failure_notice_run(rows[run_id]["source_kind"], rows[run_id]["source_actor"])
        }
        # One notice per kind, sender and authority: a notice never carries more
        # authority, or names more inputs, than each Run it answers (#4010 review).
        owed: dict[tuple[str, str, str], dict[str, Any]] = {}
        exhausted_details = settled.get("exhausted_inputs") or {}
        skipped_callbacks = []
        for kind, runs in runs_by_kind.items():
            for run_id, carried in runs.items():
                input_id = carried["input"]
                run = rows.get(run_id)
                if run is None or delivery_store.is_failure_notice_run(run["source_kind"], run["source_actor"]):
                    continue
                try:
                    run_metadata = json.loads(run["metadata_json"] or "{}")
                except (TypeError, ValueError):
                    run_metadata = {}
                if not isinstance(run_metadata, dict):
                    run_metadata = {}
                # A continued steer was already worked on. Even FYIs have a failure callback.
                if kind == 'exhausted' and exhausted_details.get(input_id, {}).get('callback_only'):
                    if not str(run['callback_session_id'] or '').strip():
                        continue
                    if run_metadata.get(AGENT_RUN_NO_REPLY_METADATA_KEY) is True:
                        skipped_callbacks.append(run_id)
                        continue
                # Who waits on it: the failure-callback target, else the Session that
                # sent it: an Agent Run's actor, a callback's source Session, or the
                # Session that created the Task or Watch.
                sender = str(
                    run["callback_session_id"]
                    or (run["source_actor"] if run["source_kind"] == "agent" else "")
                    or (run_metadata.get("source_session_id") if run["source_kind"] == "callback" else "")
                    or definition_owner_session_id(run_metadata)
                    or ""
                ).strip()
                if not sender or sender == session_id:
                    continue
                # The authority the input was admitted with (a scheduled Task's Run
                # does not keep it), else its Run's own (#4010 review).
                authority = carried.get("authority") or run_metadata.get(RESOURCE_USER_CONTEXT_METADATA_KEY)
                authority = authority if isinstance(authority, dict) else None
                key = (kind, sender, json.dumps(authority, sort_keys=True))
                entry = owed.setdefault(key, {"run_ids": [], "inputs": [], "authority": authority})
                entry["run_ids"].append(run_id)
                entry["inputs"].append(input_id)

        if skipped_callbacks:
            # Otherwise the generic callback drain would still wake every sender after settlement.
            now = datetime.now(timezone.utc).isoformat()
            conn.execute(update(agent_runs).where(
                agent_runs.c.id.in_(skipped_callbacks),
                or_(agent_runs.c.callback_status.is_(None), agent_runs.c.callback_status.notin_(("sent", "skipped"))),
            ).values(callback_status="skipped", callback_error=None, callback_completed_at=now, updated_at=now))

        routed_exhausted_inputs: set[str] = set()
        if owed:
            from core.scheduled_tasks import UnresolvableSessionTarget
            from storage.session_archive import ArchiveUnavailable

            now = datetime.now(timezone.utc).isoformat()
            for (kind, sender, _authority_key), entry in owed.items():
                if kind == "parked":
                    inputs = ", ".join(dict.fromkeys(entry["inputs"]))
                    prompt = f"{delivery_store.TURN_CARRY_PARKED_NOTICE}\n{inputs}"
                else:
                    callback_items: list[str] = []
                    for inp_id in dict.fromkeys(entry["inputs"]):
                        info = exhausted_details.get(inp_id) or {}
                        snap = delivery_store._json_object(info.get("snapshot_json"))
                        snap_content = delivery_store._json_object(snap.get("content_json"))
                        raw = str(snap.get("content_text") or snap_content.get("text") or info.get("dispatch_text") or "")
                        excerpt = self._carry_notice_snippet(raw)
                        if excerpt:
                            callback_items.append(f'"{excerpt}"')
                    if callback_items:
                        template = (
                            delivery_store.TURN_CARRY_EXHAUSTED_NOTICE_PLURAL
                            if len(callback_items) > 1
                            else delivery_store.TURN_CARRY_EXHAUSTED_NOTICE
                        )
                        prompt = template.format(inputs=", ".join(callback_items))
                    else:
                        prompt = delivery_store.TURN_CARRY_EXHAUSTED_NOTICE_NO_SNIPPET
                metadata: dict[str, Any] = {"source_session_id": session_id, "turn_carry_run_ids": entry["run_ids"]}
                if entry["authority"] is not None:
                    metadata[RESOURCE_USER_CONTEXT_METADATA_KEY] = entry["authority"]
                first = entry["run_ids"][0]
                callback_run_id = uuid.uuid4().hex[:12]
                notice = dict(sender=sender, callback_id=callback_run_id, first=first, kind=kind,
                              prompt=prompt, metadata=metadata, now=now)
                try:
                    self._enqueue_carry_notice(conn, **notice)
                except UnresolvableSessionTarget:
                    continue
                except ArchiveUnavailable:
                    # This outbox owns the callback now, not the generic drain.
                    conn.execute(state_meta.insert().values(key=self._CARRY_NOTICE_PREFIX + callback_run_id,
                                                            value_json=json.dumps(notice), updated_at=now))
                if kind == "exhausted":
                    routed_exhausted_inputs.update(entry["inputs"])
                    # Mark each parent Run's callback as delivered so the turn's
                    # generic failure callback does not duplicate this exhausted callback.
                    conn.execute(
                        update(agent_runs)
                        .where(
                            agent_runs.c.id.in_(entry["run_ids"]),
                            agent_runs.c.callback_session_id.is_not(None),
                            agent_runs.c.callback_session_id != "",
                            or_(
                                agent_runs.c.callback_status.is_(None),
                                agent_runs.c.callback_status.notin_(("sent", "skipped")),
                            ),
                        )
                        .values(
                            callback_status="sent",
                            callback_error=None,
                            callback_run_id=callback_run_id,
                            callback_completed_at=now,
                            updated_at=now,
                        )
                    )

        # An exhausted Harness input that belongs to another sender Session (even if
        # that Session is archived/unresolvable) is never dumped into this person's
        # chat as something for them to resend. Inputs owned by this same Session
        # (e.g. a Task/Watch created in and targeting this Session) or with no sender
        # Session remain eligible for the labelled chat notice.
        harness_session_inputs: set[str] = set()
        for run_id, carried in runs_by_kind["exhausted"].items():
            run = rows.get(run_id)
            if run is None or delivery_store.is_failure_notice_run(run["source_kind"], run["source_actor"]):
                continue
            try:
                run_meta = json.loads(run["metadata_json"] or "{}")
            except (TypeError, ValueError):
                run_meta = {}
            if not isinstance(run_meta, dict):
                run_meta = {}
            sender = str(
                run["callback_session_id"]
                or (run["source_actor"] if run["source_kind"] == "agent" else "")
                or (run_meta.get("source_session_id") if run["source_kind"] == "callback" else "")
                or definition_owner_session_id(run_meta)
                or ""
            ).strip()
            if sender and sender != session_id:
                harness_session_inputs.add(carried["input"])

        exhausted = [
            input_id for input_id in dict.fromkeys(settled.get("exhausted_input_ids") or [])
            if input_id not in notice_inputs
            and not exhausted_details.get(input_id, {}).get('callback_only')
            and input_id not in routed_exhausted_inputs
            and input_id not in harness_session_inputs
        ]
        if exhausted:
            language = self._controller_language()
            described = [
                self._describe_exhausted_carry_input(
                    conn,
                    session_id=session_id,
                    input_id=input_id,
                    info=exhausted_details.get(input_id),
                    run_rows=rows,
                    language=language,
                )
                for input_id in exhausted
            ]
            has_owner = any(is_owner for is_owner, _ in described)
            has_other = any(not is_owner for is_owner, _ in described)
            if has_owner and has_other:
                key = "harness.turnCarry.exhaustedMixed"
            elif has_owner:
                key = "harness.turnCarry.exhausted"
            else:
                key = "harness.turnCarry.exhaustedOther"
            sep = i18n_t("modelHub.hostedTools.listSeparator", language)
            formatted_inputs = sep.join(item for _, item in described)
            scope_id = conn.execute(
                select(agent_sessions.c.scope_id).where(agent_sessions.c.id == session_id)
            ).scalar_one_or_none()
            messages_service.append(
                conn, scope_id=scope_id, session_id=session_id, platform="avibe", author="agent",
                source="agent", message_type="notify",
                text=i18n_t(key, language, inputs=formatted_inputs),
                metadata={"event": "turn_carry_exhausted", "turn_id": turn_id, "input_ids": exhausted},
            )
            message_revisions.clear_head(conn, session_id, notice=True)

    @staticmethod
    def _apply_accepted_steer_receipts(
        conn: Connection,
        turn_id: str,
        accepted_steers: Mapping[tuple[str, str], dict[str, Any]] | None,
    ) -> None:
        if not accepted_steers:
            return
        for (delivery_id, attempt_id), receipt in accepted_steers.items():
            delivery = delivery_store.get_delivery(conn, delivery_id)
            if (
                delivery is not None
                and delivery.get("current_attempt_id") == attempt_id
                and delivery.get("current_target_turn_id") == turn_id
            ):
                delivery_store.mark_attempt_receipt_batch(
                    conn,
                    leader_delivery_id=delivery_id,
                    outcome="accepted",
                    receipt=receipt,
                )

    def _persist_accepted_steer_fences(
        self,
        turn_id: str,
        accepted_steers: Mapping[tuple[str, str], dict[str, Any]],
    ) -> None:
        if not accepted_steers:
            return
        with self._sqlite_engine().begin() as conn:
            reserve_write_lock(conn)
            self._apply_accepted_steer_receipts(conn, turn_id, accepted_steers)

    def _publish_terminalize_effects(
        self,
        *,
        turn_id: str,
        owner_session_id: str,
        result: dict[str, Any],
        materialized_id: str | None,
        successors: tuple[str, ...] = (),
        requeued_input: bool,
        status_changed: bool,
        projected_status: str | None,
    ) -> None:
        if materialized_id:
            # Before the queue without these words and the end of the Turn, or they stand nowhere for a moment.
            self._publish_materialized_delivery_sync(materialized_id, *successors)
        if result.get("changed"):
            self._unknown_interrupts.discard(turn_id)
            self._unwritten_acceptances.discard(turn_id)
            self._handed_unrecorded.pop(turn_id, None)
            if (note := self._early_stops.get(turn_id)) and note.task and note.task.done():
                self._forget_early_stop(turn_id)
            if result.get("retired_quota_owner"):
                quota_notices.publish(self._sqlite_engine(), result["retired_quota_owner"])
            if result.get("quota_owner"):
                quota_notices.publish(self._sqlite_engine(), result["quota_owner"], joined=True)
                quota.try_wake(self.controller, turn_id=turn_id)
            if prompt := result.get("browser_wait_prompt"):
                from core.inbox_events import bus

                bus.publish("message.new", prompt)
            if requeued_input:
                self._publish_queue_update(owner_session_id)
            self._publish_terminal_inbox_update(owner_session_id)
            waiting = self._restart_recovery_wakes.get(owner_session_id)
            if waiting is not None:
                with suppress(RuntimeError):  # its loop has closed
                    waiting[0].call_soon_threadsafe(waiting[1].set)
        if status_changed and projected_status is not None:
            from core.inbox_events import bus

            bus.publish(
                "session.status",
                {"session_id": owner_session_id, "agent_status": projected_status},
            )

    @staticmethod
    def _terminal_run_start_outcome(
        conn: Connection, turn: dict[str, Any], initial_batch: list[dict[str, Any]],
        *, restart: bool,
    ) -> tuple[str, str | None] | None:
        """Recheck under the writer. Acceptance and a terminal Run result are separate facts."""
        runs = conn.execute(
            select(
                agent_runs.c.status, agent_runs.c.cancel_requested, agent_runs.c.started_at,
                (func.trim(agent_runs.c.result_text) != "").label("has_output"),
            ).where(agent_runs.c.delivery_id.in_([row["id"] for row in initial_batch]))
        ).all()
        statuses = {normalize_run_status(run.status) for run in runs}
        live = statuses <= {"queued", "running"} and not any(run.cancel_requested for run in runs)
        if not runs or (live and not restart):
            return ("restart_unknown_start", None) if restart else None
        executed = delivery_store.turn_has_native_output(conn, turn["id"]) or any(
            run.has_output or (run.started_at and normalize_run_status(run.status) == "succeeded") for run in runs
        )
        if executed:
            # A batch has one native outcome. A pending cancel or conflicting
            # participant results cannot tell us what that outcome was.
            if len(statuses) == 1:
                outcome = {"succeeded": "completed", "failed": "failed", "canceled": "canceled"}.get(next(iter(statuses)))
                if outcome:
                    return outcome, "agent_run_terminal"
            if restart:
                # No runtime can still finish this accepted batch. Settle only
                # outstanding Runs; a pending Stop is not a successful result.
                if statuses == {"running"} and all(run.cancel_requested for run in runs):
                    return "canceled", SETTLED_BY_STOPPED
                return "failed", SETTLED_BY_NO_TERMINAL_RESULT
        elif not live and turn.get("start_receipt_outcome") is None and statuses <= {"queued", "running", "failed", "canceled"}:
            # Only the absence of the dispatch fence proves prewrite here.
            # started_at is set at claim and a Stop can be pending on either side.
            return "not_written", None
        # Without execution proof keep the existing bounded restart policy.
        return ("restart_unknown_start", None) if restart else None

    @track_read_op("terminal_tx")
    def _run_terminalize_transaction(
        self,
        *,
        turn_id: str,
        outcome: str,
        settled_by: str | None,
        evidence_kind: str,
        evidence: dict[str, Any] | None,
        expected_start_attempt_id: str | None,
        replay_unknown_start: bool,
        abandon_unaccepted_start: bool,
        forced_retire_ids: set[str],
        retire_unwritten_attempt_outcome: str,
        resume_successors: bool,
        start_owner: _RuntimeStartOwner,
        try_write_lock: bool,
        accepted_steers: Mapping[tuple[str, str], dict[str, Any]] | None,
    ) -> _TerminalizeTxResult:
        result: dict[str, Any]
        materialized_id: str | None = None
        successors: tuple[str, ...] = ()
        terminal_run_ids: list[str] = []
        terminal_turn_snapshot: dict[str, Any] | None = None
        projected_status: str | None = None
        status_changed = False
        replayed_unknown_start = False
        unknown_start_exhausted = False
        retired_quota_owner = None
        unknown_start_run_ids: list[str] = []
        requeued_input = False
        start_deferred = False
        linked_activation_deferred = False
        claimed_successor_was_linked = False
        voice_owner = getattr(self.controller, "device_sessions", None)
        voice_token = None
        with run_update_event_transaction(self._sqlite_engine()) as conn:
            if try_write_lock:
                if not _try_reserve_write_lock(conn):
                    return _TerminalizeTxResult(
                        result={"changed": False, "contended": True, "defer_queue_resume": True},
                        contended=True,
                    )
            else:
                reserve_write_lock(conn)
            self._apply_accepted_steer_receipts(conn, turn_id, accepted_steers)
            turn = delivery_store.get_turn(conn, turn_id)
            if (
                turn is None
                or turn["state"] == "terminal"
                or (
                    expected_start_attempt_id is not None
                    and turn.get("start_attempt_id") != expected_start_attempt_id
                )
            ):
                result = {
                    "changed": False,
                    "successor_turn_id": None,
                    "delivery_id": None,
                    "defer_queue_resume": False,
                }
            else:
                waiting_owner = opencode_owner.waiting(turn)
                if waiting_owner:
                    if evidence_kind not in {"opencode_owner_ended", "opencode_owner_abandoned"}:
                        return _TerminalizeTxResult(result={"changed": False, "defer_queue_resume": True})
                    if not opencode_owner.release(conn, waiting_owner, isolate=evidence_kind == "opencode_owner_abandoned"):
                        return _TerminalizeTxResult(result={"changed": False, "defer_queue_resume": True})
                if outcome not in {"completed", "failed", "canceled", "not_written"}:
                    raise ValueError(f"invalid semantic Turn outcome: {outcome}")
                session_id = str(turn["session_id"])
                session_status = conn.execute(
                    select(agent_sessions.c.status).where(agent_sessions.c.id == session_id)
                ).scalar_one_or_none()
                initial_batch = delivery_store.initial_deliveries_for_turn(conn, turn_id)
                failed_topic = None
                if evidence_kind in {
                    "agent_run_terminal_before_native_dispatch", "terminal_run_before_native_dispatch", "restart_unknown_start",
                }:
                    if (
                        turn["state"] != "starting" or not initial_batch
                        or any(row["state"] != "claimed" for row in initial_batch)
                    ):
                        return _TerminalizeTxResult(result={"changed": False, "defer_queue_resume": True})
                    resolved = self._terminal_run_start_outcome(
                        conn, turn, initial_batch, restart=evidence_kind == "restart_unknown_start",
                    )
                    if resolved is None:
                        return _TerminalizeTxResult(result={"changed": False, "defer_queue_resume": True})
                    resolved_outcome, resolved_by = resolved
                    if resolved_by is not None:
                        # Native acceptance may have lost its write lock. Bind in
                        # this transaction so terminal_proof materializes exactly once.
                        bound = delivery_store.bind_native_start(
                            conn, turn_id, expected_version=int(turn["version"]),
                            runtime_key=None, runtime_turn_id=None, native_turn_id=None,
                        )
                        if bound is None:
                            return _TerminalizeTxResult(result={"changed": False, "defer_queue_resume": True})
                        turn, outcome, settled_by = bound, resolved_outcome, resolved_by
                        evidence_kind, evidence = "agent_run_terminal_after_native_dispatch", None
                if evidence_kind == "quota_run_stop_before_fence":
                    from storage.quota_callers import participants

                    if (turn["state"] != "starting" or turn["start_receipt_outcome"] is not None
                            or not initial_batch or not delivery_store.is_quota_row(initial_batch[0])
                            or (evidence or {}).get("run_id") not in participants(initial_batch[0]).values()):
                        return _TerminalizeTxResult(result={"changed": False, "defer_queue_resume": True})
                unknown_start_reconciliation = bool(
                    replay_unknown_start
                    and outcome == "failed"
                    and initial_batch
                    and all(row["state"] == "claimed" for row in initial_batch)
                    and turn.get("start_receipt_outcome") == "unknown"
                )
                abandoned_start = bool(
                    abandon_unaccepted_start
                    # A disable cancels an unresolved start; a refresh fails it.
                    and outcome in {"failed", "canceled"}
                    and initial_batch
                    and all(row["state"] == "claimed" for row in initial_batch)
                    and turn.get("start_receipt_outcome") != "accepted"
                )
                if (
                    initial_batch
                    and all(row["state"] == "claimed" for row in initial_batch)
                    and outcome != "not_written"
                    and turn.get("start_receipt_outcome") != "accepted"
                    and not unknown_start_reconciliation
                    and not abandoned_start
                ):
                    return _TerminalizeTxResult(
                        result={
                            "changed": False,
                            "successor_turn_id": None,
                            "delivery_id": None,
                            "defer_queue_resume": True,
                            "reason": "start_acceptance_unproven",
                        },
                        start_acceptance_unproven=True,
                    )
                # Only after the settlement guards: a deferred terminal must
                # not consume the pinned wait without publishing its notice.
                # Some adapters emit the stopped end inside handle_stop. That
                # end proves the stop itself; waiting for the call can deadlock.
                note = None
                if outcome == "canceled" and settled_by == SETTLED_BY_STOPPED:
                    note = self._signaling_stops.get(turn_id)
                note = note or self._early_stops.get(turn_id)
                if note and note.matches(turn):
                    from storage.message_revisions import rollback_guard
                    from storage.quota_callers import PERSON

                    # A failed savepoint can also have rolled back the outer
                    # writer. Never continue settlement on that stale snapshot.
                    lost_write = rollback_guard(conn)
                    if evidence and "quota_cut" in evidence:
                        evidence = {k: v for k, v in evidence.items() if k != "quota_cut"}
                    try:
                        with conn.begin_nested():
                            updated = None
                            if turn["control_mode"] == "replace":
                                updated = self._supersede_replacement(conn, turn)
                            # A retry can land its terminal before its personal
                            # receipt. Attribute that fresh signal, not a join.
                            if note.signaled and turn["control_state"] in {"reconciling", "interrupting"}:
                                updated = delivery_store.cas_turn(
                                    conn, turn_id, expected_version=(updated or turn)["version"],
                                    expected_states=(turn["state"],), values={"control_receipt_json": '{"origin":"person_stop"}'},
                                )
                            elif not turn["control_mode"]:
                                updated = delivery_store.cas_turn(
                                    conn, turn_id, expected_version=turn["version"], expected_states=(turn["state"],),
                                    values={"control_mode": "stop_only", "control_state": "waiting_terminal",
                                            "control_attempt_id": delivery_store.new_attempt_id(),
                                            "control_receipt_outcome": "accepted",
                                            "control_receipt_json": '{"origin":"person_stop"}'},
                                )
                        turn = updated or turn
                    except Exception:
                        if lost_write():
                            raise
                        logger.warning("Could not apply early Stop control for Turn=%s", turn_id)
                    if note.wait_id:
                        try:
                            with conn.begin_nested():
                                wait = quota.pending(conn, session_id)
                                retired = (wait and wait["state"] == "queued" and note.matches_wait(wait)
                                           and self._retire_delivery_not_written(
                                               conn, session_id, wait["id"], reason="quota_continuation_stopped",
                                               stopped_by=PERSON,
                                           ))
                            if retired:
                                retired_quota_owner = note.wait_id
                        except Exception:
                            if lost_write():
                                raise
                            logger.warning("Could not retire early Stop wait for Turn=%s", turn_id)
                if initial_batch and all(row["state"] == "claimed" for row in initial_batch):
                    if abandoned_start:
                        for initial in initial_batch:
                            # A possibly written start is unsafe to replay. Publish
                            # the same queue refresh as for a runnable input so an
                            # open conversation sees the unconfirmed item, too.
                            unconfirmed = settled_by == SETTLED_BY_STOPPED and delivery_store.person_input(conn, initial)
                            requeued_input = requeued_input or unconfirmed
                            retired = self._record_definitive_delivery_attempt(
                                conn,
                                str(initial["id"]),
                                user_canceled=settled_by in (SETTLED_BY_STOPPED, SETTLED_BY_BACKEND_DISABLED),
                                expected_version=int(initial["version"]),
                                expected_states=("claimed",),
                                outcome=delivery_store.START_UNCONFIRMED if unconfirmed else "backend_refresh_failed",
                                next_state="retired",
                                receipt={"kind": evidence_kind, **(evidence or {})},
                            )
                            if retired is None:
                                raise RuntimeError(
                                    "terminal settlement lost an unresolved start Delivery"
                                )
                    elif unknown_start_reconciliation:
                        run_rows = []
                        run_ids = list(
                            dict.fromkeys(
                                run_id
                                for initial in initial_batch
                                for run_id in delivery_store.agent_run_ids_for_delivery(
                                    conn, initial
                                )
                            )
                        )
                        if run_ids:
                            run_rows = list(
                                conn.execute(
                                    select(
                                        agent_runs.c.id, agent_runs.c.run_type, agent_runs.c.metadata_json,
                                        agent_runs.c.status,
                                        agent_runs.c.cancel_requested,
                                    ).where(agent_runs.c.id.in_(run_ids))
                                ).mappings()
                            )
                        watch_reports = [row["id"] for row in run_rows if _is_watch_report_row(row)]
                        run_can_replay = len(run_rows) == len(run_ids) and all(
                            not bool(row["cancel_requested"])
                            and normalize_run_status(row["status"]) in {"queued", "running"}
                            for row in run_rows
                        )
                        held_trial = any(delivery_store.no_automatic_unknown_start_replay(initial, turn_id) for initial in initial_batch)
                        replayed_unknown_start = bool(
                            not held_trial and not watch_reports
                            and session_status == "active"
                            and not turn.get("control_mode")
                            and run_can_replay
                            and _start_replay_count(initial_batch)
                            < _MAX_AUTOMATIC_UNKNOWN_START_REPLAYS
                        )
                        unknown_start_exhausted = not replayed_unknown_start
                        unknown_start_run_ids = run_ids
                        if held_trial:
                            self._record_outage_action_summary(conn, session_id, turn_id, run_ids=run_ids)
                            self._settle_outage_action_runs(conn, turn_id, run_ids)
                        next_state = "queued" if replayed_unknown_start else "retired"
                        attempt_outcome = (
                            "restart_replayed" if replayed_unknown_start
                            else "outage_trial_acceptance_unknown" if held_trial
                            else "restart_retry_exhausted"
                        )
                        for initial in initial_batch:
                            reconciled = self._record_definitive_delivery_attempt(
                                conn,
                                str(initial["id"]),
                                expected_version=int(initial["version"]),
                                expected_states=("claimed",),
                                outcome=attempt_outcome,
                                next_state=next_state,
                                next_priority=str(initial["priority"]),
                                receipt={"kind": evidence_kind, **(evidence or {})},
                            )
                            if reconciled is None:
                                raise RuntimeError(
                                    "unknown start recovery lost a Delivery batch CAS"
                                )
                    elif outcome == "not_written":
                        # An existing control owns the Stop, not a later caller joining it.
                        stop = evidence or {}
                        origin = delivery_store.person_stop_origin(turn) if turn.get("control_mode") else stop
                        person_stop = origin.get("origin") == "person_stop"
                        if (initial_batch and delivery_store.is_quota_row(initial_batch[0])
                                and settled_by == SETTLED_BY_STOPPED):
                            from storage.quota_callers import PERSON, stop_outcomes

                            actor = PERSON if person_stop else origin.get("stopped_by")
                            stop_outcomes(conn, initial_batch[0], inline_return=stop.get("inline_return"), stopped_by=actor)
                        for initial in initial_batch:
                            receipt = {"kind": evidence_kind, **(evidence or {})}
                            if receipt.get("until_a_model") and not delivery_store.sent_by_person(conn, initial):
                                # Only his own words. Nobody wants every missed round of a Task on the day a model comes.
                                del receipt["until_a_model"]
                            if (
                                evidence_kind == "definitive_prewrite_failure"
                                and receipt.get("reason") == SETTLED_BY_NO_TERMINAL_RESULT
                                and delivery_store.consecutive_prewrite_start_failures(initial) + 1
                                >= _MAX_PREWRITE_START_ATTEMPTS
                            ):
                                # Batch membership does not transfer one input's
                                # exhausted retry budget to newer inputs.
                                receipt["requires_explicit_retry"] = True
                            # Only a person's Stop takes their proven unwritten input out of automatic replay.
                            stopped_person = (
                                settled_by == SETTLED_BY_STOPPED and receipt.get("retire_input") is not True
                                and delivery_store.person_input(conn, initial)
                            )
                            unsent = person_stop and stopped_person and session_status == "active"
                            unseen = delivery_store.for_the_agent_alone(initial)  # Nobody could try it again or take it away.
                            retire_unwritten = unsent or (str(initial["id"]) in forced_retire_ids and not stopped_person) or (
                                settled_by == SETTLED_BY_STOPPED and (unseen or delivery_store.is_quota_row(initial))
                            )
                            if retire_unwritten and settled_by == "remote_authorization_denied":
                                reason = receipt["denials"].get(str(initial["id"]), settled_by)
                                self._fail_unaccepted_reports(conn, initial, reason)
                            owned_run_terminal = False
                            run_ids = (
                                []
                                if retire_unwritten
                                else delivery_store.agent_run_ids_for_delivery(conn, initial)
                            )
                            if run_ids:
                                run_rows = list(
                                    conn.execute(
                                        select(
                                            agent_runs.c.status, agent_runs.c.run_type, agent_runs.c.metadata_json,
                                            agent_runs.c.cancel_requested,
                                        ).where(
                                            agent_runs.c.id.in_(run_ids)
                                        )
                                    ).mappings()
                                )
                                owned_run_terminal = bool(
                                    run_rows
                                    and all(
                                        bool(row["cancel_requested"])
                                        or normalize_run_status(row["status"])
                                        not in {"queued", "running"}
                                        for row in run_rows
                                    )
                                )
                            # An automatic report has no person to press Retry.
                            report_exhausted = unseen and receipt.get("requires_explicit_retry") is True or bool(
                                run_ids and receipt.get("requires_explicit_retry")
                                and any(_is_watch_report_row(row) for row in run_rows)
                            )
                            # The partner has one queue. A held message would stop its other rooms, where nobody
                            # sees it, so a topic's goes back to him unsent, and the main chat says so.
                            topic_exhausted = (receipt.get("requires_explicit_retry") is True
                                               and initial["id"].startswith(delivery_store.TOPIC_INPUT))
                            if (topic_exhausted and evidence_kind == "definitive_prewrite_failure"
                                    and settled_by != SETTLED_BY_STOPPED and not person_stop and not retire_unwritten
                                    and session_status == "active"):
                                failed_topic = initial
                            next_state = "queued"
                            if retire_unwritten or session_status != "active" or owned_run_terminal or report_exhausted or topic_exhausted:
                                next_state = "retired"
                            attempt_outcome = "canceled" if unsent else retire_unwritten_attempt_outcome
                            definitive = self._record_definitive_delivery_attempt(
                                conn,
                                str(initial["id"]),
                                user_canceled=retire_unwritten and attempt_outcome == "canceled",
                                unsent=unsent or topic_exhausted or receipt.get("unsent") is True,
                                expected_version=int(initial["version"]),
                                expected_states=("claimed",),
                                outcome=attempt_outcome if retire_unwritten else "not_written",
                                next_state=next_state,
                                next_priority="p1" if stopped_person else "p3",
                                receipt=receipt,
                            )
                            if definitive is None:
                                raise RuntimeError(
                                    "terminal no-write evidence lost a Delivery batch CAS"
                                )
                            if next_state == "retired" and initial.get("dedupe_key") == f"quota:{session_id}":
                                retired_quota_owner = initial["id"]
                            requeued_input = requeued_input or unsent or next_state == "queued"
                    else:
                        accepted = delivery_store.materialize_start_acceptance(
                            conn,
                            turn_id=turn_id,
                            evidence={"kind": "terminal_proof", "outcome": outcome},
                            handed_at=self._handed_unrecorded.get(turn_id),
                        )
                        if not accepted:
                            raise RuntimeError(
                                "terminal evidence could not materialize initial Delivery batch"
                            )
                        materialized_id = str(accepted[0].get("message_id") or accepted[0]["id"])
                        successors = accepted[0].get('_successors', ())
                if outcome == "completed" and voice_owner is not None:
                    from core.handlers.device_session import DeviceSessions

                    if isinstance(voice_owner, DeviceSessions):
                        # This optional memory-only signal cannot own the Turn.
                        try:
                            voice_token = voice_owner.before_terminal(session_id)
                        except Exception as error:
                            logger.warning("Device terminal observation refused: %s", type(error).__name__)
                settled = self._write_terminal_snapshot(
                    conn,
                    turn_id,
                    outcome=outcome,
                    settled_by=settled_by,
                    evidence_kind=evidence_kind,
                    evidence=evidence,
                )
                if settled.get("changed"):
                    if failed_topic:
                        from storage import quota_episode

                        settled["quota_effect"] = quota_episode.failed_topic_start(
                            conn, settled["turn"], failed_topic, (evidence or {}).get("reason"), self._controller_language())
                    self._record_turn_carry_notices(conn, session_id, turn_id, settled)
                    if outcome == "completed" and settled.get("outage_trial"):
                        self._close_recovered_outage(conn, settled["outage_trial"])
                browser_wait_prompt = None
                if settled.get("browser_parked"):
                    scope_id = conn.scalar(select(agent_sessions.c.scope_id).where(agent_sessions.c.id == session_id))
                    browser_wait_prompt = messages_service.append(
                        conn, scope_id=scope_id, session_id=session_id, platform="avibe", author="assistant",
                        message_type="notify",
                        text=i18n_t("turn.interrupted.browserWait", self._controller_language()),
                        metadata={"turn_id": turn_id},
                    )
                    message_revisions.clear_head(conn, session_id, notice=True)
                if not settled.get("changed"):
                    result = {
                        "changed": False,
                        "successor_turn_id": None,
                        "delivery_id": materialized_id,
                        "defer_queue_resume": False,
                    }
                else:
                    if evidence_kind == "backend_restore_failed":
                        # Close unresolved batches atomically with their Turn. Preserve
                        # the input and uncertainty without making either replayable.
                        for row in delivery_store.unresolved_deliveries(conn, session_id):
                            if (row["current_target_turn_id"] == turn_id
                                    and row["state"] in {"steering", "reconciling_steer"}
                                    and row.get("current_receipt_outcome") != "accepted"
                                    and not self._steer_is_live(session_id, row["current_attempt_id"])):
                                if self._record_definitive_delivery_attempt(
                                    conn, row["id"], expected_version=row["version"],
                                    expected_states=(row["state"],),
                                    outcome=delivery_store.STEER_UNCONFIRMED,
                                    next_state="retired", receipt=evidence,
                                ) is None:
                                    raise RuntimeError("Lost unresolved steer ownership")
                    # A never-called steer has definitive negative evidence once
                    # its exact target Turn settles. In-flight and unknown attempts
                    # remain untouched because they may already have written.
                    pending_rows = conn.execute(
                        select(delivery_store.message_deliveries).where(
                            delivery_store.message_deliveries.c.session_id == session_id,
                            delivery_store.message_deliveries.c.state == "pending_steer",
                            delivery_store.message_deliveries.c.current_target_turn_id == turn_id,
                        )
                    ).mappings()
                    for pending_row in pending_rows:
                        fallback = self._record_definitive_delivery_attempt(
                            conn,
                            str(pending_row["id"]),
                            expected_version=int(pending_row["version"]),
                            expected_states=("pending_steer",),
                            outcome="not_active",
                            next_state=("queued" if session_status == "active" else "retired"),
                            next_priority="p3",
                            receipt={"kind": "target_turn_terminal", "turn_id": turn_id},
                        )
                        if fallback is None:
                            raise RuntimeError("pending steer terminal fallback lost")

                    successor_turn_id = str(turn.get("control_successor_turn_id") or "")
                    successor_delivery_id = str(
                        turn.get("control_successor_delivery_id") or ""
                    )
                    claimed_successor: str | None = None
                    if (
                        successor_turn_id
                        and successor_delivery_id
                        and turn.get("control_state")
                        in {"pending", "interrupting", "waiting_terminal", "reconciling"}
                    ):
                        successor = delivery_store.get_turn(conn, successor_turn_id)
                        successor_delivery = delivery_store.get_delivery(
                            conn, successor_delivery_id
                        )
                        if (
                            successor is not None
                            and successor["state"] == "waiting"
                            and successor_delivery is not None
                            and successor_delivery["state"] == "interrupt_waiting"
                        ):
                            if session_status != "active":
                                self._write_terminal_snapshot(
                                    conn,
                                    successor_turn_id,
                                    outcome="not_written",
                                    settled_by="session_archive",
                                    evidence_kind="unstarted_successor_retired",
                                )
                                retired = self._record_definitive_delivery_attempt(
                                    conn,
                                    successor_delivery_id,
                                    expected_version=int(successor_delivery["version"]),
                                    expected_states=("interrupt_waiting",),
                                    outcome="not_written",
                                    next_state="retired",
                                    receipt={"kind": "session_archive"},
                                )
                                if retired is None:
                                    raise RuntimeError("archived P0 successor retirement lost")
                            elif resume_successors:
                                terminal_predecessor = delivery_store.get_turn(
                                    conn, turn_id
                                )
                                started = self._activate_linked_waiting_successor(
                                    conn,
                                    owner=start_owner,
                                    predecessor=terminal_predecessor,
                                )
                                if started is None:
                                    start_deferred = True
                                    linked_activation_deferred = True
                                else:
                                    claimed_successor = successor_turn_id
                                    claimed_successor_was_linked = True
                            else:
                                deferred = self._write_terminal_snapshot(
                                    conn,
                                    successor_turn_id,
                                    outcome="not_written",
                                    settled_by=settled_by,
                                    evidence_kind="service_shutdown_deferred_successor",
                                    evidence={"reason": "service_shutdown"},
                                )
                                queued = delivery_store.cas_delivery(
                                    conn,
                                    successor_delivery_id,
                                    expected_version=int(successor_delivery["version"]),
                                    expected_states=("interrupt_waiting",),
                                    values={
                                        "state": "queued",
                                        "priority": "p3",
                                        "turn_id": None,
                                        "turn_role": None,
                                        "turn_position": None,
                                    },
                                    history_event={
                                        "kind": "interrupt_join",
                                        "turn_id": turn_id,
                                        "outcome": "service_shutdown_deferred",
                                    },
                                )
                                if not deferred.get("changed") or queued is None:
                                    raise RuntimeError(
                                        "service shutdown lost its deferred successor"
                                    )
                    if (
                        claimed_successor is None
                        and resume_successors
                        and replayed_unknown_start
                        and session_status == "active"
                        # The ordinary claim below proves the context again, or sends letter by letter.
                        and not delivery_store.continues_context(initial_batch[0])
                    ):
                        retry_rows = [
                            delivery_store.get_delivery(conn, str(initial["id"]))
                            for initial in initial_batch
                        ]
                        if any(row is None or row["state"] != "queued" for row in retry_rows):
                            raise RuntimeError(
                                "unknown start recovery lost its replayable Delivery batch"
                            )
                        claimed_successor = delivery_store.new_turn_id()
                        claimed = self._claim_start_batch(
                            conn,
                            owner=start_owner,
                            turn_id=claimed_successor,
                            session_id=session_id,
                            backend=str(turn["backend"]),
                            deliveries=[row for row in retry_rows if row is not None],
                            replaying_start=True,
                            dispatch_text=(
                                _UNKNOWN_START_REPLAY_INSTRUCTION
                                + str(turn.get("dispatch_text") or "")
                            ),
                        )
                        if claimed is None:
                            claimed_successor = None
                            start_deferred = True
                    if (
                        claimed_successor is None
                        and resume_successors
                        and session_status == "active"
                        and (outcome != "not_written" or bool(forced_retire_ids))
                    ):
                        claimed_successor = self._claim_fifo_batch_in_transaction(
                            conn,
                            owner=start_owner,
                            session_id=session_id,
                            backend=str(turn["backend"]),
                        )
                        if (
                            claimed_successor is None
                            and delivery_store.claimable_fifo_head(conn, session_id)
                            is not None
                        ):
                            start_deferred = True
                    elif (
                        claimed_successor is None
                        and (
                            not resume_successors
                            or (outcome == "not_written" and not forced_retire_ids)
                        )
                        and session_status == "active"
                        and delivery_store.claimable_fifo_head(conn, session_id)
                        is not None
                    ):
                        # A Run that lost the last dispatch check leaves queued
                        # siblings for the runner to resume after dropping its projection.
                        start_deferred = not resume_successors or evidence_kind != "terminal_run_before_native_dispatch"
                    latest_turn = delivery_store.get_turn(conn, turn_id)
                    if (
                        not linked_activation_deferred
                        and latest_turn is not None
                        and latest_turn.get("control_state") in {
                        "pending",
                        "interrupting",
                        "waiting_terminal",
                        "reconciling",
                        }
                    ):
                        delivery_store.cas_turn(
                            conn,
                            turn_id,
                            expected_version=int(latest_turn["version"]),
                            expected_states=("terminal",),
                            values={
                                "control_state": "settled",
                                "control_receipt_outcome": (
                                    latest_turn.get("control_receipt_outcome") or "accepted"
                                ),
                            },
                        )
                    result = {
                        "changed": True,
                        "successor_turn_id": claimed_successor,
                        "delivery_id": materialized_id,
                        "defer_queue_resume": start_deferred,
                        "unknown_start_exhausted": unknown_start_exhausted,
                        "browser_wait_prompt": browser_wait_prompt,
                        **({"retired_quota_owner": retired_quota_owner} if retired_quota_owner else {}),
                        **({"quota_effect": settled["quota_effect"]} if settled.get("quota_effect") else {}),
                        **({"quota_owner": settled["quota_owner"]} if settled.get("quota_owner") else {}),
                    }
                    terminal_run_ids = (
                        unknown_start_run_ids
                        if unknown_start_exhausted
                        else delivery_store.accepted_agent_run_ids_for_turn(
                            conn,
                            turn_id,
                        )
                    )
                    terminal_turn_snapshot = delivery_store.get_turn(conn, turn_id)
                    projected_status = (
                        "running"
                        if claimed_successor
                        else "failed"
                        if outcome == "failed"
                        else "idle"
                    )
                    projected = conn.execute(
                        update(agent_sessions)
                        .where(agent_sessions.c.id == session_id)
                        .where(agent_sessions.c.agent_status != projected_status)
                        .values(agent_status=projected_status)
                    )
                    status_changed = bool(projected.rowcount)
        if result.get('changed'):
            self._wake_after_start(turn_id)
        if voice_token is not None and result.get("changed"):
            # The authoritative transaction has committed. The optional signal
            # can be lost; its durable result remains recoverable on wake.
            try:
                voice_owner.after_terminal(voice_token, turn_id)
            except Exception as error:
                logger.warning("Device completion signal lost: %s", type(error).__name__)
        # The push receipt requires a new writer. Stay on the terminal worker,
        # after commit and outside any retry of the authoritative write.
        if effect := result.get("quota_effect"):
            from storage import quota_episode

            try:
                quota_episode.publish(self._sqlite_engine(), session_id, effect, schedule_room=self._schedule_quota_room)
            except Exception:
                logger.warning("Could not publish quota receipt for Turn=%s", turn_id)
        return _TerminalizeTxResult(
            result=result,
            materialized_id=materialized_id, successors=successors,
            terminal_run_ids=terminal_run_ids,
            terminal_turn_snapshot=terminal_turn_snapshot,
            projected_status=projected_status,
            status_changed=status_changed,
            requeued_input=requeued_input,
            claimed_successor_was_linked=claimed_successor_was_linked,
        )

    def _terminalize_durable_turn(
        self,
        turn_id: str,
        outcome: str,
        *,
        settled_by: str | None = None,
        evidence_kind: str = "terminal_reconciliation",
        evidence: dict[str, Any] | None = None,
        expected_start_attempt_id: str | None = None,
        replay_unknown_start: bool = False,
        abandon_unaccepted_start: bool = False,
        retire_unwritten_delivery_ids: set[str] | None = None,
        retire_unwritten_attempt_outcome: str = "invalid_input",
        resume_successors: bool = True,
    ) -> dict[str, Any]:
        if not self._durable_schema_available():
            return {
                "changed": False,
                "successor_turn_id": None,
                "delivery_id": None,
                "defer_queue_resume": False,
            }
        pending = self._pending_terminals.get(turn_id)
        pending_start = getattr(self, "_pending_native_starts", {}).get(turn_id)
        if pending_start is not None and not pending_start.task.done():
            # Preserve strict happens-before ordering: wait for the off-loop
            # native-start commit to finish before terminalizing this Turn.
            incoming_delivered = evidence_kind in {"terminal_result", "agent_initiated_terminal"}
            if pending is None:
                pending = _PendingDurableTerminal(
                    session_id=pending_start.session_id,
                    turn_id=turn_id,
                    outcome=outcome,
                    settled_by=settled_by,
                    evidence_kind=evidence_kind,
                    evidence=dict(evidence) if evidence is not None else None,
                    resume_successors=resume_successors,
                    expected_start_attempt_id=expected_start_attempt_id,
                    replay_unknown_start=replay_unknown_start,
                    abandon_unaccepted_start=abandon_unaccepted_start,
                    retire_unwritten_delivery_ids=(
                        set(retire_unwritten_delivery_ids)
                        if retire_unwritten_delivery_ids is not None
                        else None
                    ),
                    retire_unwritten_attempt_outcome=retire_unwritten_attempt_outcome,
                    is_delivered_outcome=incoming_delivered,
                )
                self._pending_terminals[turn_id] = pending
            else:
                pending.resume_successors = pending.resume_successors and resume_successors
                if incoming_delivered and not pending.is_delivered_outcome and pending.result is None:
                    pending.outcome = outcome
                    pending.settled_by = settled_by
                    pending.evidence_kind = evidence_kind
                    pending.evidence = dict(evidence) if evidence is not None else None
                    pending.expected_start_attempt_id = None
                    pending.replay_unknown_start = False
                    pending.abandon_unaccepted_start = False
                    pending.retire_unwritten_delivery_ids = None
                    pending.is_delivered_outcome = True
            self._ensure_terminal_completion(pending)
            return {"changed": False, "contended": True, "defer_queue_resume": True}
        if pending is not None:
            # Competing terminal writers inherit the delivered evidence, but
            # retain their own stricter shutdown/cancellation resume decision.
            pending.resume_successors = pending.resume_successors and resume_successors
            if pending.result is not None:
                self._ensure_terminal_completion(pending)
                return {"changed": False, "defer_queue_resume": True, "completion_pending": True}
            outcome, settled_by = pending.outcome, pending.settled_by
            evidence_kind, evidence = pending.evidence_kind, pending.evidence
            if pending.is_delivered_outcome:
                expected_start_attempt_id = None
                replay_unknown_start = abandon_unaccepted_start = False
                retire_unwritten_delivery_ids = None
            else:
                expected_start_attempt_id = pending.expected_start_attempt_id
                replay_unknown_start = pending.replay_unknown_start
                abandon_unaccepted_start = pending.abandon_unaccepted_start
                retire_unwritten_delivery_ids = pending.retire_unwritten_delivery_ids
                retire_unwritten_attempt_outcome = pending.retire_unwritten_attempt_outcome
            resume_successors = pending.resume_successors
        forced_retire_ids = retire_unwritten_delivery_ids or set()
        with self._sqlite_engine().connect() as conn:
            observed_turn = delivery_store.get_turn(conn, turn_id)
        if observed_turn is None or (
            observed_turn["state"] == "terminal" and not (pending is not None and pending.accepted_steers)
        ):
            if pending is not None:
                pending.result = {"changed": False, "defer_queue_resume": False}
                self._pending_terminals.pop(turn_id, None)
            # Terminal is final, and a missing Turn stays missing: the answer the
            # recheck under the writer would give, without the boundary or the writer.
            # A Turn end reaches here again after its terminal write (#2706).
            return {
                "changed": False,
                "successor_turn_id": None,
                "delivery_id": None,
                "defer_queue_resume": False,
            }
        owner_session_id = str((observed_turn or {}).get("session_id") or "")
        owner_backend = str((observed_turn or {}).get("backend") or "")
        if pending is None and evidence_kind in {"terminal_result", "agent_initiated_terminal"}:
            pending = _PendingDurableTerminal(
                session_id=owner_session_id, turn_id=turn_id, outcome=outcome,
                settled_by=settled_by, evidence_kind=evidence_kind,
                evidence=dict(evidence) if evidence is not None else None,
                resume_successors=resume_successors,
            )
            self._pending_terminals[turn_id] = pending
        with self._runtime_start_owner(owner_session_id, owner_backend) as start_owner:
            tx = self._run_terminalize_transaction(
                turn_id=turn_id,
                outcome=outcome,
                settled_by=settled_by,
                evidence_kind=evidence_kind,
                evidence=evidence,
                expected_start_attempt_id=expected_start_attempt_id,
                replay_unknown_start=replay_unknown_start,
                abandon_unaccepted_start=abandon_unaccepted_start,
                forced_retire_ids=forced_retire_ids,
                retire_unwritten_attempt_outcome=retire_unwritten_attempt_outcome,
                resume_successors=resume_successors,
                start_owner=start_owner,
                try_write_lock=(pending is not None),
                accepted_steers=(pending.accepted_steers if pending is not None else None),
            )
        if tx.contended:
            assert pending is not None
            self._ensure_terminal_completion(pending)
            return tx.result
        if tx.start_acceptance_unproven:
            if pending is not None:
                self._pending_terminals.pop(turn_id, None)
            return tx.result
        result = tx.result
        run_settled_by = (
            SETTLED_BY_NO_TERMINAL_RESULT
            if result.get("unknown_start_exhausted")
            else (tx.terminal_turn_snapshot or {}).get("settled_by", settled_by)
        )

        def settle_runs(*, retire_job: bool = True) -> list[str]:
            if not result.get("changed"):
                return []
            if tx.terminal_turn_snapshot is not None and _needs_run_settlement(run_settled_by, evidence):
                return self._settle_agent_run_ids_from_terminal_turn(
                    tx.terminal_run_ids,
                    {**tx.terminal_turn_snapshot, "settled_by": run_settled_by},
                    retire_job=retire_job,
                )
            return self._settle_agent_run_ids(tx.terminal_run_ids, run_settled_by, retire_job=retire_job)

        def publish() -> None:
            self._publish_terminalize_effects(
                turn_id=turn_id,
                owner_session_id=owner_session_id,
                result=result,
                materialized_id=tx.materialized_id, successors=tx.successors,
                requeued_input=tx.requeued_input,
                status_changed=tx.status_changed,
                projected_status=tx.projected_status,
            )

        if pending is not None:
            pending.result = result
            if result.get("changed") and tx.terminal_run_ids and run_settled_by in SETTLEMENTS_WITHOUT_RESULT:
                # This tail reserves another writer. Keep the completion fence
                # until it lands, but never hold the activation boundary on its worker.
                pending.settle_runs = lambda: settle_runs(retire_job=False)
                pending.publish = publish
                self._ensure_terminal_completion(pending)
                return {"changed": False, "defer_queue_resume": True, "completion_pending": True}
        settle_runs()
        publish()
        if pending is not None:
            if pending.task is not None and pending.task is not asyncio.current_task():
                # A synchronous competitor may land B, but does not take its
                # resume ownership. Some such callers return only a bool and
                # have no resume tail at all. The pending task owns that tail.
                self._ensure_terminal_completion(pending)
                return {"changed": False, "defer_queue_resume": True, "completion_pending": True}
            self._pending_terminals.pop(turn_id, None)
        return result

    async def _terminalize_durable_turn_async(
        self,
        turn_id: str,
        outcome: str,
        *,
        settled_by: str | None = None,
        evidence_kind: str = "terminal_reconciliation",
        evidence: dict[str, Any] | None = None,
        expected_start_attempt_id: str | None = None,
        replay_unknown_start: bool = False,
        abandon_unaccepted_start: bool = False,
        retire_unwritten_delivery_ids: set[str] | None = None,
        retire_unwritten_attempt_outcome: str = "invalid_input",
        resume_successors: bool = True,
        suppress_cancel_rearm: bool = False,
    ) -> dict[str, Any]:
        """Offload durable Turn terminalization SQLite reads and writes off the controller loop.

        Preserves exact ``_PendingDurableTerminal`` coalescing, ``accepted_steers``
        receipts, ``RuntimeActivationRegistry`` generation confirmation/compensation
        (without holding the boundary off-loop), and strict per-turn serialization.
        """
        from core.runtime_work import answer_caught_cancellation, land_step, rearm_caught_cancellation

        # Propagate a stricter shutdown/cancel resume fence immediately even if
        # another task currently holds the per-turn terminalize lock off-loop.
        existing_pending = self._pending_terminals.get(turn_id)
        if existing_pending is not None:
            existing_pending.resume_successors = existing_pending.resume_successors and resume_successors
        inflight_map = getattr(self, "_inflight_terminals", None)
        if inflight_map is None:
            inflight_map = {}
            self._inflight_terminals = inflight_map
        existing_inflight = inflight_map.get(turn_id)
        if existing_inflight is not None:
            existing_inflight.resume_successors = existing_inflight.resume_successors and resume_successors

        def _adopt_pending(active_pending: _PendingDurableTerminal) -> None:
            nonlocal outcome, settled_by, evidence_kind, evidence
            nonlocal expected_start_attempt_id, replay_unknown_start, abandon_unaccepted_start
            nonlocal retire_unwritten_delivery_ids, retire_unwritten_attempt_outcome, resume_successors
            active_pending.resume_successors = active_pending.resume_successors and resume_successors
            outcome, settled_by = active_pending.outcome, active_pending.settled_by
            evidence_kind, evidence = active_pending.evidence_kind, active_pending.evidence
            if active_pending.is_delivered_outcome:
                expected_start_attempt_id = None
                replay_unknown_start = abandon_unaccepted_start = False
                retire_unwritten_delivery_ids = None
            else:
                expected_start_attempt_id = active_pending.expected_start_attempt_id
                replay_unknown_start = active_pending.replay_unknown_start
                abandon_unaccepted_start = active_pending.abandon_unaccepted_start
                retire_unwritten_delivery_ids = active_pending.retire_unwritten_delivery_ids
                retire_unwritten_attempt_outcome = active_pending.retire_unwritten_attempt_outcome
            resume_successors = active_pending.resume_successors

        caught_cancel = False
        async with self._turn_terminalize_lock(turn_id):
            pending = self._pending_terminals.get(turn_id)
            pending_start = getattr(self, "_pending_native_starts", {}).get(turn_id)
            if pending_start is not None and not pending_start.task.done():
                incoming_delivered = evidence_kind in {"terminal_result", "agent_initiated_terminal"}
                if pending is None:
                    pending = _PendingDurableTerminal(
                        session_id=pending_start.session_id,
                        turn_id=turn_id,
                        outcome=outcome,
                        settled_by=settled_by,
                        evidence_kind=evidence_kind,
                        evidence=dict(evidence) if evidence is not None else None,
                        resume_successors=resume_successors,
                        expected_start_attempt_id=expected_start_attempt_id,
                        replay_unknown_start=replay_unknown_start,
                        abandon_unaccepted_start=abandon_unaccepted_start,
                        retire_unwritten_delivery_ids=(
                            set(retire_unwritten_delivery_ids)
                            if retire_unwritten_delivery_ids is not None
                            else None
                        ),
                        retire_unwritten_attempt_outcome=retire_unwritten_attempt_outcome,
                        is_delivered_outcome=incoming_delivered,
                    )
                    self._pending_terminals[turn_id] = pending
                else:
                    pending.resume_successors = pending.resume_successors and resume_successors
                    if incoming_delivered and not pending.is_delivered_outcome and pending.result is None:
                        pending.outcome = outcome
                        pending.settled_by = settled_by
                        pending.evidence_kind = evidence_kind
                        pending.evidence = dict(evidence) if evidence is not None else None
                        pending.expected_start_attempt_id = None
                        pending.replay_unknown_start = False
                        pending.abandon_unaccepted_start = False
                        pending.retire_unwritten_delivery_ids = None
                        pending.is_delivered_outcome = True
                self._ensure_terminal_completion(pending)
                return {"changed": False, "contended": True, "defer_queue_resume": True}
            if pending is not None:
                pending.resume_successors = pending.resume_successors and resume_successors
                if pending.result is not None:
                    self._ensure_terminal_completion(pending)
                    return {"changed": False, "defer_queue_resume": True, "completion_pending": True}
                _adopt_pending(pending)

            initial_session_id: str | None = (
                pending.session_id
                if pending is not None
                else next(
                    (
                        sid
                        for sid, active in self.in_flight.items()
                        if active.logical_turn_id == turn_id
                    ),
                    None,
                )
            )
            inflight = _InFlightTerminalize(
                turn_id=turn_id,
                session_id=initial_session_id,
                task=asyncio.current_task(),
                resume_successors=resume_successors,
            )
            inflight_map[turn_id] = inflight
            try:
                def _read_observed_and_binding() -> tuple[bool, dict[str, Any] | None, dict[str, Any] | None]:
                    if not self._durable_schema_available():
                        return False, None, None
                    with self._sqlite_engine().connect() as conn:
                        observed = delivery_store.get_turn(conn, turn_id)
                        if observed is None:
                            return True, None, None
                        sid = str(observed.get("session_id") or "")
                        binding_row = (
                            conn.execute(
                                select(
                                    agent_sessions.c.agent_backend,
                                    agent_sessions.c.session_anchor,
                                    agent_sessions.c.workdir,
                                ).where(agent_sessions.c.id == sid)
                            )
                            .mappings()
                            .one_or_none()
                            if sid
                            else None
                        )
                    return True, observed, (dict(binding_row) if binding_row is not None else None)

                read_step, read_cancelled = await land_step(self._run_off_loop(_read_observed_and_binding))
                caught_cancel = caught_cancel or read_cancelled
                if caught_cancel and not suppress_cancel_rearm and (read_step.cancelled() or read_step.exception() is not None):
                    answer_caught_cancellation(read_step)
                schema_ok, observed_turn, binding = read_step.result()

                # Re-read _pending_terminals after the off-loop read: a delivered
                # outcome (on_terminal_delivery_complete) or steer receipt may have
                # inserted or upgraded a pending entry while this coroutine yielded.
                latest_pending = self._pending_terminals.get(turn_id)
                if latest_pending is not None:
                    pending = latest_pending
                    pending.resume_successors = (
                        pending.resume_successors and resume_successors and inflight.resume_successors
                    )
                    if pending.result is not None:
                        self._ensure_terminal_completion(pending)
                        if caught_cancel and not suppress_cancel_rearm:
                            rearm_caught_cancellation()
                        return {"changed": False, "defer_queue_resume": True, "completion_pending": True}
                    _adopt_pending(pending)
                else:
                    resume_successors = resume_successors and inflight.resume_successors
                forced_retire_ids = set(retire_unwritten_delivery_ids or ())

                if (
                    not schema_ok
                    or observed_turn is None
                    or (
                        observed_turn["state"] == "terminal"
                        and not (pending is not None and pending.accepted_steers)
                    )
                ):
                    if pending is not None:
                        if (not schema_ok or observed_turn is None) and pending.fallback_agent_status is not None:
                            fallback_status = pending.fallback_agent_status
                            pending.fallback_agent_status = None
                            await self._set_agent_status_async(pending.session_id, fallback_status)
                        pending.result = {"changed": False, "defer_queue_resume": False}
                        if self._pending_terminals.get(turn_id) is pending:
                            self._pending_terminals.pop(turn_id, None)
                    if caught_cancel and not suppress_cancel_rearm:
                        rearm_caught_cancellation()
                    return {
                        "changed": False,
                        "successor_turn_id": None,
                        "delivery_id": None,
                        "defer_queue_resume": False,
                    }

                owner_session_id = str(observed_turn.get("session_id") or "")
                owner_backend = str(observed_turn.get("backend") or "")
                inflight.session_id = owner_session_id or inflight.session_id
                if pending is None and evidence_kind in {"terminal_result", "agent_initiated_terminal"}:
                    created = _PendingDurableTerminal(
                        session_id=owner_session_id,
                        turn_id=turn_id,
                        outcome=outcome,
                        settled_by=settled_by,
                        evidence_kind=evidence_kind,
                        evidence=dict(evidence) if evidence is not None else None,
                        resume_successors=resume_successors,
                    )
                    pending = self._pending_terminals.setdefault(turn_id, created)
                    if pending is not created:
                        pending.resume_successors = (
                            pending.resume_successors and resume_successors and inflight.resume_successors
                        )
                        _adopt_pending(pending)
                        forced_retire_ids = set(retire_unwritten_delivery_ids or ())
                elif pending is not None:
                    resume_successors = pending.resume_successors and inflight.resume_successors
                else:
                    resume_successors = resume_successors and inflight.resume_successors

                start_owner, activation_registry = self._resolve_start_owner_from_binding(
                    owner_session_id,
                    owner_backend,
                    binding,
                )
                accepted_steers_snapshot = dict(pending.accepted_steers) if pending is not None else {}
                try_write_lock = pending is not None

                def _execute_off_loop() -> _TerminalizeTxResult:
                    effective_owner = start_owner
                    if owner_session_id in self._resetting_conversations or (
                        activation_registry is not None
                        and effective_owner.identity is not None
                        and not activation_registry.is_current(effective_owner.identity)
                    ):
                        effective_owner = replace(effective_owner, admitted=False)
                    tx_result = self._run_terminalize_transaction(
                        turn_id=turn_id,
                        outcome=outcome,
                        settled_by=settled_by,
                        evidence_kind=evidence_kind,
                        evidence=evidence,
                        expected_start_attempt_id=expected_start_attempt_id,
                        replay_unknown_start=replay_unknown_start,
                        abandon_unaccepted_start=abandon_unaccepted_start,
                        forced_retire_ids=forced_retire_ids,
                        retire_unwritten_attempt_outcome=retire_unwritten_attempt_outcome,
                        resume_successors=resume_successors,
                        start_owner=effective_owner,
                        try_write_lock=try_write_lock,
                        accepted_steers=accepted_steers_snapshot,
                    )
                    claimed_successor = tx_result.result.get("successor_turn_id")
                    if tx_result.result.get("changed") and claimed_successor:
                        generation_retired = bool(
                            activation_registry is not None
                            and effective_owner.identity is not None
                            and not activation_registry.is_current(effective_owner.identity)
                        )
                        resetting = owner_session_id in self._resetting_conversations
                        if generation_retired or resetting:
                            comp_reason = (
                                "runtime_generation_retired_before_claim"
                                if generation_retired
                                else "conversation_reset_before_claim"
                            )
                            compensated, comp_status, comp_changed = self._compensate_terminal_successor_claim(
                                session_id=owner_session_id,
                                successor_turn_id=str(claimed_successor),
                                predecessor_outcome=outcome,
                                reason=comp_reason,
                            )
                            # Always suppress successor launch on a fenced generation/reset
                            # even if compensation failed transiently (recovery reclaims it).
                            tx_result.result["successor_turn_id"] = None
                            tx_result.result["defer_queue_resume"] = True
                            if compensated:
                                tx_result.requeued_input = True
                                if comp_status is not None:
                                    tx_result.projected_status = comp_status
                                    tx_result.status_changed = tx_result.status_changed or comp_changed
                    return tx_result

                tx_step, tx_cancelled = await land_step(self._run_off_loop(_execute_off_loop))
                caught_cancel = caught_cancel or tx_cancelled
                if caught_cancel and not suppress_cancel_rearm and (tx_step.cancelled() or tx_step.exception() is not None):
                    answer_caught_cancellation(tx_step)
                tx = tx_step.result()

                if tx.contended:
                    assert pending is not None
                    self._ensure_terminal_completion(pending)
                    if caught_cancel and not suppress_cancel_rearm:
                        rearm_caught_cancellation()
                    return tx.result
                if tx.start_acceptance_unproven:
                    if pending is not None and self._pending_terminals.get(turn_id) is pending:
                        self._pending_terminals.pop(turn_id, None)
                    if caught_cancel and not suppress_cancel_rearm:
                        rearm_caught_cancellation()
                    return tx.result

                # Recheck loop-owned fences that may have engaged while the worker committed.
                claimed_successor = tx.result.get("successor_turn_id")
                if tx.result.get("changed") and claimed_successor:
                    shutdown_fenced = (
                        (pending is not None and not pending.resume_successors)
                        or (not inflight.resume_successors)
                    )
                    reset_fenced = owner_session_id in self._resetting_conversations
                    drain_fenced = (not tx.claimed_successor_was_linked) and (owner_backend in self._draining_backends)
                    if shutdown_fenced or reset_fenced or drain_fenced:
                        comp_reason = (
                            "service_shutdown_deferred_successor"
                            if shutdown_fenced
                            else "conversation_reset_before_claim"
                            if reset_fenced
                            else "backend_drain_before_claim"
                        )
                        compensated = False
                        comp_status: str | None = None
                        comp_changed = False
                        try:
                            comp_step, comp_cancelled = await land_step(
                                self._run_off_loop(
                                    partial(
                                        self._compensate_terminal_successor_claim,
                                        session_id=owner_session_id,
                                        successor_turn_id=str(claimed_successor),
                                        predecessor_outcome=outcome,
                                        reason=comp_reason,
                                    )
                                )
                            )
                            caught_cancel = caught_cancel or comp_cancelled
                            compensated, comp_status, comp_changed = comp_step.result()
                        except Exception:
                            logger.exception(
                                "Failed to compensate terminal-claimed successor Turn=%s (%s)",
                                claimed_successor,
                                comp_reason,
                            )
                        tx.result["successor_turn_id"] = None
                        tx.result["defer_queue_resume"] = True
                        if compensated:
                            tx.requeued_input = True
                            if comp_status is not None:
                                tx.projected_status = comp_status
                                tx.status_changed = tx.status_changed or comp_changed
                        if drain_fenced:
                            self._deferred_restart_sessions.setdefault(owner_backend, set()).add(owner_session_id)

                # Persist any accepted-steer receipts that arrived while the worker transaction ran.
                # The predecessor Turn is already committed terminal: never drop publish/settlement
                # if this secondary fence write fails (steer recovery retains its own fence).
                if pending is not None and pending.accepted_steers:
                    persisted_steer_keys = set(accepted_steers_snapshot)
                    while True:
                        late_steers = {
                            key: value
                            for key, value in pending.accepted_steers.items()
                            if key not in persisted_steer_keys
                        }
                        if not late_steers:
                            break
                        persisted_steer_keys.update(late_steers)
                        try:
                            late_step, late_cancelled = await land_step(
                                self._run_off_loop(
                                    partial(self._persist_accepted_steer_fences, turn_id, late_steers)
                                )
                            )
                            caught_cancel = caught_cancel or late_cancelled
                            late_step.result()
                        except Exception:
                            logger.exception(
                                "Failed to persist late accepted-steer fence(s) after terminal commit for Turn=%s",
                                turn_id,
                            )
                            break

                result = tx.result
                run_settled_by = (
                    SETTLED_BY_NO_TERMINAL_RESULT
                    if result.get("unknown_start_exhausted")
                    else (tx.terminal_turn_snapshot or {}).get("settled_by", settled_by)
                )

                settle_remaining = bool(
                    result.get("changed") and tx.terminal_run_ids and _needs_run_settlement(run_settled_by, evidence)
                )

                def settle_runs(*, retire_job: bool = True) -> list[str]:
                    if not settle_remaining:
                        return []
                    if tx.terminal_turn_snapshot is not None:
                        return self._settle_agent_run_ids_from_terminal_turn(
                            tx.terminal_run_ids,
                            {**tx.terminal_turn_snapshot, "settled_by": run_settled_by},
                            retire_job=retire_job,
                        )
                    return self._settle_agent_run_ids(tx.terminal_run_ids, run_settled_by, retire_job=retire_job)

                def publish() -> None:
                    self._publish_terminalize_effects(
                        turn_id=turn_id,
                        owner_session_id=owner_session_id,
                        result=result,
                        materialized_id=tx.materialized_id, successors=tx.successors,
                        requeued_input=tx.requeued_input,
                        status_changed=tx.status_changed,
                        projected_status=tx.projected_status,
                    )

                if pending is not None:
                    pending.result = result
                    if settle_remaining:
                        pending.settle_runs = lambda: settle_runs(retire_job=False)
                        pending.publish = publish
                        self._ensure_terminal_completion(pending)
                        if caught_cancel and not suppress_cancel_rearm:
                            rearm_caught_cancellation()
                        return {"changed": False, "defer_queue_resume": True, "completion_pending": True}
                elif settle_remaining:
                    try:
                        settle_step, settle_cancelled = await land_step(
                            self._run_off_loop(lambda: settle_runs(retire_job=False))
                        )
                        caught_cancel = caught_cancel or settle_cancelled
                        retired_jobs = settle_step.result() or []
                        service = getattr(self.controller, "scheduled_task_service", None)
                        retire_job_fn = getattr(service, "_retire_one_shot_job", None)
                        if callable(retire_job_fn):
                            for task_id in retired_jobs:
                                retire_job_fn(task_id)
                    except Exception:
                        logger.exception(
                            "Post-commit run settlement deferred to recovery for Turn=%s",
                            turn_id,
                        )

                publish()
                if pending is not None:
                    if pending.task is not None and pending.task is not asyncio.current_task():
                        self._ensure_terminal_completion(pending)
                        if caught_cancel and not suppress_cancel_rearm:
                            rearm_caught_cancellation()
                        return {"changed": False, "defer_queue_resume": True, "completion_pending": True}
                    if self._pending_terminals.get(turn_id) is pending:
                        self._pending_terminals.pop(turn_id, None)
                if caught_cancel and not suppress_cancel_rearm:
                    rearm_caught_cancellation()
                return result
            finally:
                inflight.done.set()
                if inflight_map.get(turn_id) is inflight:
                    inflight_map.pop(turn_id, None)

    async def reconcile_start_attempt_not_written(
        self,
        turn_id: str,
        attempt_id: str,
        *,
        backend: str,
        invalid_input: bool = False,
    ) -> bool:
        """Settle exact non-delivery proof without waiting for a SQLite writer on the loop."""
        if not turn_id or not attempt_id:
            return False

        def read_start() -> tuple[str, set[str]] | None:
            if not self._durable_schema_available():
                return None
            with self._sqlite_engine().connect() as conn:
                turn = delivery_store.get_turn(conn, turn_id)
                if not turn or turn["state"] == "terminal" or turn.get("start_attempt_id") != attempt_id:
                    return None
                delivery_ids = set()
                if invalid_input:
                    delivery_ids = {
                        str(row["id"]) for row in delivery_store.initial_deliveries_for_turn(conn, turn_id)
                    }
                    if not delivery_ids:
                        return None
                return str(turn["session_id"]), delivery_ids

        start = await self._run_off_loop(read_start)
        if start is None:
            return False
        session_id, delivery_ids = start
        # The terminal writer rechecks the attempt under the write lock. Never
        # replace a result already being committed on behalf of this Turn.
        pending = _PendingDurableTerminal(
            session_id=session_id,
            turn_id=turn_id,
            outcome="not_written",
            settled_by="adapter_start_invalid_input" if invalid_input else "adapter_start_absent",
            evidence_kind="native_start_invalid_input" if invalid_input else "native_start_attempt_absent",
            evidence={"backend": backend, "attempt_id": attempt_id},
            expected_start_attempt_id=attempt_id,
            retire_unwritten_delivery_ids=delivery_ids or None,
            is_delivered_outcome=False,
        )
        owner = self._pending_terminals.setdefault(turn_id, pending)
        result = await self._join_terminal_cleanup(turn_id)
        if self._pending_terminals.get(turn_id) is owner:
            raise RuntimeError(f"durable terminal completion is unresolved: {turn_id}")
        if owner is not pending or not result.get("changed"):
            return False
        if invalid_input:
            self._publish_queue_update(session_id)
        return True

    def _settle_durable_prewrite_failure(
        self,
        turn_id: str,
        *,
        outcome: str,
        failure_evidence: dict[str, Any] | None = None,
        resume_successors: bool = True,
    ) -> dict[str, Any]:
        """Settle definitive no-write evidence at the terminal chokepoint.

        A Vibey Turn rerun after a restart had its start accepted before, and nothing
        else runs it, so an exit before its rerun dispatched fails it instead. Any other
        accepted Turn ignores the late claim, as before.
        """
        retire_ids: set[str] | None = None
        retire_session_id = ""
        if (failure_evidence or {}).get("retire_input") is True:
            # Its surface cannot retry it (``mark_prewrite_input_retired``).
            with self._sqlite_engine().connect() as conn:
                turn = delivery_store.get_turn(conn, turn_id)
                retire_session_id = str((turn or {}).get("session_id") or "")
                retire_ids = {
                    str(row["id"])
                    for row in delivery_store.initial_deliveries_for_turn(conn, turn_id)
                    if row["state"] == "claimed"
                }
        result = self._terminalize_durable_turn(
            turn_id,
            "not_written",
            settled_by=outcome,
            evidence_kind="definitive_prewrite_failure",
            evidence={"reason": outcome, **(failure_evidence or {})},
            retire_unwritten_delivery_ids=retire_ids,
            retire_unwritten_attempt_outcome="not_written",
            resume_successors=resume_successors,
        )
        if result.get("changed"):
            if retire_ids and retire_session_id:
                # A retired input leaves the queue without requeueing anything, so
                # an open Workbench view learns of it here.
                self._publish_queue_update(retire_session_id)
            return result
        with self._sqlite_engine().connect() as conn:
            turn = delivery_store.get_turn(conn, turn_id)
        if (
            turn is None
            or turn["state"] != "active"
            or turn.get("backend") not in delivery_store.RESTART_BACKENDS
            or not delivery_store.restart_receipt(turn)
        ):
            return result
        return self._terminalize_durable_turn(
            turn_id,
            "failed",
            settled_by=outcome,
            evidence_kind="rerun_failed_before_dispatch",
            evidence={"reason": outcome, **(failure_evidence or {})},
        )

    def _reconcile_durable_runner_release(
        self,
        turn_id: str,
        *,
        cancelled: bool,
        failed: bool,
        prewrite_refused: bool,
        definitive_prewrite_exit: bool,
        settled_by: str | None,
        terminal_is_error: bool,
        cancel_defers_queue_resume: bool = False,
        failure_evidence: dict[str, Any] | None = None,
        terminal_commit: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Contain post-native ownership writes so runner cleanup always finishes.

        ``terminal_commit`` is the evidence a terminal emit handed to its Turn write
        (#2714). When that write already landed, the Turn is terminal and this is a
        no-op; when it failed, the runner commits the same thing it would have.
        """

        # The user was told to send this input again (``mark_prewrite_input_retired``),
        # so however this runner ends, the input is retired rather than replayed.
        told_to_resend = (failure_evidence or {}).get("retire_input") is True
        try:
            if terminal_commit is not None:
                committed_settlement = (
                    str(terminal_commit.get("settled_by") or "") or settled_by
                )
                # The evidence is the emit's, but whether the queue moves on stays
                # the runner's decision: a cancelled runner keeps the cancellation's
                # resume rule below, so a shutdown never starts a successor.
                resume = not cancelled or (
                    (settled_by or SETTLED_BY_NO_TERMINAL_RESULT) == SETTLED_BY_STOPPED
                    and not cancel_defers_queue_resume
                )
                result = self._terminalize_durable_turn(
                    turn_id,
                    self._durable_terminal_outcome(
                        is_error=terminal_is_error,
                        settled_by=committed_settlement,
                    ),
                    settled_by=committed_settlement or SETTLED_BY_TERMINAL_RESULT,
                    evidence_kind="terminal_result",
                    evidence=terminal_commit["evidence"],
                    resume_successors=resume,
                )
                # A failure reported before the backend was reached (its Agent
                # disabled, say) cannot land on a start never accepted. Its start is
                # provably absent, so it settles as such below rather than staying
                # open, where it showed as running and recovery re-ran its input.
                if not (
                    (told_to_resend or (definitive_prewrite_exit and not cancelled))
                    and result.get("reason") == "start_acceptance_unproven"
                ):
                    if not resume:
                        result["defer_queue_resume"] = True
                    return result
            if cancelled:
                interruption = settled_by or SETTLED_BY_NO_TERMINAL_RESULT
                resume_after_cancel = bool(
                    interruption == SETTLED_BY_STOPPED
                    and not cancel_defers_queue_resume
                )
                if told_to_resend:
                    result = self._settle_durable_prewrite_failure(
                        turn_id,
                        outcome=interruption,
                        failure_evidence=failure_evidence,
                        resume_successors=resume_after_cancel,
                    )
                    if not resume_after_cancel:
                        result["defer_queue_resume"] = True
                    return result
                # Same map as every other Turn-outcome surface. This branch used
                # to hardcode ``stopped``, so a rolling refresh landed ``failed``
                # here while ``release_for_backend_refresh`` -- the very caller
                # that cancelled this runner -- wrote ``canceled`` for the durable
                # Turns it reached directly. One teardown, two outcomes, decided
                # by which writer won the race. ``restarted`` is absent from the
                # map and still falls through to ``failed``: a service shutdown
                # is not a cancellation.
                result = self._terminalize_durable_turn(
                    turn_id,
                    NON_COMPLETING_TURN_SETTLEMENTS.get(interruption, "failed"),
                    settled_by=interruption,
                    evidence_kind=(
                        "service_shutdown"
                        if interruption == SETTLED_BY_RESTARTED
                        else "runner_release"
                    ),
                    evidence=(
                        {"reason": "scheduled_service_shutdown"}
                        if interruption == SETTLED_BY_RESTARTED
                        else None
                    ),
                    resume_successors=resume_after_cancel,
                )
                if not resume_after_cancel:
                    result["defer_queue_resume"] = True
                return result
            if failed:
                # Dispatch may have written before raising. Preserve starting work
                # for exact-evidence recovery instead of replaying it.
                with self._sqlite_engine().begin() as conn:
                    reserve_write_lock(conn)
                    turn = delivery_store.get_turn(conn, turn_id)
                    if turn is not None and turn["state"] == "starting":
                        delivery_store.mark_start_unknown(
                            conn,
                            turn_id,
                            expected_version=int(turn["version"]),
                            receipt={"reason": "runner_dispatch_failure"},
                        )
                return {"defer_queue_resume": True}
            if prewrite_refused:
                return self._settle_durable_prewrite_failure(
                    turn_id,
                    outcome=SETTLED_BY_REFUSED_CONCURRENT_TURN,
                )
            if definitive_prewrite_exit:
                if settled_by == SETTLED_BY_STOPPED:
                    with self._sqlite_engine().connect() as conn:
                        initial_delivery_ids = {
                            str(row["id"])
                            for row in delivery_store.initial_deliveries_for_turn(
                                conn,
                                turn_id,
                            )
                            if row["state"] == "claimed"
                        }
                    return self._terminalize_durable_turn(
                        turn_id,
                        "not_written",
                        settled_by=SETTLED_BY_STOPPED,
                        evidence_kind="user_stop_before_native_write",
                        evidence={"reason": "prewrite_canceled"},
                        retire_unwritten_delivery_ids=initial_delivery_ids,
                        retire_unwritten_attempt_outcome="canceled",
                    )
                return self._settle_durable_prewrite_failure(
                    turn_id,
                    outcome=SETTLED_BY_NO_TERMINAL_RESULT,
                    failure_evidence=failure_evidence,
                )
            if settled_by is not None:
                return self._terminalize_durable_turn(
                    turn_id,
                    self._durable_terminal_outcome(
                        is_error=terminal_is_error,
                        settled_by=settled_by,
                    ),
                    settled_by=settled_by,
                    evidence_kind="runner_release",
                )
        except Exception:
            logger.exception(
                "normal turn durable terminal reconciliation deferred for Turn=%s",
                turn_id,
            )
        return {"defer_queue_resume": True}

    async def _settle_durable_prewrite_failure_async(
        self,
        turn_id: str,
        *,
        outcome: str,
        failure_evidence: dict[str, Any] | None = None,
        resume_successors: bool = True,
        suppress_cancel_rearm: bool = False,
    ) -> dict[str, Any]:
        """Off-loop async variant of ``_settle_durable_prewrite_failure``."""
        retire_ids: set[str] | None = None
        retire_session_id = ""
        if (failure_evidence or {}).get("retire_input") is True:
            def _read_retire() -> tuple[str, set[str]]:
                with self._sqlite_engine().connect() as conn:
                    turn = delivery_store.get_turn(conn, turn_id)
                    sid = str((turn or {}).get("session_id") or "")
                    ids = {
                        str(row["id"])
                        for row in delivery_store.initial_deliveries_for_turn(conn, turn_id)
                        if row["state"] == "claimed"
                    }
                return sid, ids

            retire_session_id, retire_ids = await self._run_off_loop(_read_retire)
        result = await self._terminalize_durable_turn_async(
            turn_id,
            "not_written",
            settled_by=outcome,
            evidence_kind="definitive_prewrite_failure",
            evidence={"reason": outcome, **(failure_evidence or {})},
            retire_unwritten_delivery_ids=retire_ids,
            retire_unwritten_attempt_outcome="not_written",
            resume_successors=resume_successors,
            suppress_cancel_rearm=suppress_cancel_rearm,
        )
        if result.get("changed"):
            if retire_ids and retire_session_id:
                self._publish_queue_update(retire_session_id)
            return result

        def _read_rerun_turn() -> dict[str, Any] | None:
            with self._sqlite_engine().connect() as conn:
                return delivery_store.get_turn(conn, turn_id)

        turn = await self._run_off_loop(_read_rerun_turn)
        if (
            turn is None
            or turn["state"] != "active"
            or turn.get("backend") not in delivery_store.RESTART_BACKENDS
            or not delivery_store.restart_receipt(turn)
        ):
            return result
        return await self._terminalize_durable_turn_async(
            turn_id,
            "failed",
            settled_by=outcome,
            evidence_kind="rerun_failed_before_dispatch",
            evidence={"reason": outcome, **(failure_evidence or {})},
            suppress_cancel_rearm=suppress_cancel_rearm,
        )

    async def _reconcile_durable_runner_release_async(
        self,
        turn_id: str,
        *,
        cancelled: bool,
        failed: bool,
        prewrite_refused: bool,
        definitive_prewrite_exit: bool,
        settled_by: str | None,
        terminal_is_error: bool,
        cancel_defers_queue_resume: bool = False,
        failure_evidence: dict[str, Any] | None = None,
        terminal_commit: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Off-loop async variant of ``_reconcile_durable_runner_release``."""
        from core.runtime_work import land_step

        told_to_resend = (failure_evidence or {}).get("retire_input") is True
        try:
            if terminal_commit is not None:
                committed_settlement = (
                    str(terminal_commit.get("settled_by") or "") or settled_by
                )
                resume = not cancelled or (
                    (settled_by or SETTLED_BY_NO_TERMINAL_RESULT) == SETTLED_BY_STOPPED
                    and not cancel_defers_queue_resume
                )
                result = await self._terminalize_durable_turn_async(
                    turn_id,
                    self._durable_terminal_outcome(
                        is_error=terminal_is_error,
                        settled_by=committed_settlement,
                    ),
                    settled_by=committed_settlement or SETTLED_BY_TERMINAL_RESULT,
                    evidence_kind="terminal_result",
                    evidence=terminal_commit["evidence"],
                    resume_successors=resume,
                    suppress_cancel_rearm=True,
                )
                can_settle_prewrite = told_to_resend or (definitive_prewrite_exit and not cancelled)
                if can_settle_prewrite and (result.get("contended") or result.get("completion_pending")):
                    # The retry can be the first write to check start acceptance.
                    # Join it before deciding whether the failure notice needs the fallback.
                    result = await self._join_terminal_cleanup(turn_id)
                if not (can_settle_prewrite and result.get("reason") == "start_acceptance_unproven"):
                    if not resume:
                        result["defer_queue_resume"] = True
                    return result
            if cancelled:
                interruption = settled_by or SETTLED_BY_NO_TERMINAL_RESULT
                resume_after_cancel = bool(
                    interruption == SETTLED_BY_STOPPED
                    and not cancel_defers_queue_resume
                )
                if told_to_resend:
                    result = await self._settle_durable_prewrite_failure_async(
                        turn_id,
                        outcome=interruption,
                        failure_evidence=failure_evidence,
                        resume_successors=resume_after_cancel,
                        suppress_cancel_rearm=True,
                    )
                    if not resume_after_cancel:
                        result["defer_queue_resume"] = True
                    return result
                result = await self._terminalize_durable_turn_async(
                    turn_id,
                    NON_COMPLETING_TURN_SETTLEMENTS.get(interruption, "failed"),
                    settled_by=interruption,
                    evidence_kind=(
                        "service_shutdown"
                        if interruption == SETTLED_BY_RESTARTED
                        else "runner_release"
                    ),
                    evidence=(
                        {"reason": "scheduled_service_shutdown"}
                        if interruption == SETTLED_BY_RESTARTED
                        else None
                    ),
                    resume_successors=resume_after_cancel,
                    suppress_cancel_rearm=True,
                )
                if not resume_after_cancel:
                    result["defer_queue_resume"] = True
                return result
            if failed:
                def _mark_dispatch_failure() -> None:
                    with self._sqlite_engine().begin() as conn:
                        reserve_write_lock(conn)
                        turn = delivery_store.get_turn(conn, turn_id)
                        if turn is not None and turn["state"] == "starting":
                            delivery_store.mark_start_unknown(
                                conn,
                                turn_id,
                                expected_version=int(turn["version"]),
                                receipt={"reason": "runner_dispatch_failure"},
                            )

                step, _cancelled = await land_step(self._run_off_loop(_mark_dispatch_failure))
                step.result()
                return {"defer_queue_resume": True}
            if prewrite_refused:
                return await self._settle_durable_prewrite_failure_async(
                    turn_id,
                    outcome=SETTLED_BY_REFUSED_CONCURRENT_TURN,
                    suppress_cancel_rearm=True,
                )
            if definitive_prewrite_exit:
                if settled_by == SETTLED_BY_STOPPED:
                    def _read_claimed_initial_ids() -> set[str]:
                        with self._sqlite_engine().connect() as conn:
                            return {
                                str(row["id"])
                                for row in delivery_store.initial_deliveries_for_turn(
                                    conn,
                                    turn_id,
                                )
                                if row["state"] == "claimed"
                            }

                    initial_delivery_ids = await self._run_off_loop(_read_claimed_initial_ids)
                    return await self._terminalize_durable_turn_async(
                        turn_id,
                        "not_written",
                        settled_by=SETTLED_BY_STOPPED,
                        evidence_kind="user_stop_before_native_write",
                        evidence={"reason": "prewrite_canceled"},
                        retire_unwritten_delivery_ids=initial_delivery_ids,
                        retire_unwritten_attempt_outcome="canceled",
                        suppress_cancel_rearm=True,
                    )
                return await self._settle_durable_prewrite_failure_async(
                    turn_id,
                    outcome=SETTLED_BY_NO_TERMINAL_RESULT,
                    failure_evidence=failure_evidence,
                    suppress_cancel_rearm=True,
                )
            if settled_by is not None:
                return await self._terminalize_durable_turn_async(
                    turn_id,
                    self._durable_terminal_outcome(
                        is_error=terminal_is_error,
                        settled_by=settled_by,
                    ),
                    settled_by=settled_by,
                    evidence_kind="runner_release",
                    suppress_cancel_rearm=True,
                )
        except Exception:
            logger.exception(
                "normal turn durable terminal reconciliation deferred for Turn=%s",
                turn_id,
            )
        return {"defer_queue_resume": True}

    async def terminalize_turn(self, turn_id: str, *, outcome: str = "completed") -> bool:
        result = await self._terminalize_durable_turn_async(
            turn_id,
            outcome,
            settled_by="explicit_terminalize",
            evidence_kind="explicit_terminalize",
        )
        successor_id = str(result.get("successor_turn_id") or "")
        if successor_id:
            await self._start_persisted_turn(successor_id)
        elif result.get("changed") and not result.get("defer_queue_resume"):
            def _read_terminal() -> dict[str, Any] | None:
                with self._sqlite_engine().connect() as conn:
                    return delivery_store.get_turn(conn, turn_id)

            terminal = await self._run_off_loop(_read_terminal)
            if terminal is not None:
                await self.drain_delivery_queue(str(terminal["session_id"]))
        return bool(result.get("changed"))

    async def _run_pending_interrupt(
        self,
        session_id: str,
        logical_turn_id: str,
        *,
        expected_state: str | None = None,
        expected_version: int | None = None,
        expected_control_state: str | None = None,
        expected_control_attempt_id: str | None = None,
        expected_native_turn_id: str | None = None,
        expected_successor_delivery_id: str | None = None,
        expected_successor_turn_id: str | None = None,
        retry_control: tuple | None = None,
    ) -> bool | None:
        if logical_turn_id in self._dispatching_interrupts:
            return False
        note = self._early_stops.get(logical_turn_id)
        if logical_turn_id in self._signaling_stops or (note and note.task and not note.task.done()):
            # Keep a wake already owed until it can consume the early receipt.
            return None if retry_control is not None else False
        with self._sqlite_engine().begin() as conn:
            acquired = _try_reserve_write_lock(conn)
            pending = delivery_store.pending_control_for_turn(conn, logical_turn_id)
            if opencode_owner.waiting(pending):
                return False
            if pending is None or pending["state"] != "active" or (note and pending["control_state"] != "pending"):
                return False
            if (
                str(pending.get("session_id") or "") != session_id
                or (
                    expected_version is not None
                    and (
                        int(pending.get("version") or 0) != expected_version
                        or str(pending.get("state") or "")
                        != str(expected_state or "")
                        or str(pending.get("control_state") or "")
                        != str(expected_control_state or "")
                        or str(pending.get("control_attempt_id") or "")
                        != str(expected_control_attempt_id or "")
                        or str(
                            pending.get("control_expected_native_turn_id") or ""
                        )
                        != str(expected_native_turn_id or "")
                        or str(pending.get("control_successor_delivery_id") or "")
                        != str(expected_successor_delivery_id or "")
                        or str(pending.get("control_successor_turn_id") or "")
                        != str(expected_successor_turn_id or "")
                    )
                )
            ):
                return False
            # Neither a native rebind nor superseding a replacement lifts the Stop owed.
            control = pending["control_attempt_id"], pending["control_state"]
            if retry_control and retry_control != control:
                return False
            if not acquired:
                self._record_control("interrupt", f"{logical_turn_id}:{control[0]}", partial(
                    self._run_pending_interrupt, session_id, logical_turn_id, retry_control=control,
                ), bounded=pending["control_state"] != "pending")
                return None
            claimed = delivery_store.cas_turn(
                conn,
                logical_turn_id,
                expected_version=int(pending["version"]),
                expected_states=("active",),
                values={"control_state": "interrupting"},
            )
        if claimed is not None:
            await self._interrupt_durable_turn(
                session_id, logical_turn_id, attempt_id=claimed["control_attempt_id"], recovery=True,
            )
            return True
        return False

    @staticmethod
    def _delivery_ack_target(delivery: dict[str, Any]) -> Optional[str]:
        """Return the message an admission receipt for this Delivery sits on.

        Usually the sender's own message, but a quick-reply callback is
        dispatched with ``message_id=None`` (to bypass platform event dedup) and
        reacts on its bot echo instead. That echo id only survives in the
        durable admission context.
        """

        admission_context = delivery_store.delivery_admission_context(delivery)
        if isinstance(admission_context, dict):
            target = admission_context.get("processing_indicator_message_id")
            if target:
                return str(target)
        payload = delivery_store.delivery_payload(delivery)
        return str(payload.get("native_message_id") or "").strip() or None

    def _delivery_receipt_context(
        self,
        session_id: str,
        delivery: dict[str, Any],
    ) -> Optional["MessageContext"]:
        """Rebuild just enough routing to react on one Delivery's own message."""

        payload = delivery_store.delivery_payload(delivery)
        platform = str(payload.get("platform") or "")
        native_message_id = str(payload.get("native_message_id") or "").strip()
        target = self._delivery_ack_target(delivery)
        provenance = delivery_store.scheduled_delivery_provenance(payload)
        if provenance and (origin := provenance["platform_specific"].get("im_origin")):
            return None if origin.get("platform") == "avibe" else im_receipt_context(origin)
        if not platform or platform == "avibe" or not target:
            # Nothing to decorate: only an IM input has a reaction target, and
            # the Workbench composer is P3 (it never reaches a pending steer).
            return None
        context = self._delivery_context(session_id)
        context.platform = platform
        context.message_id = native_message_id or None
        spec = dict(context.platform_specific or {})
        spec["processing_indicator_message_id"] = target
        context.platform_specific = spec
        return context

    async def _report_delivery_receipts(
        self,
        session_id: str,
        deliveries: list[dict[str, Any]],
        *,
        state: str,
        admission: str = "",
    ) -> None:
        """Report the admission outcome of Deliveries settled away from ingress.

        The admission call that returned ``pending_steer`` already told the
        sender its message was queued, but the attempt that resolves it runs
        later (``_run_pending_steers``, recovery) and its result is consumed
        there, not by the ingress caller — so this is the only place that can
        report that the message joined the running turn (✍️), was definitively
        refused (🤷), or is still unconfirmed (🤔).
        """

        indicator = getattr(self.controller, "processing_indicator", None)
        ack = getattr(indicator, "ack_delivery_state", None)
        if not callable(ack):
            return
        for delivery in deliveries or []:
            try:
                context = self._delivery_receipt_context(session_id, delivery)
                if context is None:
                    continue
                await ack(context, state=state, admission=admission)
            except Exception as err:
                logger.debug("Failed to report admission receipt: %s", err)

    async def _run_pending_steers(
        self, session_id: str, logical_turn_id: str, context: "MessageContext",
    ) -> bool | None:
        # Native start and recovery can both reach the same pending batch.
        if logical_turn_id in self._draining_pending:
            return False
        self._draining_pending.add(logical_turn_id)
        try:
            return await self._drain_pending_steers(session_id, logical_turn_id, context)
        finally:
            self._draining_pending.discard(logical_turn_id)

    async def _drain_pending_steers(
        self,
        session_id: str,
        logical_turn_id: str,
        context: "MessageContext",
    ) -> bool | None:
        while True:
            with self._sqlite_engine().begin() as conn:
                if not _try_reserve_write_lock(conn):
                    self._record_control("steer", logical_turn_id, partial(
                        self._run_pending_steers, session_id, logical_turn_id, context,
                    ))
                    return None
                turn = delivery_store.get_turn(conn, logical_turn_id)
                if (
                    turn is None
                    or turn["session_id"] != session_id
                    or turn["state"] != "active"
                    or opencode_owner.waiting(turn)
                    or delivery_store.pending_control_for_turn(conn, logical_turn_id)
                    is not None
                ):
                    return False
                native_turn_id = str(turn.get("native_turn_id") or "").strip()
                pending = delivery_store.pending_steer_for_turn(conn, logical_turn_id)
                if not native_turn_id or pending is None:
                    return False
                attempt_id = str(pending.get("current_attempt_id") or "")
                pending_batch = delivery_store.attempt_deliveries(conn, attempt_id)
                if not attempt_id or not pending_batch:
                    return False
                claimed_batch = delivery_store.open_steer_attempt_batch(
                    conn,
                    deliveries=pending_batch,
                    turn_id=logical_turn_id,
                    attempt_id=attempt_id,
                    expected_native_turn_id=native_turn_id,
                )
                if not claimed_batch:
                    continue
                backend = str(turn["backend"])
            result = await self._dispatch_steer_batch(
                backend,
                claimed_batch,
                logical_turn_id=logical_turn_id,
                native_turn_id=native_turn_id,
                attempt_id=attempt_id,
                context=context,
            )
            # Every row of the attempt settles together, so the leader's outcome
            # is the batch's outcome: accepted upgrades 👌 to ✍️, a definitive
            # refusal after the Session went inactive retires it to 🤷, and an
            # unconfirmed receipt reports 🤔.
            await self._report_delivery_receipts(
                session_id,
                claimed_batch,
                state=result.state,
                admission=result.admission,
            )

    def _publish_materialized_delivery_sync(self, delivery_id: str, *successors: str) -> None:
        """Read and publish one accepted immutable Message off the controller event loop."""

        if delivery_id.startswith("~quota_"):
            quota_notices.publish(self._sqlite_engine(), delivery_id)
            # Acceptance creates a model input. Only actual progress publishes its label.
            return
        try:
            from storage.agent_session_rows import bot_handle_for_session

            with self._sqlite_engine().connect() as conn:
                # The row shown in the room the words were said in, not what the partner remembers.
                row = messages_service.get_message(conn, shown_id(delivery_id))
                person = (delivery_store.get_delivery(conn, delivery_id) or {}).get("session_id")
                # Acceptance, not a queue write, opens a delegation. The indexed
                # lookup also covers merged letters and late steer acceptance.
                supervisor = getattr(self.controller, "runtime_work_supervisor", None)
                if supervisor and person and row and row.get("author") == "harness":
                    from core.runtime_work import RuntimeWorkLane

                    try:
                        if conn.scalar(session_delegations.opened_by_message_query(person, delivery_id)):
                            supervisor.notify(RuntimeWorkLane.DELEGATION_SAFETY_NET)
                    except Exception:
                        logger.debug("delegation hint failed; periodic reconciliation will retry", exc_info=True)
                inbox_row = (
                    messages_service.get_inbox_session(
                        conn,
                        str(row.get("session_id") or ""),
                        platform="avibe",
                    )
                    if row is not None and row.get("session_id")
                    else None
                )
                handle = (
                    bot_handle_for_session(conn, person)
                    if row is not None and row.get("type") == "user"
                    else None
                )
            if row is None:
                return
            from core.inbox_events import BOTS_CHANGED_EVENT, bus

            bus.publish("message.new", row)
            if successors:
                from core import revision_events
                for mid in successors:
                    revision_events.publish(self._sqlite_engine(), row['session_id'], mid, new=True, preview=False)
            bus.publish(
                "queue.updated",
                {"session_id": row.get("session_id")},
            )
            bus.publish(
                "session.activity",
                {
                    "session_id": row.get("session_id"),
                    "scope_id": row.get("scope_id"),
                    "event": (
                        "show_event" if row.get("type") == messages_service.ANNOTATION_TYPE else "user_message"
                    ),
                },
            )
            if inbox_row is not None:
                bus.publish("inbox.session.updated", inbox_row)
            if handle:
                # The user's own message, in whichever of its rooms, moves its Bot up every list of Bots (bots.md D13).
                # Mark order_only so cached partner/topic routes stay warm instead of flashing a skeleton on reopen.
                bus.publish(BOTS_CHANGED_EVENT, {"handle": handle, "order_only": True})
        except Exception:
            logger.exception("accepted Delivery publish failed for %s", delivery_id)

    async def _drain_materialized_publishes(self, loop: asyncio.AbstractEventLoop) -> None:
        try:
            while self._materialized_publish_loop is loop and self._materialized_publish_queue:
                did, succ, done = self._materialized_publish_queue.pop(0)
                try:
                    await asyncio.to_thread(self._publish_materialized_delivery_sync, did, *succ)
                finally:
                    if not done.done():
                        done.set_result(None)
        except asyncio.CancelledError:
            if self._materialized_publish_loop is loop:
                while self._materialized_publish_queue:
                    _, _, done = self._materialized_publish_queue.pop(0)
                    if not done.done():
                        done.cancel()
            raise
        finally:
            if self._materialized_publish_loop is loop and self._materialized_publish_task is asyncio.current_task():
                self._materialized_publish_task = None

    def _publish_materialized_delivery(self, delivery_id: str, *successors: str) -> asyncio.Future[None] | None:
        """Publish one accepted immutable Message after its transaction commits.

        When called from a running asyncio event loop (the controller loop), offloads the SQLite
        read onto a serialized FIFO worker thread so a slow or locked database never stalls the loop.
        """
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self._publish_materialized_delivery_sync(delivery_id, *successors)
            return None
        if self._materialized_publish_loop is not loop:
            self._materialized_publish_loop = loop
            self._materialized_publish_queue = []
            self._materialized_publish_task = None
        done: asyncio.Future[None] = loop.create_future()
        self._materialized_publish_queue.append((delivery_id, successors, done))
        if self._materialized_publish_task is None or self._materialized_publish_task.done():
            self._materialized_publish_task = loop.create_task(
                self._drain_materialized_publishes(loop),
                name="materialized-delivery-publish",
            )
        return done

    async def _publish_materialized_delivery_async(self, delivery_id: str, *successors: str) -> None:
        done = self._publish_materialized_delivery(delivery_id, *successors)
        if done is not None:
            await asyncio.shield(done)

    @staticmethod
    def _publish_queue_update(session_id: str) -> None:
        try:
            from core.inbox_events import bus

            bus.publish("queue.updated", {"session_id": session_id})
        except Exception:
            logger.exception("Delivery queue update publish failed for %s", session_id)

    def _publish_terminal_inbox_update(self, session_id: str) -> None:
        """Publish the Inbox projection only after terminal ownership commits."""

        try:
            with self._sqlite_engine().connect() as conn:
                inbox_row = messages_service.get_inbox_session(
                    conn,
                    session_id,
                    platform="avibe",
                )
            if inbox_row is None:
                return
            from core.inbox_events import bus

            bus.publish("inbox.session.updated", inbox_row)
        except Exception:
            logger.debug(
                "terminal Inbox projection failed for Session=%s",
                session_id,
                exc_info=True,
            )

    async def record_claude_thread(self, turn_id: str, primary: str, thread: str) -> None:
        await self._join_pending_native_start(turn_id)

        def write():
            with self._sqlite_engine().begin() as conn:
                reserve_write_lock(conn)
                delivery_store.record_claude_thread(conn, turn_id, primary, thread)

        await self._run_off_loop(write)

    async def record_acp_evidence(self, turn_id: str, native: str, owner: dict | None) -> None:
        """First response opens eligibility; close it before handling a returned prompt."""
        await self._join_pending_native_start(turn_id)

        def write():
            with self._sqlite_engine().begin() as conn:
                reserve_write_lock(conn)
                delivery_store.record_acp_evidence(conn, turn_id, native, owner)

        await self._run_off_loop(write)

    async def fence_native_restart(self, context: MessageContext) -> None:
        """Spend this generation's one native write, after all the blocking setup."""
        from core.restart_resume import record_resume_dispatch, restart_resume_plan, resume_dispatch, resume_dispatch_ready

        spec = context.platform_specific
        resume = spec["native_restart"]
        turn_id = spec["turn_token"]
        expected = resume["receipt"]

        def claim():
            with self._sqlite_engine().begin() as conn:
                reserve_write_lock(conn)
                turn = delivery_store.get_turn(conn, turn_id)
                if (not turn or turn["backend"] != resume["backend"] or turn.get("native_turn_id")
                        or not resume_dispatch_ready(turn, expected)
                        or resume_dispatch(conn, turn) != {**expected, "phase": "consumed"}
                        or restart_resume_plan(conn, turn) != "rerun"
                        or delivery_store.recorded_execution(turn).get("thread_id") != resume["thread_id"]):
                    raise RuntimeError("restart no longer owns Turn")
                record_resume_dispatch(conn, turn, {**expected, "phase": "writing"})

        if self._resume_dispatch_fenced(resume["epoch"]) or turn_id in self._early_stops:
            raise RuntimeError("interrupted while reopening Turn")
        await self._run_off_loop(claim)
        if self._resume_dispatch_fenced(resume["epoch"]) or turn_id in self._early_stops:
            raise RuntimeError("interrupted while reopening Turn")

    @track_read_op("delivery_tx")
    def _commit_native_start_db(
        self,
        *,
        session_id: str,
        logical_turn_id: str,
        runtime_key: str,
        runtime_turn_id: str,
        native_turn_id: str | None,
        execution: dict[str, Any] | None,
        handoff_id: str,
        handed_at: str | None = None,
    ) -> tuple[list[dict[str, Any]], bool, bool] | None:
        if not self._durable_schema_available():
            return None
        with self._sqlite_engine().begin() as conn:
            reserve_write_lock(conn)
            turn = delivery_store.get_turn(conn, logical_turn_id)
            if turn is None or turn["session_id"] != session_id or opencode_owner.waiting(turn):
                return None
            bound = delivery_store.bind_native_start(
                conn,
                logical_turn_id,
                expected_version=int(turn["version"]),
                runtime_key=runtime_key,
                runtime_turn_id=runtime_turn_id,
                native_turn_id=native_turn_id,
                # The request a Vibey Turn runs with, so a rerun after a restart keeps it.
                execution=execution,
            )
            materialized: list[dict[str, Any]] = []
            if bound is not None and handoff_id:
                # The new backend accepted the turn that carried the switch
                # handoff; once the row also holds its native, later turns
                # continue that conversation without one.
                accept_backend_handoff(conn, session_id, handoff_id)
            if bound is not None:
                materialized = delivery_store.materialize_start_acceptance(
                    conn,
                    turn_id=logical_turn_id,
                    evidence={
                        "kind": "native_start",
                        "runtime_key": runtime_key,
                        "runtime_turn_id": runtime_turn_id,
                        "native_turn_id": native_turn_id,
                    },
                    handed_at=handed_at,
                )
                if not materialized:
                    raise RuntimeError("native start could not materialize initial Delivery batch")
            has_pending_interrupt = bool(
                bound is not None
                and delivery_store.pending_control_for_turn(conn, logical_turn_id)
            )
            has_pending_steer = bool(
                bound is not None
                and native_turn_id
                and not has_pending_interrupt
                and delivery_store.pending_steer_for_turn(conn, logical_turn_id)
            )
        if bound is not None:
            self._wake_after_start(logical_turn_id)
        return materialized, has_pending_interrupt, has_pending_steer

    def retry_vibey_start_receipt(self, context: 'MessageContext') -> None:
        """The waiting adapter still owns this native start. Re-record it, never dispatch it again."""
        from modules.agents.base import AGENT_RUNTIME_TURN_KEY, AGENT_RUNTIME_TURN_TOKEN

        payload = context.platform_specific or {}
        if payload.get('turn_token') in self._handed_unrecorded and not self._shutting_down:
            self.schedule_native_start(context, backend='vibey', runtime_key=payload[AGENT_RUNTIME_TURN_KEY],
                                       runtime_turn_id=payload[AGENT_RUNTIME_TURN_TOKEN])

    def schedule_native_start(
        self,
        context: "MessageContext",
        *,
        backend: str,
        runtime_key: str,
        runtime_turn_id: str,
    ) -> asyncio.Task[None] | None:
        """Schedule the durable native-start SQLite commit off the controller loop.

        In-memory runtime gate state and adapter identity lookup happen
        synchronously on the loop before returning. All callers that observe or
        transition the same Turn/Session (terminalization, steer, cancel,
        deliver, lifecycle) await this task before touching the durable Turn.
        Falls back to synchronous ``on_native_start`` when no event loop runs.
        """
        payload = getattr(context, "platform_specific", None) or {}
        logical_turn_id = str(payload.get("turn_token") or "").strip()
        session_id = self.controller._session_id_from_context(context) if self.controller else None
        if not logical_turn_id or not session_id:
            return None
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return self.on_native_start(
                context,
                backend=backend,
                runtime_key=runtime_key,
                runtime_turn_id=runtime_turn_id,
            )
        pending_map = getattr(self, "_pending_native_starts", None)
        if pending_map is None:
            pending_map = {}
            self._pending_native_starts = pending_map
        existing = pending_map.get(logical_turn_id)
        if existing is not None and not existing.task.done():
            return existing.task
        handed_at = self._handed_unrecorded.pop(logical_turn_id, None) or delivery_store.turn_now_iso()
        execution_raw = payload.get("vibey_execution" if backend == "vibey" else "run_route")
        execution = dict(execution_raw) if isinstance(execution_raw, dict) else None
        handoff_id = str(payload.get(BACKEND_HANDOFF_TURN_KEY) or "").strip()
        try:
            identity = self._active_identity(backend, session_id, logical_turn_id)
            native_turn_id = identity[1] if identity and identity[0] == logical_turn_id else None
        except Exception:
            self._handed_unrecorded[logical_turn_id] = handed_at
            logger.exception(
                "durable native start identity lookup deferred to reconciliation for Turn=%s",
                logical_turn_id,
            )
            return None

        async def _commit_off_loop() -> None:
            from core.runtime_work import land_step

            result: tuple[list[dict[str, Any]], bool, bool] | None = None
            last = False
            try:
                for wait in (*self.NATIVE_START_RECORD_RETRY_DELAYS, None):
                    step, _cancelled = await land_step(
                        self._run_off_loop(
                            partial(
                                self._commit_native_start_db,
                                session_id=session_id,
                                logical_turn_id=logical_turn_id,
                                runtime_key=runtime_key,
                                runtime_turn_id=runtime_turn_id,
                                native_turn_id=native_turn_id,
                                execution=execution,
                                handoff_id=handoff_id,
                                handed_at=handed_at,
                            )
                        )
                    )
                    try:
                        result = step.result()
                        break
                    except OperationalError as exc:
                        # A busy database must not cost the Turn its voice: until its start is on record, no other program
                        # than Vibey may speak in it (``turn_speech.of_a_shell``).
                        if wait is None or last or not _is_sqlite_busy(exc):
                            raise
                        logger.warning("the start of Turn=%s is recorded again in %ss", logical_turn_id, wait, exc_info=True)
                    try:
                        await asyncio.wait_for(awaited.wait(), wait)
                        last = True
                    except asyncio.TimeoutError:
                        pass
            except Exception:
                self._handed_unrecorded[logical_turn_id] = handed_at
                logger.exception(
                    "durable native start binding deferred to reconciliation for Turn=%s",
                    logical_turn_id,
                )
            finally:
                current = pending_map.get(logical_turn_id)
                if current is not None and current.task is asyncio.current_task():
                    pending_map.pop(logical_turn_id, None)
            if result is None:
                return
            materialized, has_pending_interrupt, has_pending_steer = result
            if materialized:
                await self._publish_materialized_delivery_async(
                    str(materialized[0].get("message_id") or materialized[0]["id"]), *materialized[0].get('_successors', ())
                )
            if logical_turn_id in self._pending_terminals:
                return
            if has_pending_interrupt:
                asyncio.create_task(
                    self._run_pending_interrupt(session_id, logical_turn_id),
                    name=f"durable-interrupt:{session_id}",
                )
            elif has_pending_steer:
                asyncio.create_task(
                    self._run_pending_steers(session_id, logical_turn_id, context),
                    name=f"durable-steer:{session_id}",
                )
            browser = getattr(self, "browser_channel", None)
            if browser is not None and materialized and self.browser_receiving_turn_live(session_id, logical_turn_id):
                # A claim can still fail before the backend takes the input.
                # Continue the hold only after native start commits acceptance.
                await self._run_browser_hook(
                    browser.resume_reply, session_id, logical_turn_id, role="initial",
                    delivery_ids=tuple(str(row["id"]) for row in materialized),
                )

        awaited = asyncio.Event()
        task = loop.create_task(_commit_off_loop(), name=f"durable-native-start:{logical_turn_id}")
        entry = _PendingNativeStart(
            session_id=session_id,
            turn_id=logical_turn_id,
            runtime_turn_id=runtime_turn_id,
            task=task,
            awaited=awaited,
        )
        pending_map[logical_turn_id] = entry

        def _cleanup(finished: asyncio.Task[None]) -> None:
            current = pending_map.get(logical_turn_id)
            if current is entry and current.task is finished:
                pending_map.pop(logical_turn_id, None)

        task.add_done_callback(_cleanup)
        return task

    def on_native_start(
        self,
        context: "MessageContext",
        *,
        backend: str,
        runtime_key: str,
        runtime_turn_id: str,
    ) -> asyncio.Task[None] | None:
        payload = getattr(context, "platform_specific", None) or {}
        logical_turn_id = str(payload.get("turn_token") or "").strip()
        session_id = self.controller._session_id_from_context(context) if self.controller else None
        if not logical_turn_id or not session_id:
            return None
        execution = payload.get("vibey_execution" if backend == "vibey" else "run_route")
        execution = execution if isinstance(execution, dict) else None
        handoff_id = str(payload.get(BACKEND_HANDOFF_TURN_KEY) or "").strip()
        try:
            identity = self._active_identity(backend, session_id, logical_turn_id)
            native_turn_id = identity[1] if identity and identity[0] == logical_turn_id else None
            committed = self._commit_native_start_db(
                session_id=session_id,
                logical_turn_id=logical_turn_id,
                runtime_key=runtime_key,
                runtime_turn_id=runtime_turn_id,
                native_turn_id=native_turn_id,
                execution=execution,
                handoff_id=handoff_id,
            )
        except Exception:
            logger.exception(
                "durable native start binding deferred to reconciliation for Turn=%s",
                logical_turn_id,
            )
            return None
        if committed is None:
            return None
        materialized, has_pending_interrupt, has_pending_steer = committed
        if materialized:
            self._publish_materialized_delivery_sync(
                str(materialized[0].get("message_id") or materialized[0]["id"]), *materialized[0].get('_successors', ())
            )
        if has_pending_interrupt:
            return asyncio.create_task(
                self._run_pending_interrupt(session_id, logical_turn_id),
                name=f"durable-interrupt:{session_id}",
            )
        if has_pending_steer:
            return asyncio.create_task(
                self._run_pending_steers(session_id, logical_turn_id, context),
                name=f"durable-steer:{session_id}",
            )
        return None

    async def _resume_after_native_terminal(
        self,
        session_id: str,
        logical_turn_id: str,
    ) -> None:
        try:
            current = self.in_flight.get(session_id)
            if current is not None and current.logical_turn_id == logical_turn_id:
                await asyncio.gather(current.task, return_exceptions=True)
            await self._resume_post_terminal(session_id)
        except Exception:
            logger.exception(
                "failed to resume durable Session after native terminal: %s",
                session_id,
            )

    def on_native_terminal(
        self,
        context: "MessageContext",
        *,
        outcome: str,
    ) -> asyncio.Task[None] | None:
        payload = getattr(context, "platform_specific", None) or {}
        logical_turn_id = str(payload.get("turn_token") or "").strip()
        runtime_turn_id = str(payload.get("agent_runtime_turn_token") or "").strip()
        if not logical_turn_id:
            return None
        if not self._durable_schema_available():
            return None
        if outcome == "terminal":
            get_sink = getattr(self.controller, "get_turn_sink", None)
            if callable(get_sink):
                try:
                    sink = get_sink(resolve_turn_sink_key(self.controller, context))
                except Exception:
                    logger.debug("failed to inspect native terminal Turn sink", exc_info=True)
                else:
                    if (
                        isinstance(sink, dict)
                        and sink.get("done_event") is not None
                        and str(sink.get("turn_token") or "") == logical_turn_id
                    ):
                        # The result hook captured this exact sink before output
                        # delivery. Its waiter owns the authoritative completed /
                        # failed / canceled outcome after sink settlement.
                        return None
        pending_start = getattr(self, "_pending_native_starts", {}).get(logical_turn_id)
        if pending_start is not None and not pending_start.task.done():
            if pending_start.runtime_turn_id and runtime_turn_id != pending_start.runtime_turn_id:
                return None
            semantic_outcome = outcome if outcome in {
                "completed",
                "failed",
                "canceled",
                "not_written",
            } else "completed"
            pending = self._pending_terminals.get(logical_turn_id)
            if pending is None:
                pending = _PendingDurableTerminal(
                    session_id=pending_start.session_id,
                    turn_id=logical_turn_id,
                    outcome=semantic_outcome,
                    settled_by="native_terminal",
                    evidence_kind="native_terminal",
                    evidence={"reported_outcome": outcome},
                    resume_successors=True,
                )
                self._pending_terminals[logical_turn_id] = pending
            return self._ensure_terminal_completion(pending)
        with self._sqlite_engine().connect() as conn:
            turn = delivery_store.get_turn(conn, logical_turn_id)
        if turn is None or turn["state"] not in delivery_store.TURN_OWNER_STATES:
            return None
        expected_runtime_id = str(turn.get("runtime_turn_id") or "").strip()
        if expected_runtime_id and runtime_turn_id != expected_runtime_id:
            return None
        session_id = str(turn["session_id"])
        semantic_outcome = outcome if outcome in {
            "completed",
            "failed",
            "canceled",
            "not_written",
        } else "completed"
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if loop is not None:
            pending = self._pending_terminals.get(logical_turn_id)
            owns_resume = False
            if pending is None:
                pending = _PendingDurableTerminal(
                    session_id=session_id,
                    turn_id=logical_turn_id,
                    outcome=semantic_outcome,
                    settled_by="native_terminal",
                    evidence_kind="native_terminal",
                    evidence={"reported_outcome": outcome},
                    resume_successors=True,
                    is_delivered_outcome=False,
                    auto_resume_on_complete=False,
                )
                self._pending_terminals[logical_turn_id] = pending
                owns_resume = True
            completion_task = self._ensure_terminal_completion(pending)

            async def _finish_native_terminal() -> None:
                try:
                    result = await asyncio.shield(completion_task)
                    if not owns_resume or not pending.resume_successors:
                        return
                    current = self.in_flight.get(session_id)
                    should_resume = bool(result.get("successor_turn_id")) or (
                        current is None and not bool(result.get("defer_queue_resume"))
                    )
                    if result.get("changed") and should_resume:
                        await self._resume_after_native_terminal(session_id, logical_turn_id)
                except Exception:
                    logger.exception(
                        "native terminal completion/resume failed for Turn=%s",
                        logical_turn_id,
                    )

            task = loop.create_task(
                _finish_native_terminal(),
                name=f"durable-terminal-resume:{session_id}",
            )
            tracked = getattr(self, "_native_terminal_tasks", None)
            if tracked is None:
                tracked = set()
                self._native_terminal_tasks = tracked
            tracked.add(task)
            task.add_done_callback(tracked.discard)
            return task
        result = self._terminalize_durable_turn(
            logical_turn_id,
            semantic_outcome,
            settled_by="native_terminal",
            evidence_kind="native_terminal",
            evidence={"reported_outcome": outcome},
        )
        current = self.in_flight.get(session_id)
        should_resume = bool(result.get("successor_turn_id")) or (
            current is None and not bool(result.get("defer_queue_resume"))
        )
        if result.get("changed") and should_resume:
            return asyncio.create_task(
                self._resume_after_native_terminal(session_id, logical_turn_id),
                name=f"durable-terminal-resume:{session_id}",
            )
        return None

    def has_close_after_successor(self, session_id: str, completed_turn_id: str) -> bool:
        """Read durable successor ownership before disposing a completed runtime.

        Unlike the UI projection in ``turn_state``, a failed read must propagate:
        uncertainty is not permission to stop a possibly active successor.
        """
        if not self._durable_schema_available():
            return False
        with self._sqlite_engine().connect() as conn:
            queued = conn.execute(
                select(delivery_rows.c.id)
                .where(delivery_rows.c.session_id == session_id)
                .where(delivery_rows.c.state == "queued")
                .limit(1)
            ).first()
            if queued is not None:
                return True
            successor = conn.execute(
                delivery_store.open_turn_keys(
                    session_turn_rows.c.session_id == session_id,
                    session_turn_rows.c.id != completed_turn_id,
                ).limit(1)
            ).first()
            return successor is not None

    def scan_runtime_delivery_recovery(
        self,
        *,
        limit: int,
        occupied: frozenset[str],
        cursor: str | None = None,
        deferred_outage_ids: frozenset[str] = frozenset(),
    ) -> tuple[list[RuntimeDeliveryObservation], bool]:
        """Return a bounded keyset page of exact Session recovery owners."""

        if not cursor:
            from storage import quota_episode

            self._quota_due_cursor = quota_episode.drain(
                self._sqlite_engine(), getattr(self, "_quota_due_cursor", ""), self.TERMINAL_WRITE_RETRY_SECONDS + 1,
                schedule_room=self._schedule_quota_room,
            )
        page_limit = max(1, int(limit))
        with self._sqlite_engine().connect() as conn:
            # Probe owners and FIFO heads only for sessions with queued work.
            queued = select(delivery_rows.c.session_id).where(delivery_rows.c.state == "queued")
            if cursor:
                queued = queued.where(delivery_rows.c.session_id > cursor)
            if occupied:
                queued = queued.where(~delivery_rows.c.session_id.in_(occupied))
            queued_sessions = queued.distinct().subquery("queued_sessions")
            # A correlated semi-join keeps SQLite from driving the query from
            # all active sessions when ANALYZE overestimates the queued set.
            active_session = exists(
                select(agent_sessions.c.id).where(
                    agent_sessions.c.id == queued_sessions.c.session_id,
                    agent_sessions.c.status == "active",
                )
            )
            live_turn = exists(
                select(session_turn_rows.c.id).where(
                    session_turn_rows.c.session_id == queued_sessions.c.session_id,
                    delivery_store.live_turn_predicate(),
                )
            )
            head_id = delivery_store.queued_head_id(queued_sessions.c.session_id)
            open_query = (
                select(
                    queued_sessions.c.session_id,
                    literal("open_head").label("kind"),
                    delivery_rows.c.id.label("delivery_id"),
                    delivery_rows.c.state.label("delivery_state"),
                    delivery_rows.c.version.label("delivery_version"),
                    delivery_rows.c.current_attempt_id.label("delivery_attempt_id"),
                    delivery_rows.c.current_target_turn_id.label(
                        "delivery_target_turn_id"
                    ),
                    delivery_rows.c.current_expected_native_turn_id.label(
                        "delivery_expected_native_turn_id"
                    ),
                    delivery_rows.c.delivery_history_json,
                    literal(None).label("turn_id"),
                    literal(None).label("turn_state"),
                    literal(None).label("turn_version"),
                    literal(None).label("start_attempt_id"),
                    literal(None).label("native_turn_id"),
                )
                .select_from(queued_sessions)
                .join(delivery_rows, delivery_rows.c.id == head_id)
                .where(active_session, ~live_turn)
                .order_by(
                    queued_sessions.c.session_id,
                    delivery_rows.c.submitted_at,
                    delivery_rows.c.id,
                )
                .limit(page_limit + 1)
            )
            open_rows = [dict(row) for row in conn.execute(open_query).mappings()]
            # Don't send a whole page back to the writer while the same lot
            # is starting. The writer still makes the authoritative decision.
            full = bool(open_rows) and self._waiting_for_start(conn)
            for row in open_rows:
                row["outage_route"] = delivery_store.outage_route(conn, row)
                if (
                    row["outage_route"] is not None and (full or row["delivery_id"] in deferred_outage_ids)
                    or row["outage_route"] is None and delivery_store.waiting_for_external_input(row)
                ):
                    ordinary = delivery_store.claimable_fifo_head(conn, str(row["session_id"]))
                    if ordinary is None:
                        # The FIFO probe already proved there is nothing to drain.
                        # Keep the key for pagination, not a one-second retry.
                        row["awaits_input"] = full or row["outage_route"] is None
                    else:
                        row.update(
                            delivery_id=ordinary["id"], delivery_state=ordinary["state"],
                            delivery_version=ordinary["version"], delivery_attempt_id=ordinary["current_attempt_id"],
                            delivery_target_turn_id=ordinary["current_target_turn_id"],
                            delivery_expected_native_turn_id=ordinary["current_expected_native_turn_id"],
                            delivery_history_json=ordinary["delivery_history_json"], outage_route=None,
                        )
                if full and not row.get('awaits_input'):
                    head = delivery_store.get_delivery(conn, row['delivery_id'])
                    if head and not self._starts_for_person(conn, [head], preview=True):
                        row['awaits_input'] = True

            # The inclusive lower bound covers every NOT NULL text key, including
            # the empty string, and gives SQLite an index range even on page one.
            sid = session_turn_rows.c.session_id
            turn_page = sid > cursor if cursor else sid >= ""
            if occupied:
                turn_page = and_(turn_page, ~sid.in_(occupied))
            # Merge the two indexes in session order. OFFSET 0 keeps SQLite
            # from flattening the union and sorting via terminal history.
            owners = (
                delivery_store.open_turn_keys(turn_page)
                .order_by("session_id")
                .offset(0)
                .subquery("open_turns")
            )
            predecessor_rows = session_turn_rows.alias("recovery_predecessor")
            turn_candidates = (
                select(
                    session_turn_rows.c.session_id.label("session_id"),
                    literal("turn_owner").label("kind"),
                    delivery_rows.c.id.label("delivery_id"),
                    delivery_rows.c.state.label("delivery_state"),
                    delivery_rows.c.version.label("delivery_version"),
                    delivery_rows.c.current_attempt_id.label("delivery_attempt_id"),
                    delivery_rows.c.current_target_turn_id.label(
                        "delivery_target_turn_id"
                    ),
                    delivery_rows.c.current_expected_native_turn_id.label(
                        "delivery_expected_native_turn_id"
                    ),
                    session_turn_rows.c.id.label("turn_id"),
                    session_turn_rows.c.state.label("turn_state"),
                    session_turn_rows.c.version.label("turn_version"),
                    session_turn_rows.c.start_attempt_id.label("start_attempt_id"),
                    session_turn_rows.c.native_turn_id.label("native_turn_id"),
                    predecessor_rows.c.id.label("predecessor_turn_id"),
                    predecessor_rows.c.state.label("predecessor_state"),
                    predecessor_rows.c.version.label("predecessor_version"),
                    predecessor_rows.c.control_state.label(
                        "predecessor_control_state"
                    ),
                    predecessor_rows.c.control_mode.label(
                        "predecessor_control_mode"
                    ),
                    predecessor_rows.c.control_attempt_id.label(
                        "predecessor_control_attempt_id"
                    ),
                    predecessor_rows.c.control_expected_native_turn_id.label(
                        "predecessor_control_expected_native_turn_id"
                    ),
                    predecessor_rows.c.control_receipt_outcome.label(
                        "predecessor_control_receipt_outcome"
                    ),
                    predecessor_rows.c.control_successor_delivery_id.label(
                        "predecessor_successor_delivery_id"
                    ),
                    predecessor_rows.c.control_successor_turn_id.label(
                        "predecessor_successor_turn_id"
                    ),
                    predecessor_rows.c.terminal_outcome.label(
                        "predecessor_terminal_outcome"
                    ),
                    predecessor_rows.c.settled_by.label("predecessor_settled_by"),
                    predecessor_rows.c.terminal_evidence_kind.label(
                        "predecessor_terminal_evidence_kind"
                    ),
                    predecessor_rows.c.terminal_evidence_json.label(
                        "predecessor_terminal_evidence_json"
                    ),
                    predecessor_rows.c.terminal_at.label("predecessor_terminal_at"),
                    session_turn_rows.c.created_at.label("sort_at"),
                    literal(0).label("sort_kind"),
                )
                .select_from(owners)
                .join(session_turn_rows, session_turn_rows.c.id == owners.c.id)
                .join(
                    delivery_rows,
                    delivery_rows.c.id == session_turn_rows.c.initial_delivery_id,
                )
                .outerjoin(
                    predecessor_rows,
                    and_(
                        predecessor_rows.c.session_id
                        == session_turn_rows.c.session_id,
                        predecessor_rows.c.control_successor_turn_id
                        == session_turn_rows.c.id,
                        predecessor_rows.c.control_successor_delivery_id
                        == delivery_rows.c.id,
                    ),
                )
                .where(
                    or_(
                        session_turn_rows.c.state.in_(("waiting", "starting")),
                        and_(
                            session_turn_rows.c.state == "active",
                            session_turn_rows.c.control_state.in_(
                                (
                                    "pending",
                                    "interrupting",
                                    "waiting_terminal",
                                    "reconciling",
                                )
                            ),
                        ),
                    )
                )
                .order_by(
                    owners.c.session_id,
                    session_turn_rows.c.created_at,
                    session_turn_rows.c.id,
                )
                .limit(page_limit + 1)
            )
            fence_candidates = (
                select(
                    delivery_rows.c.session_id.label("session_id"),
                    literal("delivery_fence").label("kind"),
                    delivery_rows.c.id.label("delivery_id"),
                    delivery_rows.c.state.label("delivery_state"),
                    delivery_rows.c.version.label("delivery_version"),
                    delivery_rows.c.current_attempt_id.label("delivery_attempt_id"),
                    delivery_rows.c.current_target_turn_id.label(
                        "delivery_target_turn_id"
                    ),
                    delivery_rows.c.current_expected_native_turn_id.label(
                        "delivery_expected_native_turn_id"
                    ),
                    session_turn_rows.c.id.label("turn_id"),
                    session_turn_rows.c.state.label("turn_state"),
                    session_turn_rows.c.version.label("turn_version"),
                    session_turn_rows.c.start_attempt_id.label("start_attempt_id"),
                    session_turn_rows.c.native_turn_id.label("native_turn_id"),
                    delivery_rows.c.submitted_at.label("sort_at"),
                    literal(1).label("sort_kind"),
                )
                .select_from(
                    delivery_rows.outerjoin(
                        session_turn_rows,
                        session_turn_rows.c.id
                        == delivery_rows.c.current_target_turn_id,
                    )
                )
                # Match the ordered partial index, but keep the narrower FSM filter.
                # Both hints discourage a state-first search and sort before ANALYZE.
                .where(delivery_rows.c.session_id > cursor if cursor else delivery_rows.c.session_id >= "")
                .where(func.likely(text(f"message_deliveries.{DELIVERY_SESSION_ORDER_PREDICATE}")))
                .where(func.likely(delivery_rows.c.state.in_(delivery_store.FENCE_STATES)))
                .order_by(
                    delivery_rows.c.session_id,
                    delivery_rows.c.submitted_at,
                    delivery_rows.c.id,
                )
                .limit(page_limit + 1)
            )
            if occupied:
                fence_candidates = fence_candidates.where(
                    ~delivery_rows.c.session_id.in_(occupied)
                )
            turn_rows = [
                dict(row) for row in conn.execute(turn_candidates).mappings()
            ]
            fence_rows = [
                dict(row) for row in conn.execute(fence_candidates).mappings()
            ]
            # The indexed page can end in the middle of a Session. Its one
            # worker must not wait on an older input beyond that page.
            for i, row in enumerate(fence_rows):
                if i and row["session_id"] == fence_rows[i - 1]["session_id"]:
                    continue
                if row["delivery_state"] in ("reserved", "pending_steer", "steering"):
                    candidates = fence_candidates.limit(None).add_columns(delivery_rows.c.delivery_history_json).where(
                        delivery_rows.c.session_id == row["session_id"],
                        delivery_rows.c.state.in_(("reserved", "pending_steer", "steering")),
                    )
                    fence_rows[i] = delivery_store.first_partner_slot(conn, candidates, row)

        by_session: dict[str, dict[str, Any]] = {}
        for row in turn_rows + fence_rows + open_rows:
            session_id = str(row["session_id"])
            current = by_session.get(session_id)
            if current is None or (
                row.get("turn_state") == "waiting"
                and current.get("turn_state") != "waiting"
            ):
                by_session[session_id] = row
        selected = [
            by_session[session_id]
            for session_id in sorted(by_session)[:page_limit]
        ]
        observations = [
            RuntimeDeliveryObservation(
                session_id=str(row["session_id"]),
                kind=str(row["kind"]),
                delivery_id=str(row.get("delivery_id") or "") or None,
                delivery_state=str(row.get("delivery_state") or "") or None,
                delivery_version=(
                    int(row["delivery_version"])
                    if row.get("delivery_version") is not None
                    else None
                ),
                delivery_attempt_id=(
                    str(row.get("delivery_attempt_id") or "") or None
                ),
                delivery_target_turn_id=(
                    str(row.get("delivery_target_turn_id") or "") or None
                ),
                delivery_expected_native_turn_id=(
                    str(row.get("delivery_expected_native_turn_id") or "") or None
                ),
                turn_id=str(row.get("turn_id") or "") or None,
                turn_state=str(row.get("turn_state") or "") or None,
                turn_version=(
                    int(row["turn_version"])
                    if row.get("turn_version") is not None
                    else None
                ),
                start_attempt_id=str(row.get("start_attempt_id") or "") or None,
                native_turn_id=str(row.get("native_turn_id") or "") or None,
                predecessor_turn_id=(
                    str(row.get("predecessor_turn_id") or "") or None
                ),
                predecessor_state=(
                    str(row.get("predecessor_state") or "") or None
                ),
                predecessor_version=(
                    int(row["predecessor_version"])
                    if row.get("predecessor_version") is not None
                    else None
                ),
                predecessor_control_state=(
                    str(row.get("predecessor_control_state") or "") or None
                ),
                predecessor_control_mode=(
                    str(row.get("predecessor_control_mode") or "") or None
                ),
                predecessor_control_attempt_id=(
                    str(row.get("predecessor_control_attempt_id") or "") or None
                ),
                predecessor_control_expected_native_turn_id=(
                    str(
                        row.get("predecessor_control_expected_native_turn_id")
                        or ""
                    )
                    or None
                ),
                predecessor_control_receipt_outcome=(
                    str(row.get("predecessor_control_receipt_outcome") or "")
                    or None
                ),
                predecessor_successor_delivery_id=(
                    str(row.get("predecessor_successor_delivery_id") or "") or None
                ),
                predecessor_successor_turn_id=(
                    str(row.get("predecessor_successor_turn_id") or "") or None
                ),
                predecessor_terminal_outcome=(
                    str(row.get("predecessor_terminal_outcome") or "") or None
                ),
                predecessor_settled_by=(
                    str(row.get("predecessor_settled_by") or "") or None
                ),
                predecessor_terminal_evidence_kind=(
                    str(row.get("predecessor_terminal_evidence_kind") or "")
                    or None
                ),
                predecessor_terminal_evidence_json=(
                    str(row.get("predecessor_terminal_evidence_json") or "")
                    or None
                ),
                predecessor_terminal_at=(
                    str(row.get("predecessor_terminal_at") or "") or None
                ),
                awaits_input=row.get("awaits_input", False),
                outage_route=row.get("outage_route"),
                awaits_explicit_retry=(
                    row["kind"] == "open_head"
                    and delivery_store.requires_explicit_start_retry(row)
                ),
                waits_for_a_model=row["kind"] == "open_head" and delivery_store.waits_for_a_model(row),
            )
            for row in selected
        ]
        has_more = (
            len(open_rows) > page_limit
            or len(turn_rows) > page_limit
            or len(fence_rows) > page_limit
            or len(by_session) > page_limit
        )
        return observations, has_more

    @staticmethod
    def _terminal_predecessor_matches_observation(
        predecessor: dict[str, Any],
        observation: RuntimeDeliveryObservation,
    ) -> bool:
        return bool(
            str(predecessor.get("id") or "")
            == str(observation.predecessor_turn_id or "")
            and str(predecessor.get("session_id") or "") == observation.session_id
            and str(predecessor.get("state") or "")
            == str(observation.predecessor_state or "")
            and int(predecessor.get("version") or 0)
            == observation.predecessor_version
            and str(predecessor.get("control_state") or "")
            == str(observation.predecessor_control_state or "")
            and str(predecessor.get("control_mode") or "")
            == str(observation.predecessor_control_mode or "")
            and str(predecessor.get("control_attempt_id") or "")
            == str(observation.predecessor_control_attempt_id or "")
            and str(predecessor.get("control_expected_native_turn_id") or "")
            == str(observation.predecessor_control_expected_native_turn_id or "")
            and str(predecessor.get("control_receipt_outcome") or "")
            == str(observation.predecessor_control_receipt_outcome or "")
            and str(predecessor.get("control_successor_delivery_id") or "")
            == str(observation.predecessor_successor_delivery_id or "")
            and str(predecessor.get("control_successor_turn_id") or "")
            == str(observation.predecessor_successor_turn_id or "")
            and str(predecessor.get("terminal_outcome") or "")
            == str(observation.predecessor_terminal_outcome or "")
            and str(predecessor.get("settled_by") or "")
            == str(observation.predecessor_settled_by or "")
            and str(predecessor.get("terminal_evidence_kind") or "")
            == str(observation.predecessor_terminal_evidence_kind or "")
            and str(predecessor.get("terminal_evidence_json") or "")
            == str(observation.predecessor_terminal_evidence_json or "")
            and str(predecessor.get("terminal_at") or "")
            == str(observation.predecessor_terminal_at or "")
        )

    def _runtime_observation_is_current(
        self,
        observation: RuntimeDeliveryObservation,
    ) -> tuple[
        dict[str, Any] | None,
        dict[str, Any] | None,
        dict[str, Any] | None,
    ]:
        with self._sqlite_engine().connect() as conn:
            delivery = (
                delivery_store.get_delivery(conn, observation.delivery_id)
                if observation.delivery_id
                else None
            )
            turn = (
                delivery_store.get_turn(conn, observation.turn_id)
                if observation.turn_id
                else None
            )
            predecessor = (
                delivery_store.get_turn(conn, observation.predecessor_turn_id)
                if observation.predecessor_turn_id
                else None
            )
        if observation.delivery_id and (
            delivery is None
            or str(delivery.get("session_id") or "") != observation.session_id
            or str(delivery.get("state") or "") != observation.delivery_state
            or int(delivery.get("version") or 0) != observation.delivery_version
            or str(delivery.get("current_attempt_id") or "")
            != str(observation.delivery_attempt_id or "")
            or str(delivery.get("current_target_turn_id") or "")
            != str(observation.delivery_target_turn_id or "")
            or str(delivery.get("current_expected_native_turn_id") or "")
            != str(observation.delivery_expected_native_turn_id or "")
        ):
            return None, None, None
        if observation.turn_id and (
            turn is None
            or str(turn.get("session_id") or "") != observation.session_id
            or str(turn.get("state") or "") != observation.turn_state
            or int(turn.get("version") or 0) != observation.turn_version
            or str(turn.get("start_attempt_id") or "")
            != str(observation.start_attempt_id or "")
            or str(turn.get("native_turn_id") or "")
            != str(observation.native_turn_id or "")
        ):
            return None, None, None
        if observation.predecessor_turn_id and (
            predecessor is None
            or not self._terminal_predecessor_matches_observation(
                predecessor,
                observation,
            )
        ):
            return None, None, None
        return delivery, turn, predecessor

    async def has_waiting_outage_route(self, backend: str, model: str) -> bool:
        """Share a single indexed read only among observations queued before it starts."""
        key = asyncio.get_running_loop(), backend, model

        def read() -> bool:
            with self._sqlite_engine().connect() as conn:
                return delivery_store.has_waiting_outage_route(conn, (backend, model))

        async def probe() -> bool:
            # Never share an in-flight or completed snapshot: another connection
            # (or the same pooled connection) may already have committed a hold.
            try:
                await asyncio.sleep(0)
            finally:
                if self._queued_outage_probes.get(key) is asyncio.current_task():
                    del self._queued_outage_probes[key]
            return await self._run_off_loop(read)

        def finish(done: asyncio.Task[bool]) -> None:
            # Cancellation before the coroutine starts skips its finally block.
            if self._queued_outage_probes.get(key) is done:
                del self._queued_outage_probes[key]
            self._inflight_outage_probes.discard(done)
            if not done.cancelled():
                done.exception()  # All shielded waiters may have disconnected.

        task = self._queued_outage_probes.get(key)
        if task is None or task.done():
            task = self._queued_outage_probes[key] = asyncio.create_task(probe())
            self._inflight_outage_probes.add(task)
            task.add_done_callback(finish)
        return await asyncio.shield(task)

    async def record_verified_outage_recovery(self, backend: str, model: str, observed_at: datetime) -> None:
        def record() -> bool:
            engine = self._sqlite_engine()
            route, timestamp = (backend, model), observed_at.isoformat()
            with engine.connect() as conn:
                if not delivery_store.has_waiting_outage_route(conn, route, timestamp):
                    return False
            # The probe never authorizes a write. Recheck the hold and its
            # observation time inside the transaction before the original CAS.
            with engine.begin() as conn:
                return delivery_store.record_outage_route_success(conn, route, timestamp)

        if not await self._run_off_loop(record):
            return
        from core.runtime_work import RuntimeWorkLane

        supervisor = getattr(self.controller, "runtime_work_supervisor", None)
        if supervisor is not None:
            supervisor.notify(RuntimeWorkLane.SESSION_DELIVERIES, reset_cursor=True)

    async def free_recovered_routes(self, source_id: str, model_id: str) -> None:
        """A Source answers again, whoever asked. Who waits for it with another program need not sit out a distance:
        one of each route tries now, and its success frees the others as always."""
        hub = getattr(self.controller, "model_hub_service", None)

        def spaced() -> dict[tuple[str, str], str | None]:
            with self._sqlite_engine().connect() as conn:
                return delivery_store.spaced_outage_routes(conn)

        well = {}
        for route, generation in (await self._run_off_loop(spaced)).items() if hub is not None else ():
            if models := await hub.models_well_at(source_id, *route):
                # Another model there is worth a try too, but what fails then does not fail alone.
                well[route] = generation, model_id in models
        if not well:
            return

        def free() -> None:
            with self._sqlite_engine().begin() as conn:
                reserve_write_lock(conn)
                for route, (generation, same_model) in well.items():
                    if delivery_store.outage_hold_generation(conn, route) == generation:  # Nobody was refused meanwhile.
                        delivery_store.forget_quota_distance(conn, route, others_got_through=same_model)

        await self._run_off_loop(free)
        quota.try_wake(self.controller)

    def _outage_candidates(
        self, route: tuple[str, str], *, defer_quota: bool = False, eligible=True,
    ) -> tuple[str | None, list[dict[str, Any]]]:
        with self._sqlite_engine().connect() as conn:
            generation = delivery_store.outage_hold_generation(conn, route)
            candidates = []
            for row in delivery_store.outage_holds(conn, route):
                sid = str(row["session_id"])
                if self._stop_fences_wait(row) or quota.deferred(row, defer_quota) or quota.rests_alone(row):
                    continue
                if not delivery_store.is_session_outage_head(conn, row):
                    continue  # Never make an unobservable row the global gate.
                if delivery_store.requires_explicit_start_retry(row) or delivery_store.active_turn(conn, sid):
                    continue
                ordering = delivery_store.ordering_head(conn, sid)
                if ordering is not None and ordering["state"] != "queued":
                    continue
                if callable(eligible) and not eligible(self._held_quota_cut(conn, row)):
                    continue
                candidates.append(row)
            return generation, candidates

    async def retry_carried_inputs(self, delivery: dict[str, Any]) -> None:
        """A press wakes the existing FIFO. Only the outage owner may try an unchanged route."""
        from core.backend_failure_retry import admission_denial, pending_carry_wakes

        sid = delivery["session_id"]
        binding = delivery_store.failure_retry_binding(delivery)
        if not binding or not binding.get("carry_wake"):
            return
        selection = select(
            agent_sessions.c.agent_backend, agent_sessions.c.agent_id, agent_sessions.c.agent_name,
            agent_sessions.c.model, agent_sessions.c.metadata_json,
        ).where(agent_sessions.c.id == sid)

        def observe():
            with self._sqlite_engine().connect() as conn:
                if next(pending_carry_wakes(conn, delivery), None) is None:
                    return None, set()
                routes = set()
                for row in delivery_store.list_queued(conn, sid):
                    current = delivery_store.get_delivery(conn, row["id"])
                    if current and (route := delivery_store.outage_route(conn, current)):
                        routes.add(route)
                return conn.execute(selection).first(), routes

        selected, routes = await self._run_off_loop(observe)
        if selected is None:
            return
        # An unavailable binding is not proof of a switch. Fail closed on a press.
        switched = {route for route in routes if not await self._outage_binding_matches(sid, route, unresolved=True)}

        def release():
            with self._sqlite_engine().begin() as conn:
                reserve_write_lock(conn)
                current = next(pending_carry_wakes(conn, delivery), None)
                if (not current or conn.execute(selection).first() != selected
                        or admission_denial(conn, current, binding=binding)):
                    return False
                if switched:
                    self._release_switched_holds(conn, sid, switched)
                # Admission acknowledges the press even when the outage owner
                # still holds the route. A second wake cannot release newer work.
                runnable = False
                for row in pending_carry_wakes(conn, delivery):
                    if delivery_store.outage_route(conn, row) is None:
                        runnable = True
                    delivery_store.cas_delivery(
                        conn, row["id"], expected_version=row["version"], expected_states=("queued",),
                        values={}, history_event={"kind": "queue", "reason": "carry_wake"},
                    )
                if runnable:
                    delivery_store.release_parked_inputs(conn, sid, turn_id=binding["source_turn_id"])
                return runnable

        if await self._run_off_loop(release):
            await self.drain_delivery_queue(sid)

    def _unpark_switched_outage_holds(
        self, session_id: str, route: tuple[str, str], replacement: tuple[str, str] | None = None,
    ) -> None:
        with self._sqlite_engine().begin() as conn:
            reserve_write_lock(conn)
            marker = quota.pending(conn, session_id)
            if marker and (not replacement or replacement == route or quota.deferred(marker, False)
                           or quota.native_wait(marker).get("native_channel") == "direct"):
                return  # Unresolved, archived and direct are not a model switch.
            if (replacement and marker and marker["state"] == "queued"
                    and delivery_store.outage_route(conn, marker) == route):
                delivery_store.park_outage_action_delivery(conn, marker["id"], replacement, state="queued")
            self._release_switched_holds(conn, session_id, {route}, release=bool(marker))

    @staticmethod
    def _release_switched_holds(
        conn: Connection, session_id: str, switched: set[tuple[str, str]], *, release: bool = False,
    ) -> None:
        for row in delivery_store.list_queued(conn, session_id):
            current = delivery_store.get_delivery(conn, str(row["delivery_id"]))
            if current is not None and delivery_store.outage_route(conn, current) in switched:
                kind = (delivery_store.TURN_CARRY_RELEASE_KIND if release or delivery_store.is_outage_action_delivery(current)
                        or delivery_store.current_parked_carry(current).get("model_arrived") else "outage_binding_changed")
                delivery_store.cas_delivery(
                    conn, current["id"], expected_version=int(current["version"]), expected_states=("queued",),
                    values={}, history_event={"kind": kind},
                )

    def _stop_fences_wait(self, row: dict[str, Any]) -> bool:
        # A cut can commit inside handle_stop, before we know its Delivery id.
        if not self._early_stops:
            return False
        cut = quota.latest_cut_turn_id(row)
        if cut in self._early_stops:
            return True
        note = self._early_stops.get(self._early_stop_waits.get(row["id"]))
        return note is not None and note.wait_cut == cut

    def _claim_outage_head(self, observation: RuntimeDeliveryObservation, generation: str | None) -> str | None:
        from core.scheduled_restart import check_restart_owner

        checked_restart = check_restart_owner()
        route = observation.outage_route
        assert route is not None
        session_id = observation.session_id
        if session_id in self._resetting_conversations:
            return None
        with ExitStack() as after_claim, run_update_event_transaction(self._sqlite_engine()) as conn:
            reserve_write_lock(conn)
            if generation != delivery_store.outage_hold_generation(conn, route):
                return None
            if delivery_store.active_turn(conn, session_id) is not None:
                return None
            head = delivery_store.get_delivery(conn, str(observation.delivery_id))
            if (head is None or head["state"] != "queued" or head["version"] != observation.delivery_version
                or delivery_store.outage_route(conn, head) != route):
                return None
            verified = delivery_store.has_verified_outage_recovery(conn, head, route)
            if delivery_store.is_quota_row(head) and (quota.deferred(
                head, not verified and delivery_store.quota_trial_deferred(conn, route),
            ) or quota.rests_alone(head)):
                return None
            if delivery_store.outage_trial_slots(conn, route, verified=verified or bool(quota.native_wait(head))):
                return None
            if delivery_store.requires_explicit_start_retry(head) or not delivery_store.is_session_outage_head(conn, head):
                return None
            batch = [head]
            if head.get("dedupe_key") == f"quota:{session_id}":
                from storage.quota_callers import group

                if self._stop_fences_wait(head):
                    return None
                # Publish only if the claim retired this wait (supersession,
                # invalid input or authority loss), after the writer has exited.
                after_claim.callback(quota_notices.publish, self._sqlite_engine(), head["id"], retired_only=True)
                batch = group(conn, head)
                if not batch:
                    # A partial group cannot authorize replay. Retiring its leader
                    # settles the remaining callers without taking a trial slot.
                    self._retire_delivery_not_written(conn, session_id, head["id"], reason="quota_participant_lost")
                    return None
                rendered = quota.render(conn, head, self._controller_language())
                if rendered is None:
                    return None
                head = batch[0] = {**head, **rendered}
            if not self._has_resolvable_delivery_input(conn, head):
                self._retire_delivery_not_written(conn, session_id, head["id"], reason="invalid_input")
                return None
            # A durable ordering fence is not a condition a trial can bypass.
            ordering = delivery_store.ordering_head(conn, session_id)
            if ordering is not None and ordering["state"] != "queued":
                return None
            turn_id = delivery_store.new_turn_id()
            if generation is None:
                delivery_store.mark_outage_route_waiting(conn, route)
            route_state = delivery_store.outage_route_state(conn, route)
            hold = delivery_store.current_parked_carry(head) or {}
            episode = hold.get("outage_episode") or route_state.get("episode")
            with self._delivery_runtime_owner_factory(session_id, None)(conn, batch) as owner:
                if owner.backend != route[0] or owner.backend in self._draining_backends:
                    return None
                claimed = self._claim_start_batch(
                    conn, owner=owner, turn_id=turn_id, session_id=session_id, backend=owner.backend,
                    deliveries=batch, dispatch_text=str(head["dispatch_text"] or ""),
                    checked_restart=checked_restart,
                    outage_trial=(route, str(episode or turn_id)),
                )
            if claimed is None:
                return None
            delivery_store.record_outage_trial_slot(conn, route, turn_id)
            return turn_id

    async def _outage_binding_matches(
        self, session_id: str, route: tuple[str, str], *, unresolved: bool = False,
    ) -> bool:
        from core.scheduled_tasks import UnresolvableSessionTarget

        hub = getattr(self.controller, "model_hub_service", None)
        scheduler = getattr(self.controller, "scheduled_task_service", None)
        if hub is None or scheduler is None:
            return unresolved
        try:
            selected = await self._run_off_loop(partial(scheduler._failure_notice_route, session_id))
        except UnresolvableSessionTarget:
            return unresolved
        return await hub.held_trial_matches_route(*selected, route=route)

    def _end_switched_native_wait(self, observation):
        sid = observation.session_id
        with run_update_event_transaction(self._sqlite_engine()) as conn:
            reserve_write_lock(conn)
            owner = quota.pending(conn, sid)
            if (not owner or owner["state"] != "queued" or owner["id"] != observation.delivery_id
                    or owner["version"] != observation.delivery_version or self._stop_fences_wait(owner)
                    or delivery_store.active_turn(conn, sid) or quota.deferred(owner, False)):
                return
            self._retire_delivery_not_written(conn, sid, owner["id"], reason="native_binding_changed")
        quota_notices.publish(self._sqlite_engine(), owner["id"], retired_only=True)

    @staticmethod
    def _held_quota_cut(conn, owner):
        if not owner or not delivery_store.is_quota_row(owner) or quota.native_wait(owner):
            return None
        # The pre-dispatch read can see its own starting trial.
        ending = quota.current_ending(conn, owner, for_notice=True)
        return ending[1] if ending else None

    async def _trial_eligible(self, sid, route, wait, cut) -> bool:
        if wait.get("native_channel") == "direct":
            return await quota.native_selection(self.controller, sid, route, "direct") is True
        return await self._outage_binding_matches(sid, route) and bool(await self._route_eligible(sid, route, cut))

    async def _route_eligible(self, sid, route, cut):
        """Whether the route can serve this chat, at the effort it asks for."""
        return await self.controller.model_hub_service.route_eligible_for_held_trial(
            *route, quota_cut=cut, effort=await self._chat_effort(sid))

    async def _chat_effort(self, session_id: str) -> str | None:
        try:
            return await self._run_off_loop(partial(self.controller.scheduled_task_service._chat_effort, session_id))
        except Exception:  # Its Agent is gone, for one. Then the model's usual member is looked at.
            logger.debug("No effort known for session_id=%s", session_id, exc_info=True)
            return None

    async def release_to_its_model(self, observation: RuntimeDeliveryObservation) -> bool:
        """Words written before their chat had a model join the work held for that model's route, once it can serve.

        From there they go like everything held for a provider: one chat first, the others after its success, in order,
        and what is refused for a limit waits as a quota does.
        """
        hub = getattr(self.controller, "model_hub_service", None)
        scheduler = getattr(self.controller, "scheduled_task_service", None)
        if hub is None or scheduler is None or self._defer_for_pending_terminal(observation.session_id):
            return False
        try:
            backend, model = await self._run_off_loop(partial(scheduler._failure_notice_route, observation.session_id))
        except Exception:  # Its Agent is gone or cannot be read. It stays where it is.
            logger.debug("No model route for the waiting input %s", observation.delivery_id, exc_info=True)
            return False
        if not model:
            return False  # A chat without a model would only be refused again, past the Hub as well.
        route = None
        if not await hub.supplies_itself(backend) and (route := await hub.route_that_serves(
                backend, model, effort=await self._chat_effort(observation.session_id))) is None:
            return False

        def release() -> bool:
            with run_update_event_transaction(self._sqlite_engine()) as conn:
                reserve_write_lock(conn)
                head = delivery_store.get_delivery(conn, str(observation.delivery_id))
                if (head is None or head["state"] != "queued" or head["version"] != observation.delivery_version
                        or not delivery_store.waits_for_a_model(head)):
                    return False  # Taken back, or sent by himself.
                delivery_store.release_to_a_model(conn, head, route)
                return True

        return await self._run_off_loop(release)

    async def recover_outage_head(self, observation: RuntimeDeliveryObservation) -> bool:
        """A real Delivery supplies the prompt; the Hub still owns inference admission."""
        route = observation.outage_route
        if route is None or self._defer_for_pending_terminal(observation.session_id):
            return False

        def observe():
            with self._sqlite_engine().connect() as conn:
                head = (delivery_store.get_delivery(conn, observation.delivery_id)
                        if str(observation.delivery_id).startswith("~quota_") else None)
                spaced = delivery_store.quota_trial_deferred(conn, route)
                return head, spaced, None if spaced else self._held_quota_cut(conn, head)

        owner, spaced, cut = await self._run_off_loop(observe)
        channel = quota.native_wait(owner or {}).get("native_channel")
        direct = channel == "direct"
        if channel:
            if quota.deferred(owner, False):
                return False
            selected = await quota.native_selection(self.controller, observation.session_id, route, channel)
            if selected is False:
                await self._run_off_loop(partial(self._end_switched_native_wait, observation))
            if not selected:
                return False
        if not direct and not await self._outage_binding_matches(observation.session_id, route):
            replacement = None
            if await self.has_quota_wait(observation.session_id):
                replacement = await quota.selected_route(self.controller, observation.session_id)
            await self._run_off_loop(partial(self._unpark_switched_outage_holds, observation.session_id, route, replacement))
            if replacement and replacement != route:
                quota.try_wake(self.controller)
            return False
        if not direct and owner and (quota.deferred(owner, spaced) or quota.rests_alone(owner)):
            return False
        eligible = direct or await self._route_eligible(observation.session_id, route, cut)
        if not eligible:
            return False
        generation, candidates = await self._run_off_loop(partial(self._outage_candidates, route, defer_quota=spaced, eligible=eligible))
        binding_cache = {observation.session_id: True}
        for candidate in candidates:
            sid = str(candidate["session_id"])
            if (quota.native_wait(candidate).get("native_channel") == "direct") != direct:
                continue
            if sid not in binding_cache:
                binding_cache[sid] = (await quota.native_selection(self.controller, sid, route, "direct") if direct
                                      # One whose own effort cannot be served does not hold up this one.
                                      else await self._trial_eligible(sid, route, {}, cut))
            if binding_cache[sid]:
                if candidate["id"] != observation.delivery_id:
                    # Every other look would read all of them again and come to the same one.
                    self.behind_in_turn |= {
                        str(other["id"]) for other in candidates
                        if other["id"] != candidate["id"] and (quota.native_wait(other).get("native_channel") == "direct") == direct
                    }
                    return False
                break
        else:
            return False
        turn_id = await self._run_off_loop(partial(self._claim_outage_head, observation, generation))
        if turn_id is None:
            return False
        return await self._start_persisted_turn(turn_id, read_owner_off_loop=True)

    async def recover_runtime_delivery_observation(
        self,
        observation: RuntimeDeliveryObservation,
    ) -> bool:
        """Re-enter only the exact owner seen by a bounded lane scan."""

        await self._join_session_delivery_admission(observation.session_id)
        delivery, turn, predecessor = self._runtime_observation_is_current(observation)
        if observation.delivery_id and delivery is None:
            return False
        if observation.turn_id and turn is None:
            return False
        if observation.predecessor_turn_id and predecessor is None:
            return False
        if observation.kind == "open_head":
            return await self.drain_delivery_queue(
                observation.session_id,
                expected_head_id=observation.delivery_id,
                expected_head_version=observation.delivery_version,
            )
        if opencode_owner.waiting(turn) or opencode_owner.waiting(predecessor):
            return False
        if turn is not None and turn["state"] == "starting":
            return await self._start_persisted_turn(
                str(turn["id"]),
                expected_start_attempt_id=str(turn.get("start_attempt_id") or ""),
                read_owner_off_loop=True,
            )
        if turn is not None and turn["state"] == "waiting":
            if predecessor is None:
                return False
            predecessor_id = str(predecessor["id"])
            if predecessor["state"] == "terminal":
                return bool(
                    await self._resume_linked_control_successor(
                        observation.session_id,
                        predecessor_id,
                        observation=observation,
                    )
                )
            return (await self._run_pending_interrupt(
                observation.session_id,
                predecessor_id,
                expected_state=observation.predecessor_state,
                expected_version=observation.predecessor_version,
                expected_control_state=observation.predecessor_control_state,
                expected_control_attempt_id=(
                    observation.predecessor_control_attempt_id
                ),
                expected_native_turn_id=(
                    observation.predecessor_control_expected_native_turn_id
                ),
                expected_successor_delivery_id=(
                    observation.predecessor_successor_delivery_id
                ),
                expected_successor_turn_id=(
                    observation.predecessor_successor_turn_id
                ),
            )) is not False
        if turn is not None and turn.get("control_state") in {
            "pending",
            "interrupting",
            "waiting_terminal",
            "reconciling",
        }:
            await self._run_pending_interrupt(
                observation.session_id,
                str(turn["id"]),
            )
            return True
        if delivery is None:
            return False
        if delivery["state"] == "reserved":
            context = self._delivery_context(observation.session_id)
            self._hydrate_delivery_context(context, delivery)
            result = await self.deliver(
                self._request_from_delivery(
                    delivery,
                    has_attachments=bool(context.files),
                ),
                context=context,
            )
            # Recovery re-enters ``deliver`` behind the ingress handler's back,
            # so the receipt this admission earned has no other reporter.
            await self._report_delivery_receipts(
                observation.session_id,
                [delivery],
                state=result.state,
                admission=result.admission,
            )
            return result.state != "reserved"
        target_turn_id = str(delivery.get("current_target_turn_id") or "")
        if delivery["state"] == "pending_steer" and target_turn_id:
            await self._run_pending_steers(
                observation.session_id,
                target_turn_id,
                self._delivery_context(observation.session_id),
            )
            return True
        if delivery["state"] in {"steering", "reconciling_steer"}:
            attempt_id = str(delivery.get("current_attempt_id") or "")
            if not attempt_id or self._steer_is_live(observation.session_id, attempt_id):
                return False
            if (
                delivery["state"] == "reconciling_steer"
                and delivery.get("current_receipt_outcome") == "accepted"
            ):
                result = await self._finish_steer(
                    str(delivery["id"]),
                    _accepted_steer_receipt(delivery),
                    context=None, expected_attempt_id=attempt_id,
                )
                return result.state != "reconciling_steer"
            expected_native = str(
                delivery.get("current_expected_native_turn_id") or ""
            )
            if not target_turn_id or not expected_native:
                return False
            with self._sqlite_engine().connect() as conn:
                target_turn = delivery_store.get_turn(conn, target_turn_id)
            if target_turn is None:
                return False
            if target_turn["state"] == "terminal":
                # The bounded scan emits one observation per Session. A typed
                # fence must not hide a later terminal Harness attempt. Only
                # reconcile receipts here; the drain still obeys FIFO.
                if await self._recover_steer_attempts(observation.session_id, terminal_only=True):
                    await self.drain_delivery_queue(observation.session_id)
                    return True
                return False
            receipt = await self._reconcile_steer_attempt(
                str(target_turn["backend"]),
                SteerReconcileRequest(
                    target_session_id=observation.session_id,
                    expected_logical_turn_id=target_turn_id,
                    expected_native_turn_id=expected_native,
                    attempt_id=attempt_id,
                ),
            )
            outcome = getattr(receipt, "outcome", SteerOutcome.UNKNOWN)
            if (
                str(getattr(outcome, "value", outcome))
                == SteerOutcome.UNKNOWN.value
                and delivery["state"] == "reconciling_steer"
            ):
                return False
            result = await self._finish_steer(
                str(delivery["id"]),
                receipt,
                context=None,
                expected_attempt_id=attempt_id,
            )
            return result.state != "reconciling_steer"
        return False

    def _turn_origin_native_message_id(self, turn_id: str) -> str:
        """The message a terminal receipt for one Turn belongs on, or ``""``.

        Read durably rather than from the live indicator because the caller runs
        AFTER a restart, where no in-memory handle survived. The Delivery's own
        snapshot is NOT the source: admission materializes it into ``messages``
        and clears ``snapshot_json``, so by the time a Turn is active its
        Delivery no longer carries the native id — only the ledger row it points
        at does. The snapshot is still consulted first for a Delivery caught
        before materialization.

        The target is not always the sender's message: a quick-reply callback is
        admitted with no ``native_message_id`` on purpose and wears its indicator
        on the bot echo instead, so ``_delivery_ack_target`` — which recovers
        that echo id from the durable admission context — decides first. Reading
        only the native id would return ``""`` for those turns and silently skip
        the ⚠️, leaving the echo claiming the turn is still running.
        """

        if not turn_id or not self._durable_schema_available():
            return ""
        try:
            with self._sqlite_engine().connect() as conn:
                turn = delivery_store.get_turn(conn, turn_id)
                if turn is None:
                    return ""
                delivery = delivery_store.get_delivery(
                    conn,
                    str(turn["initial_delivery_id"]),
                )
                if delivery is None:
                    return ""
                ack_target = self._delivery_ack_target(delivery)
                if ack_target:
                    return str(ack_target).strip()
                message_id = str(delivery.get("message_id") or "").strip()
                if not message_id:
                    return ""
                message = messages_service.get_message(conn, message_id)
                if message is None:
                    return ""
                return str(message.get("native_message_id") or "").strip()
        except Exception:
            logger.debug(
                "turn origin lookup failed for turn=%s", turn_id, exc_info=True
            )
            return ""

    def _recovered_watch_ids(self, session_id: str, turn_id: str) -> list[str]:
        """The Watches startup recovery handed the lost Turn's running commands to (T2 runs before T4)."""

        if not turn_id or not self._durable_schema_available():
            return []
        try:
            with self._sqlite_engine().connect() as conn:
                return recovered_watch_ids(conn, session_id, turn_id)
        except Exception:
            # The notice still goes out, with the copy for a Turn that handed nothing over.
            logger.warning("hand-over lookup failed for turn=%s", turn_id, exc_info=True)
            return []

    def _controller_language(self) -> str:
        language_getter = getattr(self.controller, "_get_lang", None)
        if callable(language_getter):
            return language_getter()
        return getattr(getattr(self.controller, "config", None), "language", "en")

    async def _interruption_context(self, session_id: str, turn_id: str, message_key: str) -> "MessageContext":
        if message_key in {"turn.interrupted.ownerWaiting", "turn.interrupted.ownerAbandoned"}:
            return await asyncio.to_thread(self._owner_notice_context, session_id, turn_id)
        return self._delivery_context(session_id)

    def _owner_notice_context(self, session_id: str, turn_id: str) -> "MessageContext":
        """Restore the original destination, including on a held notice retry."""
        from modules.im import MessageContext
        from storage import rooms

        def web(room: str, *, quiet: bool = False) -> MessageContext:
            return MessageContext(
                platform="avibe", channel_id=room, user_id="workbench",
                platform_specific={"agent_session_id": room, "workbench_session_id": room, "suppress_delivery": quiet},
            )

        try:
            with self._sqlite_engine().connect() as conn:
                turn = delivery_store.get_turn(conn, turn_id)
                if not turn or turn["session_id"] != session_id:
                    return web(session_id, quiet=True)
                initial = delivery_store.get_delivery(conn, turn["initial_delivery_id"])
                if not initial or initial["session_id"] != session_id or initial["turn_id"] != turn_id:
                    return web(session_id, quiet=True)
                if topic := topic_of(initial):
                    if rooms.place(conn, topic).person == session_id:
                        return web(topic)
                    return web(session_id, quiet=True)
                if initial["id"].startswith(delivery_store.TOPIC_INPUT):
                    return web(session_id, quiet=True)
            context = self._delivery_context(session_id)
            # The notice belongs to this conversation, not a Task or Watch's output target.
            self._hydrate_delivery_context(context, initial)
            return context
        except Exception:
            logger.warning("Unable to restore OpenCode notice destination for Turn=%s", turn_id, exc_info=True)
            return web(session_id, quiet=True)

    async def _report_interrupted_turn(
        self,
        session_id: str,
        origin_native_message_id: str,
        turn_id: str,
        backend: str,
        *,
        message_key: str = "turn.interrupted.serviceRestart",
        notice_name: str | None = None,
        notice_id: str | None = None,
        context: "MessageContext | None" = None,
    ) -> bool:
        """Tell a turn's author that its runtime died under it.

        The service restarting and a forced runtime refresh both end a Turn that
        has no Run to carry the news; ``message_key`` names which one, and a held
        notice keeps it. A live Turn passes its own ``context``; recovery and
        retries rebuild it from the Session.

        An IM turn owns no ``agent_runs`` row, so the Harness interruption lane is
        structurally unreachable for it: notices are stamped on runs, and
        ``_settle_agent_run_ids`` returns early for a Turn that has none. Without
        this report the turn's only trace is a durable row the user cannot read —
        the thread simply stops, which is indistinguishable from an agent that
        chose to stay quiet. The reported field case had a user wait five hours
        before asking what had happened to their request.

        This is deliberately NOT the shape of a Stop, which stays silent because
        the user caused it and already knows. Nobody asked for this ending, so it
        has to announce itself.

        Recovery runs from ``_on_runtime_ready``, which fires BEFORE an external
        transport has necessarily connected. A turn is terminal once reported, so
        a lost report is lost for good — hence the report is held until
        ``notify_transport_ready`` says that platform can actually deliver, and a
        send that still fails goes back on the queue rather than being dropped.
        ``avibe`` is ready as soon as the runtime is, so Workbench sessions
        report inline.
        """

        if self.controller is None:
            return False
        if context is None:
            try:
                context = await self._interruption_context(session_id, turn_id, message_key)
            except Exception:
                logger.debug(
                    "lost turn report: no delivery context for session=%s",
                    session_id,
                    exc_info=True,
                )
                return False
        platform = str(getattr(context, "platform", "") or "")
        if self._transport_can_deliver(platform) and await self._emit_turn_interruption_notice(
            context, session_id, origin_native_message_id, turn_id, backend, message_key=message_key, notice_name=notice_name, notice_id=notice_id
        ):
            return True
        self._pending_lost_turn_reports.setdefault(platform, []).append(
            (session_id, str(origin_native_message_id or ""), turn_id, backend, message_key, notice_name, notice_id)
        )
        logger.info(
            "lost turn report held until %s transport can deliver (session=%s)",
            platform,
            session_id,
        )
        if self._transport_can_deliver(platform):
            # Held despite a ready transport means the send itself failed, so no
            # ready callback is coming to flush it — retry on our own clock.
            self._schedule_lost_turn_retry(platform)
        return False

    async def _settle_vibey_session(self, session_id: str) -> bool:
        """Vibey's T2 for one Session, through its single recovery owner: whether it settled."""

        recovery = getattr(self.controller, "vibey_recovery", None)
        settle = getattr(recovery, "settle_session", None)
        if not callable(settle):
            return True
        try:
            return bool(await settle(session_id))
        except Exception:
            logger.warning("Vibey settlement failed for session=%s", session_id, exc_info=True)
            return False

    def _retry_restart_recovery(
        self,
        session_id: str,
        turn_id: str | None = None,
        *,
        service_restart: bool = True,
    ) -> None:
        """Recover a cut Turn or queued Session again while startup had to leave it open.

        It waits on a steer receipt still to be materialized, on T2 handing its
        running command to a Watch before its notice, or on a transient per-Session
        inspection/recovery failure. Each pass is the ordinary recovery of that
        Session; the retry ends once the Turn reruns or settles (or the queued
        backlog clears), and survives a failed pass, since it is the Session's only
        retry owner. A Stop that settles a waiting Turn has T2 end its command, as
        the Stop would have live.
        """

        existing = self._restart_recovery_retries.get(session_id)
        if existing is not None and not existing.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        wake = asyncio.Event()

        async def retry() -> None:
            held = False
            try:
                for attempt in itertools.count():
                    delays = self.RESTART_RECOVERY_RETRY_DELAYS
                    delay = delays[attempt] if attempt < len(delays) else self.RESTART_RECOVERY_RETRY_PERIOD
                    try:
                        slow = self._slow_reads.get(turn_id, 0)
                        if slow and delays:
                            delay = delays[min(slow, len(delays)) - 1]
                        await asyncio.wait_for(wake.wait(), 5.0 if held and not slow else delay)
                    except asyncio.TimeoutError:
                        pass
                    wake.clear()
                    try:
                        with self._sqlite_engine().connect() as conn:
                            if turn_id is not None:
                                turn = delivery_store.get_turn(conn, turn_id)
                                if turn is None or turn["state"] not in delivery_store.TURN_OWNER_STATES:
                                    if turn is not None and turn.get("terminal_outcome") == "canceled":
                                        await self._settle_vibey_session(session_id)
                                    return
                                held = bool(delivery_store.leftover_since(turn))
                            elif not delivery_store.queued_session_ids_without_live_turns(conn, session_id):
                                return
                        if self._managed_restart is not None:
                            continue  # Keep the open Turn for the successor or a withdrawn handoff.
                        projected = self.in_flight.get(session_id)
                        if projected is not None and not projected.task.done():
                            return  # it reruns: its own runner owns it now
                        await self.recover_durable_delivery_state(session_id, service_restart=service_restart)
                    except Exception:
                        logger.exception("restart recovery retry failed for Session=%s", session_id)
            finally:
                if self._restart_recovery_retries.get(session_id) is asyncio.current_task():
                    self._restart_recovery_retries.pop(session_id, None)
                    self._restart_recovery_wakes.pop(session_id, None)
                    if turn_id is not None:
                        self._final_failures.pop(turn_id, None)
                        self._slow_reads.pop(turn_id, None)

        self._restart_recovery_wakes[session_id] = (loop, wake)
        self._restart_recovery_retries[session_id] = loop.create_task(
            retry(), name=f"vibey-restart-recovery:{session_id}"
        )

    def _transport_can_deliver(self, platform: str) -> bool:
        """Whether ``platform`` can deliver right now.

        Unknown readiness is treated as ready: a controller that does not expose
        the probe (tests, embedded runners) must not silently swallow reports.
        """

        probe = getattr(self.controller, "is_im_transport_ready", None)
        if not callable(probe) or not platform:
            return True
        try:
            return bool(probe(platform))
        except Exception:
            logger.debug(
                "transport readiness probe failed for %s", platform, exc_info=True
            )
            return True

    async def notify_transport_ready(self, platform: str) -> int:
        """Start the restart reruns and flush the interruption reports held for one platform.

        A held rerun's Turn is still open, so it needs no other record. Reports
        are held in memory only: the turn is already terminal, so a report that never
        drains (transport disabled before it connects) is dropped rather than
        replayed on the next start, where it would be stale news. A send that
        fails against a connected transport is retained AND retried on a bounded
        backoff — see ``_schedule_lost_turn_retry`` for why nothing else would.
        """

        for session_id, turn_id in self._reruns_awaiting_transport.pop(platform, []):
            # A rerun held for this transport: the ordinary recovery of its Session starts it.
            try:
                await self.recover_durable_delivery_state(session_id, service_restart=True)
            except Exception:
                logger.exception("held restart rerun failed to start for Session=%s", session_id)
                self._retry_restart_recovery(session_id, turn_id)
        pending = self._pending_lost_turn_reports.pop(platform, [])
        if not pending or self.controller is None:
            return 0
        reported = 0
        unsent: list[tuple[str, str, str, str, str, str | None, str | None]] = []
        for report in pending:
            session_id, origin_native_message_id, turn_id, backend, message_key, notice_name, notice_id = report
            try:
                context = await self._interruption_context(session_id, turn_id, message_key)
            except Exception:
                logger.debug(
                    "deferred lost turn report: no delivery context for session=%s",
                    session_id,
                    exc_info=True,
                )
                continue
            if await self._emit_turn_interruption_notice(
                context, session_id, origin_native_message_id, turn_id, backend, message_key=message_key, notice_name=notice_name, notice_id=notice_id
            ):
                reported += 1
                if message_key == "turn.interrupted.ownerWaiting":
                    await self._mark_owner_notice_delivered(turn_id)
            else:
                # "Ready" is the transport's claim, not a delivered message: a
                # transient API error still loses the notice. Popping happened
                # first, so an unsent report has to be put BACK or the only
                # record of the interruption is gone for the process's lifetime.
                unsent.append(report)
        if unsent:
            self._pending_lost_turn_reports.setdefault(platform, []).extend(unsent)
            logger.info(
                "%d lost turn report(s) on %s still undelivered; retrying",
                len(unsent),
                platform,
            )
            self._schedule_lost_turn_retry(platform)
        return reported

    def _schedule_lost_turn_retry(self, platform: str) -> None:
        """Start the bounded retry for reports this platform failed to deliver.

        ``notify_transport_ready`` has exactly one caller — ``_on_im_ready`` —
        and ``MultiIMClient`` suppresses further ready callbacks until the
        platform goes unready again. So a connection that merely hit one API
        error would hold the notice forever with nothing to nudge it: the retry
        has to come from here. One task per platform, a few attempts, then give
        up loudly — the next genuine reconnect flushes whatever is left.
        """

        existing = self._lost_turn_retry_tasks.get(platform)
        if existing is not None and not existing.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            logger.debug("no running loop for lost turn retry on %s", platform)
            return
        self._lost_turn_retry_tasks[platform] = loop.create_task(
            self._retry_lost_turn_reports(platform),
            name=f"lost-turn-report-retry:{platform}",
        )

    async def _retry_lost_turn_reports(self, platform: str) -> None:
        try:
            for delay in self.LOST_TURN_RETRY_DELAYS:
                await asyncio.sleep(delay)
                if not self._pending_lost_turn_reports.get(platform):
                    return
                if not self._transport_can_deliver(platform):
                    # Went unready again; the reconnect's ready callback flushes.
                    return
                await self.notify_transport_ready(platform)
            remaining = len(self._pending_lost_turn_reports.get(platform) or [])
            if remaining:
                logger.warning(
                    "%d lost turn report(s) on %s undelivered after %d retries; "
                    "held until the transport reconnects",
                    remaining,
                    platform,
                    len(self.LOST_TURN_RETRY_DELAYS),
                )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.debug("lost turn report retry failed for %s", platform, exc_info=True)
        finally:
            if self._lost_turn_retry_tasks.get(platform) is asyncio.current_task():
                self._lost_turn_retry_tasks.pop(platform, None)

    async def _emit_turn_interruption_notice(
        self,
        context: "MessageContext",
        session_id: str,
        origin_native_message_id: str,
        turn_id: str,
        backend: str,
        *,
        message_key: str = "turn.interrupted.serviceRestart",
        notice_name: str | None = None,
        notice_id: str | None = None,
    ) -> bool:
        """Emit one interruption notice. ``False`` means it did NOT reach the user.

        The dispatcher returns the delivered message id, and ``None`` when every
        send failed — so a falsy return is real evidence of loss, not merely an
        absent receipt. Treating it as success would stamp a ⚠️ next to a notice
        nobody got, on a turn that is already terminal and will never be retried
        by anything else.
        """

        language = self._controller_language()
        text = i18n_t(
            message_key,
            language,
            agent=notice_name if notice_name is not None else (display_name_for_backend(backend) if backend else ""),
        )
        metadata: dict[str, Any] = {"turn_id": turn_id or None, "replayed": True}
        watch_ids = self._recovered_watch_ids(session_id, turn_id)
        handed_over = _HANDED_OVER_NOTICE_KEYS.get(message_key)
        if watch_ids and handed_over is not None:
            one, many = handed_over
            if len(watch_ids) == 1:
                text = i18n_t(one, language, watch=watch_ids[0])
            else:
                text = i18n_t(many, language, watches=", ".join(watch_ids))
            metadata["watch_ids"] = watch_ids
        try:
            delivered = await self.controller.emit_agent_message(
                context,
                "notify",
                text,
                # Recovery already settled this Turn. Carry its exact identity
                # through delayed sends without granting another settlement or
                # guessing the target from the Session's current Turn.
                output=backend_failure_notification_output(
                    context,
                    backend,
                    output=MessageOutput(metadata=metadata),
                    # A legacy Turn has no durable id; its context token names it.
                    failure_id=notice_id or (f"turn:{turn_id}" if turn_id else None),
                    failure_id_authoritative=bool(notice_id or turn_id),
                ),
            )
        except Exception:
            logger.warning(
                "turn interruption notice: failed to notify session=%s",
                session_id,
                exc_info=True,
            )
            return False
        if not delivered:
            logger.warning(
                "turn interruption notice: notify produced no delivery for session=%s",
                session_id,
            )
            return False
        # The dead process could not clear its own 👀. Retire it here so the
        # triggering message stops claiming the turn is still running.
        native_message_id = str(origin_native_message_id or "")
        service = getattr(self.controller, "processing_indicator", None)
        stamp = getattr(service, "stamp_orphaned_terminal_reaction", None)
        if not native_message_id or not callable(stamp):
            return True
        try:
            await stamp(context, native_message_id, INTERRUPTED_REACTION_EMOJI)
        except Exception:
            logger.debug(
                "turn interruption notice: terminal reaction failed for session=%s",
                session_id,
                exc_info=True,
            )
        return True

    async def _end_unknown_steer(self, attempt: dict[str, Any], *, lost_runtime: bool = False) -> bool:
        from storage.harness_delivery import retire_unknown_steer

        changed = await self._run_off_loop(partial(
            retire_unknown_steer, self._sqlite_engine(), attempt, lost_runtime=lost_runtime,
        ))
        if changed:
            service = getattr(self.controller, "scheduled_task_service", None)
            if service is not None:
                from core.runtime_work import RuntimeWorkLane

                service._wake_runtime_work(RuntimeWorkLane.RUN_CALLBACKS, RuntimeWorkLane.FAILURE_NOTICES)
        return changed

    def _steer_is_live(self, session_id: str, attempt_id: str) -> bool:
        admission = self._inflight_admissions.get(session_id)
        return attempt_id in self._dispatching_steers or (
            admission is not None and admission.steer_attempt_id == attempt_id
        )

    async def _recover_steer_attempts(
        self,
        session_id: str | None,
        *,
        service_restart: bool = False,
        terminal_only: bool = False,
        target_turn_id: str | None = None,
    ) -> list[str]:
        """Settle steer attempts a dead process left unresolved; the Sessions it changed.

        ``target_turn_id`` limits it to one Turn's attempts: a cut Vibey Turn reconciles
        its own before it reruns, so a steer the dead run accepted joins the Turn, and
        its Run settles with the rest of the Turn's work.
        """

        recovered: list[str] = []
        with self._sqlite_engine().connect() as conn:
            unresolved = delivery_store.unresolved_deliveries(conn, session_id)
            accepted_steer_attempts: list[dict[str, Any]] = []
            steer_attempts: list[tuple[dict[str, Any], str]] = []
            seen_attempt_ids: set[str] = set()
            for attempt in unresolved:
                if attempt["state"] not in {"steering", "reconciling_steer"}:
                    continue
                attempt_id = str(attempt.get("current_attempt_id") or "")
                attempt_target = str(attempt.get("current_target_turn_id") or "")
                expected_native_id = str(
                    attempt.get("current_expected_native_turn_id") or ""
                )
                if (
                    not attempt_id
                    or attempt_id in seen_attempt_ids
                    or self._steer_is_live(str(attempt["session_id"]), attempt_id)
                    or not attempt_target
                    or (target_turn_id is not None and attempt_target != target_turn_id)
                ):
                    continue
                target_turn = delivery_store.get_turn(conn, attempt_target)
                if (
                    target_turn is None or opencode_owner.waiting(target_turn)
                    or (terminal_only and target_turn["state"] != "terminal")
                ):
                    continue
                seen_attempt_ids.add(attempt_id)
                if (
                    attempt["state"] == "reconciling_steer"
                    and attempt.get("current_receipt_outcome") == "accepted"
                ):
                    accepted_steer_attempts.append(attempt)
                    continue
                if not expected_native_id:
                    continue
                steer_attempts.append((attempt, str(target_turn["backend"])))

        for attempt in accepted_steer_attempts:
            result = await self._finish_steer(
                str(attempt["id"]),
                _accepted_steer_receipt(attempt),
                context=None, expected_attempt_id=str(attempt["current_attempt_id"]),
            )
            if result.state != "reconciling_steer":
                recovered.append(str(attempt["session_id"]))

        for attempt, backend in steer_attempts:
            attempt_id = str(attempt["current_attempt_id"])
            receipt = await self._reconcile_steer_attempt(
                backend,
                SteerReconcileRequest(
                    target_session_id=str(attempt["session_id"]),
                    expected_logical_turn_id=str(attempt["current_target_turn_id"]),
                    expected_native_turn_id=str(
                        attempt["current_expected_native_turn_id"]
                    ),
                    attempt_id=attempt_id,
                ),
            )
            outcome = getattr(receipt, "outcome", SteerOutcome.UNKNOWN)
            unknown = str(getattr(outcome, "value", outcome)) == SteerOutcome.UNKNOWN.value
            if not unknown or attempt["state"] == "steering":
                result = await self._finish_steer(
                    str(attempt["id"]), receipt, context=None, expected_attempt_id=attempt_id,
                )
                if result.state != "reconciling_steer":
                    recovered.append(str(attempt["session_id"]))
                    continue
                if not unknown:
                    continue
                # A crash may have left the write open. Evaluate its freshly
                # persisted UNKNOWN in this same recovery, not the next process.
                with self._sqlite_engine().connect() as conn:
                    saved = delivery_store.get_delivery(conn, str(attempt["id"]))
                if not saved or saved["current_attempt_id"] != attempt_id:
                    continue
                attempt = saved
            missing = getattr(receipt, "reason", None) in {"reconciliation_target_unavailable", "attempt_not_found"}
            if await self._end_unknown_steer(attempt, lost_runtime=service_restart and missing):
                recovered.append(str(attempt["session_id"]))
        return recovered

    async def turn_inbox_attempt_ids_async(
        self,
        turn_id: str,
    ) -> set[str]:
        if not turn_id:
            return set()

        def _query() -> set[str]:
            if not self._durable_schema_available():
                return set()
            attempt_ids: set[str] = set()
            with self._sqlite_engine().connect() as conn:
                turn_row = delivery_store.get_turn(conn, turn_id)
                start_aid = str((turn_row or {}).get("start_attempt_id") or "").strip()
                if start_aid:
                    attempt_ids.add(start_aid)
                pending_ids = conn.execute(
                    select(delivery_rows.c.current_attempt_id).where(
                        delivery_rows.c.current_target_turn_id == turn_id,
                        delivery_rows.c.state.in_(("steering", "reconciling_steer")),
                        delivery_rows.c.current_attempt_id.is_not(None),
                    )
                ).scalars()
                for raw_id in pending_ids:
                    aid = str(raw_id or "").strip()
                    if aid:
                        attempt_ids.add(aid)
                rows = conn.execute(
                    select(delivery_rows.c.delivery_history_json)
                    .where(delivery_rows.c.turn_id == turn_id)
                    .where(delivery_rows.c.turn_role == "steer")
                ).all()
            for (raw_history,) in rows:
                try:
                    parsed = json.loads(raw_history) if isinstance(raw_history, str) and raw_history else {}
                except ValueError:
                    parsed = {}
                events = parsed.get("events") if isinstance(parsed, dict) else None
                if not isinstance(events, list):
                    continue
                for event in events:
                    if not isinstance(event, dict):
                        continue
                    if (
                        str(event.get("kind") or "") == "steer"
                        and str(event.get("outcome") or "") == "accepted"
                        and str(event.get("turn_id") or "") == turn_id
                    ):
                        aid = str(event.get("attempt_id") or "").strip()
                        if aid:
                            attempt_ids.add(aid)
            return attempt_ids

        return await asyncio.to_thread(_query)

    @staticmethod
    def _claude_has_later_input(conn: Connection, turn_id: str) -> bool:
        # The transcript proves only the primary input. Claude cannot reconcile an
        # unknown write after restart; it can retire only once this Turn ends.
        return any(
            d["state"] in ("steering", "reconciling_steer")
            or (d["state"] == "accepted" and d["turn_role"] == "steer")
            for d in delivery_store.deliveries_for_turn(conn, turn_id)
        )

    def preserve_native_cut(self, turn_id: str | None) -> bool:
        """Only an accepted native generation can pass from shutdown to startup.

        The native transport can close before or after the service flush. Keep
        both releases from settling a lost stream, but never hide a real Stop.
        """
        from core.restart_resume import stop_requested

        if not turn_id or turn_id in self._early_stops:
            return False
        with self._sqlite_engine().connect() as conn:
            turn = delivery_store.get_turn(conn, turn_id)
            return bool(turn and turn["backend"] in delivery_store.NATIVE_RESTART_BACKENDS and turn["state"] == "active"
                        and turn["start_receipt_outcome"] == "accepted"
                        and delivery_store.recorded_execution(turn).get("thread_id")
                        and not stop_requested(conn, turn))

    def _native_final(self, turn_id: str, *, shutdown: bool = False) -> tuple[str, str, str] | None:
        """Off-loop read. The native Turn id alone does not identify its conversation."""
        with self._sqlite_engine().connect() as conn:
            turn = delivery_store.get_turn(conn, turn_id)
            if not turn or turn["state"] != "active" or not turn["native_turn_id"]:
                return None
            if shutdown and turn["backend"] == "claude" and self._claude_has_later_input(conn, turn_id):
                return None
            thread = self._native_thread(conn, turn["session_id"], turn["backend"])
        if not thread:
            return None
        if turn["backend"] == "claude":
            from modules.agents.native_sessions.claude import completed_answer as claude_answer

            answer = claude_answer(thread, delivery_store.recorded_execution(turn))
        elif turn["backend"] == "codex":
            from modules.agents.codex.search_history import completed_answer

            answer = completed_answer(thread, turn["native_turn_id"])
        else:
            return None
        return (thread, turn["native_turn_id"], answer) if answer else None

    @staticmethod
    def _native_thread(conn: Connection, session_id: str, backend: str = "codex") -> str | None:
        row = conn.execute(select(agent_sessions.c.native_session_id).where(
            agent_sessions.c.id == session_id, agent_sessions.c.agent_backend == backend,
            agent_sessions.c.status == "active",
        )).first()
        return str(decode_session_value(row[0]) or "") if row else None  # Empty until SDK init.

    def _retry_slow_read(self, tid: str) -> bool:
        self._slow_reads[tid] = self._slow_reads.get(tid, 0) + 1
        return self._slow_reads[tid] <= len(self.RESTART_RECOVERY_RETRY_DELAYS)

    async def _claude_leftover(self, turn_id: str, attempt_id: str) -> tuple[str, bool]:
        from core.restart_resume import stop_requested

        with self._sqlite_engine().connect() as conn:
            turn = delivery_store.get_turn(conn, turn_id)
            if not turn or turn["state"] != "active" or turn["start_attempt_id"] != attempt_id:
                return "changed", False
            route = delivery_store.recorded_execution(turn)
            if not (writer := route.get("claude_writer")) or process_isolation.started_here(writer):
                return "legacy", False
            thread = self._native_thread(conn, turn["session_id"], "claude")
            if thread is None or (route.get("thread_id") and route["thread_id"] != thread):
                return "unavailable", False
            stopping = stop_requested(conn, turn) or turn_id in self._early_stops

        def inspect():
            state = process_isolation.writer_state(writer)
            if stopping:
                commands = delivery_store._json_object(turn["control_receipt_json"]).get("commands", [])
                if any(process_isolation.writer_state(child) != "gone" for child in commands):
                    return "alive"  # Stop must account for every captured command, even after CLI exit.
                if state == "gone":
                    return "stopped"
            return state

        try:
            state = await asyncio.wait_for(asyncio.to_thread(inspect), timeout=3)
        except asyncio.TimeoutError:
            if stopping or self._retry_slow_read(turn_id):
                return "changed", False
            state = "unknown"
        if state == "alive":
            self._slow_reads.pop(turn_id, None)
        if bool(delivery_store.leftover_since(turn)) == (state == "alive"):
            return state, False

        def change():
            with self._sqlite_engine().begin() as conn:
                return delivery_store.set_leftover(conn, turn, state == "alive")

        return (state, True) if await asyncio.to_thread(change) else ("changed", False)

    async def _recover_native_final(self, session_id: str, turn_id: str, attempt_id: str, backend: str) -> bool:
        """Use the live terminal dispatcher, including its delivery and Run receipts."""
        from core.agent_output import TurnEnd, emit_output
        from core.restart_resume import stop_requested
        from storage.models import MESSAGE_TURN_ID_SQL

        if turn_id in self._recovering_finals:
            return True
        self._recovering_finals.add(turn_id)
        try:
            # A stalled transcript must not block every later Session in the startup pass.
            try:
                found = await asyncio.wait_for(asyncio.to_thread(self._native_final, turn_id),
                                               timeout=3 if backend == "claude" else None)
            except asyncio.TimeoutError:
                if backend != "claude" or not self._retry_slow_read(turn_id):
                    return False
                self._retry_restart_recovery(session_id, turn_id)
                return True
            if not found:
                return False
            thread, native, answer = found
            await self._recover_steer_attempts(session_id, target_turn_id=turn_id)
            with self._sqlite_engine().connect() as conn:
                turn = delivery_store.get_turn(conn, turn_id)
                if not turn or turn["state"] != "active" or turn["start_attempt_id"] != attempt_id:
                    return True
                if (turn["native_turn_id"] != native or turn["start_receipt_outcome"] != "accepted"
                        or self._native_thread(conn, session_id, turn["backend"]) != thread
                        or stop_requested(conn, turn) or turn_id in self._early_stops):
                    return False
                if turn["backend"] == "claude":
                    if self._claude_has_later_input(conn, turn_id):
                        return False
                elif delivery_store.turn_has_unresolved_steer(conn, turn_id):
                    self._retry_restart_recovery(session_id, turn_id)
                    return True
                initial = delivery_store.initial_deliveries_for_turn(conn, turn_id)
                # A Codex reply before the last item is also a result, but carries
                # its item id; it cannot stand in for the Turn's final delivery.
                receipt = conn.scalar(text(
                    "SELECT id FROM messages INDEXED BY ix_messages_turn_id "
                    f"WHERE ({MESSAGE_TURN_ID_SQL}) = :tid AND session_id = :sid "
                    "AND type = 'result' AND author = 'agent' AND json_extract(metadata_json, '$.detached') IS NOT 1 "
                    "AND json_extract(metadata_json, '$.output_id') IS NULL "
                    "AND json_extract(metadata_json, '$.codex_reply') IS NOT 1 LIMIT 1"
                ), {"tid": turn_id, "sid": session_id})
            context = self._delivery_context(session_id)
            if not self._transport_can_deliver(context.platform):
                held = self._reruns_awaiting_transport.setdefault(context.platform, [])
                if (session_id, turn_id) not in held:
                    held.append((session_id, turn_id))
                return True
            self._prepare_turn_dispatch(context, turn, initial)
            self._append_accepted_agent_run_ids(context.platform_specific, self.accepted_agent_run_ids_for_turn(turn_id))
            output = MessageOutput(completes_turn=True, completes_run=True, persisted_row_id=receipt)
            # The dispatcher owns the result, including a previous process's
            # display receipt. Its terminal write may still be pending on SQLite.
            await emit_output(self.controller, context, TurnEnd(text=answer, output=output))
            await self._join_terminal_cleanup(turn_id)
            with self._sqlite_engine().connect() as conn:
                current = delivery_store.get_turn(conn, turn_id)
            if not current or current["state"] != "active":
                return True
        except Exception:
            logger.exception("Could not recover native final for Turn=%s", turn_id)
        finally:
            self._recovering_finals.discard(turn_id)
        # Count failed attempts only, not waits for a steer or transport. A
        # permanently broken delivery must not keep the Session's queue blocked.
        failures = self._final_failures.get(turn_id, 0) + 1
        if failures >= 3:
            return False
        self._final_failures[turn_id] = failures
        self._retry_restart_recovery(session_id, turn_id)
        return True

    async def _recover_restart_cut_turn(
        self,
        turn_id: str,
        attempt_id: str,
        *,
        defer_status_projection: bool = False,
        lost_poll: dict[str, Any] | None = None,
    ) -> str:
        """Continue the original Turn, leaving shell settlement to the Vibey adapter."""
        restart_epoch = self._managed_restart_epoch
        if self._resume_dispatch_fenced(restart_epoch):
            return "wait"
        with self._sqlite_engine().connect() as conn:
            turn = delivery_store.get_turn(conn, turn_id)
            if turn is None or str(turn.get("start_attempt_id") or "") != attempt_id:
                return "unavailable"
            if self._start_is_live(str(turn["session_id"]), turn_id, attempt_id):
                return "rerun"
            decision = self._restart_resume_coordinator().lost_runtime(conn, turn)
            if turn["backend"] in delivery_store.NATIVE_RESTART_BACKENDS:
                from core.restart_resume import resume_dispatch, resume_dispatch_ready

                previous = resume_dispatch(conn, turn)
                native_id = turn["native_turn_id"]
                if not native_id and previous and resume_dispatch_ready(turn, previous):
                    native_id = previous.get("interrupted_turn")
                if not native_id or turn_id in self._early_stops:
                    return "unavailable"  # Never retry a possibly written continuation.
                if turn["backend"] == "opencode" and not (
                    lost_poll and opencode_owner.owns_cut(conn, turn, lost_poll, native_id)
                ):
                    return "unavailable"
                if turn["backend"] == "antigravity":
                    thread = delivery_store.recorded_execution(turn).get("thread_id")
                    owner = (delivery_store.interrupted_acp_owner(turn, thread) if turn["native_turn_id"]
                             else previous.get("acp_owner"))
                    if not owner or delivery_store.acp_result_recorded(conn, turn):
                        return "unavailable"
        if decision.disposition != "continue_native":
            return decision.disposition
        session_id = str(turn["session_id"])
        try:
            platform = str(getattr(self._delivery_context(session_id), "platform", "") or "")
        except Exception:
            logger.exception("restart rerun could not resolve Turn=%s's surface; retrying", turn_id)
            return "wait"
        if not self._transport_can_deliver(platform):
            held = self._reruns_awaiting_transport.setdefault(platform, [])
            if (session_id, turn_id) not in held:
                held.append((session_id, turn_id))
            return "held"
        # The durable rotation and running-status write precede the projection.
        # The drain must already see this continuation when either one yields.
        self._dispatching_starts[attempt_id] = session_id
        try:
            steps = None
            running = frozenset()
            if turn["backend"] == "antigravity":
                from modules.agents.antigravity.agent import prior_writer_gone

                if not await asyncio.wait_for(asyncio.to_thread(prior_writer_gone, owner), timeout=3):
                    return "unavailable"
            elif turn["backend"] == "claude":
                from modules.agents.claude_process_reaper import surviving_steps
                from modules.agents.native_sessions.claude import interrupted_steps

                route = delivery_store.recorded_execution(turn)

                try:
                    async with async_timeouts.timeout(3):
                        if await asyncio.to_thread(process_isolation.writer_state, route.get("claude_writer")) != "gone":
                            return "unavailable"
                        steps = await asyncio.to_thread(interrupted_steps, route["thread_id"], route)
                        if steps is None:
                            return "unavailable"
                        running = await asyncio.to_thread(surviving_steps, route, steps)
                except asyncio.TimeoutError:
                    return "wait" if self._retry_slow_read(turn_id) else "unavailable"
            elif turn["backend"] == "codex":
                from modules.agents.codex.search_history import interrupted_steps

                thread = delivery_store.recorded_execution(turn)["thread_id"]
                steps = await asyncio.to_thread(interrupted_steps, thread, native_id)
                if steps is None:
                    return "unavailable"
            if not await asyncio.to_thread(self._rotate_for_rerun, turn_id, attempt_id, int(turn["version"]), lost_poll):
                return "wait"
            started = await self._rerun_turn(
                turn_id, restart_epoch, defer_status_projection=defer_status_projection, native_steps=steps, running=running,
            )
        except Exception:
            if turn["backend"] in delivery_store.NATIVE_RESTART_BACKENDS:
                logger.exception("Could not reopen interrupted Turn=%s", turn_id)
                return "unavailable"
            logger.exception("restart rerun could not start Turn=%s; retrying", turn_id)
            return "wait"
        finally:
            self._dispatching_starts.pop(attempt_id, None)
        if started is None or (not started and self._resume_dispatch_fenced(restart_epoch)):
            return "wait"
        return "rerun" if started else "unavailable"

    def _rotate_for_rerun(
        self, turn_id: str, attempt_id: str, decided_version: int, lost_poll: dict[str, Any] | None = None,
    ) -> bool:
        """The rerun's writer transaction, off the controller loop: the restart streak, and
        the dead runtime generation released, while the Turn is still as the decision read
        it. A concurrent recovery pass that rotated it first (and whose rerun may have bound
        its own generation since) moved its version, so this one releases nothing."""

        from core.restart_resume import (
            PROCESS_TOKEN, record_resume_dispatch, restart_resume_plan, restart_streak,
            resume_dispatch, resume_dispatch_identity, resume_dispatch_ready,
        )

        with self._sqlite_engine().begin() as conn:
            reserve_write_lock(conn)
            turn = delivery_store.get_turn(conn, turn_id)
            if (
                turn is None
                or int(turn["version"]) != decided_version
                or str(turn.get("start_attempt_id") or "") != attempt_id
                or restart_resume_plan(conn, turn) != "rerun"
            ):
                return False
            dispatch = resume_dispatch(conn, turn)
            ready = dispatch is not None and resume_dispatch_ready(turn, dispatch)
            if turn["backend"] == "opencode":
                interrupted = turn["native_turn_id"] or (dispatch.get("interrupted_turn") if ready else None)
                if not lost_poll or not opencode_owner.owns_cut(conn, turn, lost_poll, interrupted):
                    return False
            if ready:
                return True  # This vacant generation has not yet been claimed.
            streak, response_seq = restart_streak(conn, turn)
            rotated = delivery_store.rotate_restart_generation(
                conn,
                turn_id,
                expected_version=int(turn["version"]),
                streak=streak,
                response_seq=response_seq,
                process=PROCESS_TOKEN,
            )
            if rotated is None:
                return False
            record_resume_dispatch(conn, rotated, {
                "phase": "ready", "owner": resume_dispatch_identity(rotated), "generation": rotated["version"],
                **({"interrupted_turn": turn["native_turn_id"]}
                   if turn["backend"] in delivery_store.NATIVE_RESTART_BACKENDS else {}),
                **({"acp_owner": delivery_store.interrupted_acp_owner(turn, delivery_store.recorded_execution(turn)["thread_id"])}
                   if turn["backend"] == "antigravity" else {}),
            })
            return True

    def _claim_managed_resume(self, turn_id: str, expected: dict[str, Any], *, withdraw: bool = False) -> bool:
        """Spend or restore the vacant generation's exact dispatch receipt."""
        from core.restart_resume import (
            record_resume_dispatch, restart_resume_plan, resume_dispatch, resume_dispatch_ready,
        )

        with self._sqlite_engine().begin() as conn:
            reserve_write_lock(conn)
            turn = delivery_store.get_turn(conn, turn_id)
            if turn is None or turn["state"] == "terminal":
                return withdraw
            saved = resume_dispatch(conn, turn)
            consumed = {**expected, "phase": "consumed"}
            if not resume_dispatch_ready(turn, expected):
                return False
            if withdraw:
                if saved == expected:
                    return True
                if saved != consumed:
                    return False
                record_resume_dispatch(conn, turn, expected)
                return True
            if saved != expected or restart_resume_plan(conn, turn) != "rerun":
                return False
            record_resume_dispatch(conn, turn, consumed)
            return True

    def _resume_dispatch_fenced(self, restart_epoch: int) -> bool:
        # A withdrawn handoff permits a fresh recovery pass, not a dispatch
        # that was already on the losing side of that handoff.
        return (restart_epoch != self._managed_restart_epoch or self._managed_restart is not None
                or self._shutting_down or getattr(self.controller, "shutdown_requested", False) is True)

    async def _admit_managed_resume(self, turn_id: str, resume: _ManagedResume) -> bool:
        """Arbitrate on the controller loop; keep custody of any delegated writer."""
        from core.runtime_work import land_step

        if self._resume_dispatch_fenced(resume.restart_epoch):
            return False
        completed = asyncio.get_running_loop().create_future()
        self._managed_resume_claims.add(completed)
        proved = False
        try:
            def save(*, withdraw: bool = False):
                return self._run_off_loop(partial(retry_sqlite_write, partial(
                    self._claim_managed_resume, turn_id, resume.receipt, withdraw=withdraw,
                )))

            step, cancelled = await land_step(save())
            try:
                claimed = None if step.cancelled() else step.result()
            except Exception:
                claimed = None
                logger.exception("Could not claim managed continuation for Turn=%s", turn_id)
            if claimed and not cancelled and not self._resume_dispatch_fenced(resume.restart_epoch):
                proved = True
                return True  # The projected runner calls dispatch before its next yield.
            if claimed is False:
                proved = True  # This writer did not spend a dispatch right.
            else:
                # No backend saw this attempt. Restore only its exact receipt.
                withdrawn, withdraw_cancelled = await land_step(save(withdraw=True))
                cancelled |= withdraw_cancelled
                try:
                    proved = not withdrawn.cancelled() and withdrawn.result()
                except Exception:
                    logger.exception("Could not withdraw managed continuation for Turn=%s", turn_id)
            if cancelled:
                raise asyncio.CancelledError
            return False
        finally:
            if not proved and self._managed_restart is not None:
                self._managed_restart.resume_claim_failed = True
            completed.set_result(proved)
            self._managed_resume_claims.discard(completed)

    def _start_is_live(self, session_id: str, turn_id: str, attempt_id: str) -> bool:
        projected = self.in_flight.get(session_id)
        return attempt_id in self._dispatching_starts or (
            projected is not None and projected.logical_turn_id == turn_id and not projected.task.done()
        )

    async def gate_opencode_restore(self, owner: dict, adapter: Any) -> bool:
        """Check the normal restore read-only. Recheck a new mismatch under the writer."""
        def claim():
            with self._sqlite_engine().connect() as conn:
                if not self._has_durable_schema(conn):
                    return False, False, None
                blocked, notify = opencode_owner.gate(conn, owner, write=False)
                turn = delivery_store.get_turn(conn, owner["turn"])
                if not blocked or opencode_owner.waiting(turn):
                    return blocked, notify, turn
            with self._sqlite_engine().begin() as conn:
                reserve_write_lock(conn)
                blocked, notify = opencode_owner.gate(conn, owner)
                return blocked, notify, delivery_store.get_turn(conn, owner["turn"])

        blocked, notify, turn = await asyncio.to_thread(claim)
        if blocked and opencode_owner.waiting(turn):
            await self._resume_opencode_wait(turn, adapter, notify=notify)
        return blocked

    async def _resume_opencode_wait(self, turn: dict, adapter: Any = None, *, notify: bool) -> None:
        # Both poll restore and durable recovery can see the same Stop. The
        # Stop lock and its fresh read make a second visit a no-op.
        if delivery_store.person_stop_origin(turn):
            await self._stop_opencode_owner(turn, adapter=adapter)
            return
        self._watch_opencode_owner(turn, adapter)
        if notify:
            self._owner_wait_notice(turn, "ownerWaiting")

    async def _mark_owner_notice_delivered(self, turn_id: str) -> None:
        def save():
            with self._sqlite_engine().begin() as conn:
                reserve_write_lock(conn)
                opencode_owner.mark_notified(conn, turn_id)

        await asyncio.to_thread(save)

    def _owner_wait_notice(self, turn: dict, key: str) -> None:
        tid = turn["id"]
        if key == "ownerWaiting":
            if tid in self._owner_wait_announced:
                return
            self._owner_wait_announced.add(tid)

        async def send():
            delivered = await self._report_interrupted_turn(
                turn["session_id"], "", tid, "opencode",
                message_key=f"turn.interrupted.{key}", notice_id=f"{key}:{tid}",
            )
            if delivered and key == "ownerWaiting":
                await self._mark_owner_notice_delivered(tid)

        task = asyncio.create_task(send())
        self._owner_notices.add(task)
        task.add_done_callback(self._owner_notices.discard)

    def _read_owner_turn(self, tid: str) -> dict | None:
        with self._sqlite_engine().connect() as conn:
            return delivery_store.get_turn(conn, tid)

    def _watch_opencode_owner(self, turn: dict, adapter: Any = None) -> None:
        tid = turn["id"]
        if self._shutting_down or tid in self._owner_observers:
            return
        task = asyncio.create_task(self._observe_opencode_owner(turn, adapter), name=f"owner-wait:{tid}")
        self._owner_observers[tid] = task
        task.add_done_callback(lambda _: self._owner_observers.pop(tid, None))

    async def _observe_opencode_owner(self, turn: dict, adapter: Any) -> None:
        owner = opencode_owner.waiting(turn)
        while not self._shutting_down:
            try:
                if adapter is None:
                    adapter = self.controller.agent_service.get("opencode")
                if await adapter.observe_restart_owner(owner):
                    # Stop may cancel a read, but must never cancel a committed release
                    # between its terminal transaction and dispatching the successor.
                    async with self._stop_locks.setdefault(turn["id"], asyncio.Lock()):
                        result = await self._release_opencode_owner(
                            turn, stopped=False, confirmed=True, adapter=adapter,
                        )
                    if result["ok"]:
                        return
                if not opencode_owner.waiting(await asyncio.to_thread(self._read_owner_turn, turn["id"])):
                    return
            except Exception:
                logger.debug("OpenCode owner still unverified: %s", turn["id"], exc_info=True)
            await asyncio.sleep(5)

    async def _stop_claude_leftover(
        self, owner: dict, *, person_stop: bool, run_id: str | None, suppress_callback: bool, stopped_by: str | None,
    ) -> dict:
        """No runtime to address. Claim the original generation before touching its writer."""
        from modules.agents.claude_process_reaper import leftover_commands, stop_leftover_writer

        sid, tid, attempt = owner["session_id"], owner["id"], owner["start_attempt_id"]
        failed = {"ok": False, "session_id": sid, "code": "stop_failed"}
        route = delivery_store.recorded_execution(owner)
        writer = route["claude_writer"]

        def claim():
            with self._sqlite_engine().begin() as conn:
                reserve_write_lock(conn)
                current = delivery_store.get_turn(conn, tid)
                if (not current or current["state"] != "active" or current["start_attempt_id"] != attempt
                        or delivery_store.recorded_execution(current) != route):
                    return "stop_failed"
                if run_id:
                    reached, reason = delivery_store.agent_run_input_reached_turn(conn, run_id=run_id, turn_id=tid)
                    if not reached:
                        return reason
                    cancellation = apply_live_agent_run_cancellation_in_connection(
                        conn, run_id, session_id=sid, detach=False, suppress_callback=suppress_callback, stopped_by=stopped_by,
                    )
                    if cancellation != "cancel_requested":
                        return cancellation
                if not self._control_in_progress(current):
                    current = self._claim_p0_control(conn, current, should_interrupt=True, person_stop=person_stop)
                receipt = delivery_store._json_object(current["control_receipt_json"])
                commands.extend(child for child in receipt.get("commands", []) if child not in commands)
                if commands and not delivery_store.cas_turn(
                    conn, tid, expected_version=current["version"], expected_states=("active",),
                    values={"control_receipt_json": json.dumps(dict(receipt, commands=commands))},
                ):
                    raise RuntimeError("Lost Stop ownership")
                return None

        async with self._stop_locks.setdefault(tid, asyncio.Lock()):
            if self._start_is_live(sid, tid, attempt):
                return failed
            commands = await asyncio.to_thread(leftover_commands, writer, route.get("claude_written_at"))
            if reason := await asyncio.to_thread(claim):
                return {**failed, "code": reason}
            if not await asyncio.to_thread(stop_leftover_writer, writer, commands):
                self._retry_restart_recovery(sid, tid)
                return failed
            terminal = await self._terminalize_durable_turn_async(
                tid, "canceled", settled_by=SETTLED_BY_STOPPED, evidence_kind="writer_stopped",
                expected_start_attempt_id=attempt,
            )
        if not terminal.get("changed"):
            return failed
        await self._finish_runtime_stop(sid, tid, terminal, refresh_queue=True)
        return {"ok": True, "session_id": sid, "status": "canceled"}

    async def _finish_runtime_stop(self, sid: str, tid: str, terminal: dict, *, refresh_queue: bool = False) -> None:
        from core.inbox_events import bus

        bus.publish("turn.end", _turn_event_payload(sid, tid))
        if refresh_queue:
            self._publish_queue_update(sid)
        if successor := terminal.get("successor_turn_id"):
            await self._start_persisted_turn(str(successor))
        elif not terminal.get("defer_queue_resume"):
            await self._resume_post_terminal(sid)

    async def _stop_opencode_owner(
        self, turn: dict, *, person_stop: bool = False, disabled: bool = False, adapter: Any = None,
        run_id: str | None = None, suppress_callback: bool = False, stopped_by: str | None = None,
    ) -> dict:
        tid = turn["id"]
        async with self._stop_locks.setdefault(tid, asyncio.Lock()):
            if person_stop:
                # Claim before the native interrupt. A joining Stop keeps the original control's origin.
                def claim_stop():
                    with self._sqlite_engine().begin() as conn:
                        reserve_write_lock(conn)
                        current = delivery_store.get_turn(conn, tid)
                        if opencode_owner.waiting(current) and not self._control_in_progress(current):
                            return self._claim_p0_control(conn, current, should_interrupt=True, person_stop=True)
                        return current

                current = await asyncio.to_thread(claim_stop)
            else:
                current = await asyncio.to_thread(self._read_owner_turn, tid)
            if not opencode_owner.waiting(current):
                return {"ok": True, "session_id": turn["session_id"], "status": "stale_released"}
            if run_id:
                def cancel_run():
                    with self._sqlite_engine().begin() as conn:
                        reserve_write_lock(conn)
                        reached, reason = delivery_store.agent_run_input_reached_turn(conn, run_id=run_id, turn_id=tid)
                        if not reached:
                            return reason
                        return apply_live_agent_run_cancellation_in_connection(
                            conn, run_id, session_id=turn["session_id"], detach=False,
                            suppress_callback=suppress_callback, stopped_by=stopped_by,
                        )

                cancellation = await asyncio.to_thread(cancel_run)
                if cancellation != "cancel_requested":
                    return {"ok": False, "session_id": turn["session_id"], "code": cancellation}
            observer = self._owner_observers.get(tid)
            if observer:
                observer.cancel()
                await asyncio.gather(observer, return_exceptions=True)
            if disabled:
                return await self._release_opencode_owner(current, stopped=True, confirmed=False, disabled=True)
            try:
                if adapter is None:
                    adapter = self.controller.agent_service.get("opencode")
                async with async_timeouts.timeout(2):
                    confirmed = bool(await adapter.observe_restart_owner(opencode_owner.waiting(current), stop=True))
            except Exception:
                confirmed = False
            result = await self._release_opencode_owner(current, stopped=True, confirmed=confirmed, adapter=adapter)
            if not result["ok"] and confirmed:
                # A poll changed between the read and the commit. Stop still releases it.
                result = await self._release_opencode_owner(current, stopped=True, confirmed=False)
            return result

    async def _release_opencode_owner(
        self, turn: dict, *, stopped: bool, confirmed: bool, disabled: bool = False, adapter: Any = None,
    ) -> dict:
        tid, session_id = turn["id"], turn["session_id"]
        if confirmed and not await adapter.retire_confirmed_owner(opencode_owner.waiting(turn)):
            return {"ok": False, "session_id": session_id, "code": "stop_failed"}
        result = await self._terminalize_durable_turn_async(
            tid, "canceled" if stopped and turn["start_receipt_outcome"] == "accepted" else "failed",
            settled_by=SETTLED_BY_BACKEND_DISABLED if disabled else (
                SETTLED_BY_STOPPED if stopped else SETTLED_BY_NO_TERMINAL_RESULT
            ),
            evidence_kind="opencode_owner_ended" if confirmed else "opencode_owner_abandoned",
            expected_start_attempt_id=turn["start_attempt_id"], abandon_unaccepted_start=True,
        )
        if not result.get("changed"):
            latest = await asyncio.to_thread(self._read_owner_turn, tid)
            if latest and latest["state"] == "terminal":
                return {"ok": True, "session_id": session_id, "status": "stale_released"}
            return {"ok": False, "session_id": session_id, "code": "stop_failed"}
        self._owner_wait_announced.discard(tid)
        if not confirmed:
            self._owner_wait_notice(turn, "ownerAbandoned")
        if disabled:
            # The backend drain owns the next launch, including re-enable.
            return {"ok": True, "session_id": session_id, "status": "canceled"}
        if successor := result.get("successor_turn_id"):
            await self._start_persisted_turn(successor)
        elif not result.get("defer_queue_resume"):
            await self._resume_post_terminal(session_id)
        return {"ok": True, "session_id": session_id, "status": "canceled"}

    async def recover_durable_delivery_state(
        self,
        session_id: str | None = None,
        *,
        service_restart: bool = False,
    ) -> list[str]:
        """Restore exact owners after backend restore, then project status.

        ``service_restart`` is the proof that process-bound Claude/Codex runtimes
        cannot still be executing in another live controller recovery pass.
        """

        if session_id is not None:
            await self._join_session_delivery_admission(session_id)
            await self._join_session_native_start(session_id)
            await self._drain_session_pending_terminals(session_id)
        else:
            await self._join_all_delivery_admissions()
            await self._join_all_pending_native_starts()
            await self._drain_all_pending_terminals()
        # Hold newly spawned recovery runners until this recovery pass (and
        # ``project_durable_agent_status``) finishes, or until the outer startup
        # controller reaches ``ready``. Without this gate, already-launched Vibey
        # reruns immediately saturate SQLite writes and the worker thread pool
        # while the loop is still turning round the remaining Sessions.
        owns_local_gate = (
            session_id is None
            and service_restart
            and (self._startup_dispatch_gate is None or self._startup_dispatch_gate.is_set())
        )
        local_gate = self.hold_startup_dispatches() if owns_local_gate else None
        batch_status_projection = bool(
            session_id is None
            and service_restart
            and self._startup_dispatch_gate is not None
            and not self._startup_dispatch_gate.is_set()
        )
        try:
            with self._sqlite_engine().connect() as conn:
                turns = delivery_store.recovery_turns(conn, session_id)
                unresolved_steer_turns = {
                    str(item.get("current_target_turn_id") or "")
                    for item in delivery_store.unresolved_deliveries(conn, session_id)
                    if item["state"] in {"steering", "reconciling_steer"}
                }
            pending_interrupts: list[tuple[str, str]] = []
            pending_steers: list[tuple[str, str]] = []
            unresolved_starts: list[tuple[str, str, str]] = []
            lost_active_turns: list[tuple[str, str, str, str, bool]] = []
            recovered: list[str] = []
            materialized_ids: dict[str, tuple[str, ...]] = {}
            from storage.browser_handover_receipts import reconcile

            for turn in turns:
                turn_id = str(turn["id"])
                target_session = str(turn["session_id"])
                try:
                    # A read: ``_terminalize_durable_turn`` rechecks it under the writer.
                    with self._sqlite_engine().connect() as conn:
                        latest = delivery_store.get_turn(conn, turn_id)
                        terminal_stop_receipt = bool(
                            latest is not None
                            and latest["state"] in delivery_store.TURN_OWNER_STATES
                            and latest.get("control_receipt_outcome") == "not_active"
                        )
                    if opencode_owner.waiting(latest):
                        await self._resume_opencode_wait(
                            latest, notify=not delivery_store._start_receipt(latest).get("opencode_wait_notified"),
                        )
                        continue
                    await asyncio.to_thread(reconcile, turn_id, engine=self._sqlite_engine())
                    if terminal_stop_receipt:
                        terminal = await self._terminalize_durable_turn_async(
                            turn_id,
                            "canceled",
                            settled_by="adapter_not_active",
                            evidence_kind="stop_not_active",
                            evidence={"reason": "not_active", "source": "recovery"},
                        )
                        recovered.append(target_session)
                        projected = self.in_flight.get(target_session)
                        if (
                            projected is not None
                            and projected.logical_turn_id == turn_id
                            and not projected.task.done()
                        ):
                            projected.cancel_settled_by = "adapter_not_active"
                            projected.task.cancel()
                            await asyncio.gather(projected.task, return_exceptions=True)
                            if self.in_flight.get(target_session) is projected:
                                self.in_flight.pop(target_session, None)
                        successor_turn_id = str(terminal.get("successor_turn_id") or "")
                        if successor_turn_id:
                            await self._start_persisted_turn(successor_turn_id)
                        continue
                    identity = self._active_identity(
                        str(turn["backend"]),
                        target_session,
                        turn_id,
                    )
                    # Fast read-only classification for accepted active Turns on
                    # non-restorable backends during startup: no write happens in
                    # this phase, and the subsequent rotate/terminalize CAS rechecks
                    # the exact version/attempt under the writer lock.
                    if (
                        not (identity and identity[0] == turn_id)
                        and service_restart
                        and latest is not None
                        and latest["state"] == "active"
                        and latest.get("start_receipt_outcome") == "accepted"
                        and str(latest.get("backend") or "") in _NON_RESTORABLE_RUNTIME_BACKENDS
                    ):
                        with self._sqlite_engine().connect() as conn:
                            delivery = delivery_store.get_delivery(
                                conn,
                                str(latest.get("initial_delivery_id") or ""),
                            )
                        if delivery is None:
                            raise RuntimeError(f"durable Turn {turn_id} lost its initial Delivery")
                        is_outage_trial = delivery_store.no_automatic_unknown_start_replay(
                            delivery, turn_id
                        )
                        lost_active_turns.append(
                            (
                                target_session,
                                turn_id,
                                str(latest.get("start_attempt_id") or ""),
                                str(latest.get("backend") or ""),
                                is_outage_trial,
                            )
                        )
                        continue
                    with self._sqlite_engine().begin() as conn:
                        reserve_write_lock(conn)
                        latest = delivery_store.get_turn(conn, turn_id)
                        if latest is None or latest["state"] not in delivery_store.TURN_OWNER_STATES:
                            continue
                        if turn["state"] == "waiting" and latest["state"] == "starting":
                            # This successor was activated by an earlier reconciliation in
                            # this same pass. Its native start is live now, not crash residue.
                            continue
                        if identity and identity[0] == turn_id:
                            bound = delivery_store.bind_native_start(
                                conn,
                                turn_id,
                                expected_version=int(latest["version"]),
                                runtime_key=latest.get("runtime_key"),
                                runtime_turn_id=latest.get("runtime_turn_id"),
                                native_turn_id=identity[1],
                            )
                            if (
                                bound is None
                                and latest["state"] == "active"
                                and latest.get("start_receipt_outcome") == "accepted"
                                and str(latest.get("backend") or "") == "opencode"
                                and _same_opencode_native_session(
                                    latest.get("native_turn_id"),
                                    identity[1],
                                )
                            ):
                                bound = delivery_store.rebind_restored_native_generation(
                                    conn,
                                    turn_id,
                                    expected_version=int(latest["version"]),
                                    expected_native_turn_id=str(latest["native_turn_id"]),
                                    restored_native_turn_id=identity[1],
                                )
                            if bound is not None:
                                self._restart_resume_coordinator().record_reattached_identity(
                                    conn,
                                    bound,
                                    identity[1],
                                    _opencode_native_session_id(identity[1]) or "",
                                )
                                initial_batch = delivery_store.initial_deliveries_for_turn(
                                    conn, turn_id
                                )
                                if initial_batch and all(
                                    delivery["state"] == "claimed"
                                    for delivery in initial_batch
                                ):
                                    materialized = delivery_store.materialize_start_acceptance(
                                        conn,
                                        turn_id=turn_id,
                                        evidence={"kind": "restored_native_identity", "native_turn_id": identity[1]},
                                        handed_at=self._handed_unrecorded.get(turn_id),
                                    )
                                    if materialized:
                                        mid = str(materialized[0].get('message_id') or materialized[0]['id'])
                                        materialized_ids[mid] = materialized[0].get('_successors', ())
                                recovered.append(target_session)
                                if delivery_store.pending_control_for_turn(conn, turn_id):
                                    pending_interrupts.append((target_session, turn_id))
                                elif identity[1] and delivery_store.pending_steer_for_turn(
                                    conn,
                                    turn_id,
                                ):
                                    pending_steers.append((target_session, turn_id))
                            continue
                        # A live launch explains missing evidence, not a persisted Stop
                        # or a deferred native binding. Honor both of those above.
                        if latest["state"] == "starting" and self._start_is_live(
                            target_session, turn_id, str(latest["start_attempt_id"]),
                        ):
                            continue
                        delivery = delivery_store.delivery_for_turn(conn, turn_id)
                        if delivery is None:
                            raise RuntimeError(f"durable Turn {turn_id} lost its initial Delivery")
                        is_outage_trial = delivery_store.no_automatic_unknown_start_replay(delivery, turn_id)
                        if latest["state"] == "starting" and not is_outage_trial and latest.get(
                            "start_receipt_outcome"
                        ) is None:
                            latest = delivery_store.mark_start_unknown(
                                conn,
                                turn_id,
                                expected_version=int(latest["version"]),
                                receipt={"reason": "restart_without_native_evidence"},
                            )
                        if (
                            latest is not None
                            and latest["state"] == "starting"
                            and latest.get("start_receipt_outcome") == "unknown"
                            and (
                                str(latest.get("backend") or "") in _NON_RESTORABLE_RUNTIME_BACKENDS
                                or (is_outage_trial and service_restart)
                            )
                        ):
                            unresolved_starts.append(
                                (
                                    target_session,
                                    turn_id,
                                    str(latest.get("start_attempt_id") or ""),
                                )
                            )
                        elif (
                            latest is not None
                            and latest["state"] == "active"
                            and latest.get("start_receipt_outcome") == "accepted"
                            and service_restart
                            and str(latest.get("backend") or "")
                            in _NON_RESTORABLE_RUNTIME_BACKENDS
                        ):
                            lost_active_turns.append(
                                (
                                    target_session,
                                    turn_id,
                                    str(latest.get("start_attempt_id") or ""),
                                    str(latest.get("backend") or ""),
                                    is_outage_trial,
                                )
                            )
                except Exception:
                    if session_id is not None:
                        raise
                    logger.exception(
                        "Failed to inspect recovery Turn=%s for session=%s; scheduling retry and continuing other sessions",
                        turn_id,
                        target_session,
                    )
                    self._retry_restart_recovery(
                        target_session,
                        turn_id,
                        service_restart=service_restart,
                    )

            if service_restart and self._restart_ready_at is None:
                self._restart_ready_at = datetime.now().astimezone()
            for target_session, turn_id, attempt_id, backend, is_outage_trial in lost_active_turns:
                try:
                    if self._start_is_live(target_session, turn_id, attempt_id):
                        continue  # a late restart pass can overlap a new live owner
                    writer = "legacy"
                    if backend == "claude" and not is_outage_trial:
                        async with self._stop_locks.setdefault(turn_id, asyncio.Lock()):
                            writer, changed = await self._claude_leftover(turn_id, attempt_id)
                        if changed:
                            self._publish_queue_update(target_session)
                        if self._start_is_live(target_session, turn_id, attempt_id):
                            continue
                        if writer in ("alive", "changed"):
                            self._retry_restart_recovery(target_session, turn_id)
                            continue
                    can_recover = not is_outage_trial and writer in ("legacy", "gone", "unknown")
                    if (backend in ("codex", "claude") and can_recover
                            and await self._recover_native_final(target_session, turn_id, attempt_id, backend)):
                        if backend == "claude":
                            self._publish_queue_update(target_session)
                        recovered.append(target_session)
                        continue
                    # Legacy receipts can prove a final, never writer death.
                    if backend in delivery_store.RESTART_BACKENDS and can_recover and (backend != "claude" or writer == "gone"):
                        # An accepted steer the dead run left joins the
                        # Turn first; only a Turn that no longer qualifies takes the notice below.
                        if turn_id in unresolved_steer_turns:
                            recovered.extend(
                                await self._recover_steer_attempts(target_session, target_turn_id=turn_id)
                            )
                        outcome = await self._recover_restart_cut_turn(
                            turn_id,
                            attempt_id,
                            defer_status_projection=batch_status_projection,
                        )
                        if outcome in ("wait", "held"):
                            # A steer the dead run may have accepted is not settled yet, so it joins
                            # the Turn before the Turn reruns; or its surface cannot deliver yet, and
                            # its transport's ready callback starts it. The retry keeps the Turn owned.
                            self._retry_restart_recovery(target_session, turn_id)
                            continue
                        if outcome != "unavailable":
                            recovered.append(target_session)
                            continue
                    if backend == "vibey" and not await self._settle_vibey_session(target_session):
                        # Startup recovery left a running job of this Turn to its owner, and no Watch
                        # could take it yet. T2 before T4: the Turn stays open until it is handed over,
                        # so its notice names the Watch and its Runs are not failed under a running
                        # command. A Stop still settles it.
                        self._retry_restart_recovery(target_session, turn_id)
                        continue
                    # Read Run attribution BEFORE terminalizing: the notice below is owed
                    # only to a turn that has none, and terminalization retires the
                    # deliveries the attribution is derived from.
                    owning_run_ids = self.accepted_agent_run_ids_for_turn(turn_id)
                    origin_message_id = self._turn_origin_native_message_id(turn_id)
                    terminal = await self._terminalize_durable_turn_async(
                        turn_id,
                        "canceled" if writer == "stopped" else "failed",
                        settled_by=SETTLED_BY_STOPPED if writer == "stopped" else SETTLED_BY_NO_TERMINAL_RESULT,
                        evidence_kind="writer_stopped" if writer == "stopped" else "restart_runtime_missing",
                        evidence={
                            "backend": backend,
                            "reason": "accepted_turn_runtime_not_restorable",
                        },
                        expected_start_attempt_id=attempt_id,
                    )
                    if not terminal.get("changed"):
                        continue
                    recovered.append(target_session)
                    if backend == "claude":
                        self._publish_queue_update(target_session)
                    if writer == "stopped":
                        from core.inbox_events import bus

                        bus.publish("turn.end", _turn_event_payload(target_session, turn_id))
                    elif not owning_run_ids and not terminal.get("browser_wait_prompt"):
                        await self._report_interrupted_turn(target_session, origin_message_id, turn_id, backend)
                    successor_turn_id = str(terminal.get("successor_turn_id") or "")
                    if successor_turn_id:
                        await self._start_persisted_turn(successor_turn_id)
                except Exception:
                    if session_id is not None:
                        raise
                    logger.exception(
                        "Failed to recover lost active Turn=%s for session=%s; scheduling retry and continuing other sessions",
                        turn_id,
                        target_session,
                    )
                    self._retry_restart_recovery(
                        target_session,
                        turn_id,
                        service_restart=service_restart,
                    )

            for target_session, turn_id, attempt_id in unresolved_starts:
                try:
                    if self._start_is_live(target_session, turn_id, attempt_id):
                        continue
                    terminal = await self._terminalize_durable_turn_async(
                        turn_id,
                        "failed",
                        settled_by="restart_unknown_start",
                        evidence_kind="restart_unknown_start",
                        evidence={
                            "reason": "native_start_acceptance_unrecoverable",
                            "automatic_replay_limit": _MAX_AUTOMATIC_UNKNOWN_START_REPLAYS,
                        },
                        expected_start_attempt_id=attempt_id,
                        replay_unknown_start=True,
                    )
                    if not terminal.get("changed"):
                        continue
                    recovered.append(target_session)
                    retry_turn_id = str(terminal.get("successor_turn_id") or "")
                    if retry_turn_id:
                        await self._start_persisted_turn(retry_turn_id)
                except Exception:
                    if session_id is not None:
                        raise
                    logger.exception(
                        "Failed to recover unresolved start Turn=%s for session=%s; scheduling retry and continuing other sessions",
                        turn_id,
                        target_session,
                    )
                    self._retry_restart_recovery(
                        target_session,
                        turn_id,
                        service_restart=service_restart,
                    )

            recovered.extend(await self._recover_steer_attempts(session_id, service_restart=service_restart))

            for target_session, turn_id in pending_interrupts:
                await self._run_pending_interrupt(target_session, turn_id)
            for target_session, turn_id in pending_steers:
                await self._run_pending_steers(
                    target_session,
                    turn_id,
                    self._delivery_context(target_session),
                )
            # Reservations are definitive pre-write admissions left between the UI /
            # Harness transaction and controller claim. Re-enter the same manager path
            # after adapter restoration; its writer CAS makes concurrent recovery and
            # a late original dispatch idempotent.
            with self._sqlite_engine().connect() as conn:
                reservations = delivery_store.recoverable_reservations(conn, session_id)
            for reservation in reservations:
                target_session = str(reservation["session_id"])
                with run_update_event_transaction(self._sqlite_engine()) as conn:
                    reserve_write_lock(conn)
                    latest = delivery_store.get_delivery(conn, str(reservation["id"]))
                    if latest is None or latest["state"] != "reserved":
                        continue
                    retired = False
                    if not self._has_resolvable_delivery_input(conn, latest):
                        retired = delivery_store.retire_reserved(
                            conn,
                            target_session,
                            str(latest["id"]),
                            reason="empty_or_invalid_reserved_submission",
                        )
                        if retired:
                            retired_delivery = delivery_store.get_delivery(
                                conn,
                                str(latest["id"]),
                            )
                            self._settle_runs_for_retired_delivery(conn, retired_delivery)
                    else:
                        reservation = latest
                if retired:
                    if delivery_store.is_web_composer_input(reservation):
                        self._publish_queue_update(room_of(reservation))
                    logger.warning(
                        "retired reserved Delivery=%s because it has no resolvable input",
                        reservation["id"],
                    )
                    recovered.append(target_session)
                    continue
                try:
                    context = self._delivery_context(target_session)
                    self._hydrate_delivery_context(context, reservation)
                    result = await self.deliver(
                        self._request_from_delivery(
                            reservation,
                            has_attachments=bool(context.files),
                        ),
                        context=context,
                    )
                except Exception:
                    logger.exception(
                        "failed to recover reserved Delivery=%s",
                        reservation["id"],
                    )
                else:
                    # Same as the observation path: nothing else reports the
                    # admission outcome of a Delivery revived by recovery.
                    await self._report_delivery_receipts(
                        target_session,
                        [reservation],
                        state=result.state,
                        admission=result.admission,
                    )
                    if result.state != "reserved":
                        if not result.queue_update_published and delivery_store.is_web_composer_input(reservation):
                            self._publish_queue_update(room_of(reservation))
                        recovered.append(target_session)
            with self._sqlite_engine().connect() as conn:
                terminal_run_owners = delivery_store.recoverable_terminal_turn_agent_run_owners(
                    conn,
                    session_id,
                )
                all_run_ids = {
                    run_id
                    for _terminal_turn, run_ids in terminal_run_owners
                    for run_id in run_ids
                }
                run_rows = {
                    str(row["id"]): row
                    for row in conn.execute(
                        select(
                            agent_runs.c.id,
                            agent_runs.c.status,
                            agent_runs.c.metadata_json,
                        ).where(
                            agent_runs.c.id.in_(all_run_ids)
                        )
                    ).mappings()
                }
                recoverable_owners: list[tuple[dict[str, Any], list[str]]] = []
                for terminal_turn, run_ids in terminal_run_owners:
                    unsettled = [
                        run_id
                        for run_id in run_ids
                        if run_id in run_rows
                        and normalize_run_status(run_rows[run_id]["status"])
                        in {"queued", "running"}
                    ]
                    settled_by = str(terminal_turn.get("settled_by") or "")
                    legacy_pending_notice = False
                    if settled_by in SETTLEMENTS_WITHOUT_RESULT:
                        for run_id in run_ids:
                            row = run_rows.get(run_id)
                            if row is None:
                                continue
                            try:
                                metadata = json.loads(str(row["metadata_json"] or "{}"))
                            except (TypeError, ValueError, json.JSONDecodeError):
                                continue
                            notice = (
                                metadata.get(OWED_FAILURE_NOTICE_KEY)
                                if isinstance(metadata, dict)
                                else None
                            )
                            if (
                                isinstance(notice, dict)
                                and notice.get("state") == "pending"
                                and not str(notice.get("turn_id") or "").strip()
                                and str(
                                    notice.get("interrupt_reason")
                                    or metadata.get("interrupt_reason")
                                    or ""
                                ).strip()
                                == settled_by
                            ):
                                legacy_pending_notice = True
                                break
                    if unsettled or legacy_pending_notice:
                        # Older releases stamped one notice per Run even though the
                        # accepted Delivery relation retained this exact Turn owner.
                        recoverable_owners.append((terminal_turn, run_ids))
            for terminal_turn, run_ids in recoverable_owners:
                self._settle_agent_run_ids_from_terminal_turn(run_ids, terminal_turn)
            with self._sqlite_engine().connect() as conn:
                queued_without_owner = set(
                    delivery_store.queued_session_ids_without_live_turns(conn, session_id)
                )
            for target_session in sorted(queued_without_owner):
                try:
                    await self._resume_post_terminal(target_session)
                except Exception:
                    if session_id is not None:
                        raise
                    logger.exception(
                        "Failed to resume queued backlog for session=%s during recovery; scheduling retry and continuing other sessions",
                        target_session,
                    )
                    self._retry_restart_recovery(
                        target_session,
                        None,
                        service_restart=service_restart,
                    )
            for delivery_id in sorted(materialized_ids):
                await self._publish_materialized_delivery_async(delivery_id, *materialized_ids[delivery_id])
            self.project_durable_agent_status()
            return sorted(set(recovered))
        finally:
            if local_gate is not None:
                if self._startup_dispatch_gate is local_gate:
                    self._startup_dispatch_gate = None
                local_gate.set()

    def project_durable_agent_status(self) -> None:
        with self._sqlite_engine().begin() as conn:
            reserve_write_lock(conn)
            live = delivery_store.session_ids_with_live_turns(conn)
            # Only the sessions projected ``running`` that have Turn history and no
            # live Turn, each checked by an indexed lookup -- not every session that
            # ever ran a Turn, a set that grows with history (#2706).
            # Seeks ``ix_agent_sessions_agent_status`` (agent_status, status).
            stale_running = (
                update(agent_sessions)
                .where(agent_sessions.c.agent_status == "running")
                .where(agent_sessions.c.status == "active")
                .where(
                    exists(
                        select(session_turn_rows.c.id).where(
                            session_turn_rows.c.session_id == agent_sessions.c.id
                        )
                    )
                )
            )
            if live:
                stale_running = stale_running.where(agent_sessions.c.id.notin_(live))
            conn.execute(stale_running.values(agent_status="idle"))
            if live:
                running = conn.execute(
                    update(agent_sessions)
                    .where(agent_sessions.c.id.in_(live))
                    .where(agent_sessions.c.status == "active")
                    .where(agent_sessions.c.agent_status != "running")
                    .values(agent_status="running")
                )
                _ = running.rowcount

    async def _resume_durable_session(self, session_id: str) -> None:
        with self._sqlite_engine().connect() as conn:
            owner = delivery_store.active_turn(conn, session_id)
        if owner is None:
            await self.drain_delivery_queue(session_id)
        elif owner["state"] == "starting":
            await self._start_persisted_turn(str(owner["id"]))
        elif owner['backend'] == 'vibey' and owner['state'] == 'active':
            await self._resume_unread_steers(session_id)

    async def _resume_unread_steers(
        self, session_id: str, *, incoming: DeliveryRequest | None = None, deadline: float | None = None,
    ) -> None:
        # A receipt can land after the next Turn has already started. Use the
        # same guarded head promotion as Send now, never a direct native write.
        def waiting() -> tuple[str, str] | None:
            with self._sqlite_engine().connect() as conn:
                # A person never waits for the backlog. A named reservation's
                # stored provenance takes precedence over a wake-up request.
                if incoming is not None:
                    row = delivery_store.get_delivery(conn, incoming.delivery_id) if incoming.delivery_id else None
                    if delivery_store.sent_by_person(conn, row or {}, payload=None if row else vars(incoming)):
                        return None
                head = delivery_store.claimable_fifo_head(conn, session_id)
                if head and head['priority'] == 'p1' and (delivery_store.turn_carry(head) or {}).get('unread'):
                    owner = delivery_store.active_turn(conn, session_id)
                    if owner and owner['state'] == 'active' and owner['backend'] == 'vibey':
                        return str(head['id']), str(owner['id'])
            return None

        while deadline is None or time.monotonic() < deadline:
            candidate = await self._run_off_loop(waiting)
            if not candidate or (deadline is not None and time.monotonic() >= deadline):
                break
            incoming = None  # Only the first candidate needs the sender check.
            mid, turn_id = candidate
            result = await self._promote_fifo_head(
                session_id, 'vibey', self._delivery_context(session_id), expected_delivery_id=mid, unread_turn=turn_id,
            )
            if result.state != 'accepted':
                break

    @staticmethod
    def _activate_linked_waiting_successor(
        conn: Connection,
        *,
        owner: _RuntimeStartOwner,
        predecessor: dict[str, Any] | None,
    ) -> dict[str, Any] | None:
        """Claim the exact linked successor only behind a terminal winner."""

        if (
            predecessor is None
            or predecessor.get("state") != "terminal"
            or predecessor.get("control_mode") != "replace"
            or predecessor.get("control_state")
            not in {"pending", "interrupting", "waiting_terminal", "reconciling"}
        ):
            return None
        successor_id = str(predecessor.get("control_successor_turn_id") or "")
        delivery_id = str(predecessor.get("control_successor_delivery_id") or "")
        if not successor_id or not delivery_id:
            return None
        successor = delivery_store.get_turn(conn, successor_id)
        delivery = delivery_store.get_delivery(conn, delivery_id)
        if (
            successor is None
            or delivery is None
            or str(successor.get("session_id") or "")
            != str(predecessor.get("session_id") or "")
            or str(successor.get("initial_delivery_id") or "") != delivery_id
            or str(delivery.get("session_id") or "")
            != str(predecessor.get("session_id") or "")
            or str(delivery.get("turn_id") or "") != successor_id
            or str(delivery.get("turn_role") or "") != "initial"
            or delivery.get("turn_position") != 0
        ):
            return None
        binding = conn.execute(
            select(
                agent_sessions.c.agent_backend,
                agent_sessions.c.session_anchor,
                agent_sessions.c.workdir,
            ).where(agent_sessions.c.id == str(successor["session_id"]))
        ).mappings().one_or_none()
        if (
            owner.session_id != str(successor["session_id"])
            or (owner.backend and owner.backend != str(successor["backend"]))
            or not owner.admitted
            or binding is None
            or str(binding["agent_backend"] or "").strip() != owner.backend
            or str(binding["session_anchor"] or "").strip() != owner.session_anchor
            or binding["workdir"] != owner.workdir
        ):
            return None
        return delivery_store.activate_waiting_successor(
            conn,
            turn=successor,
            delivery=delivery,
        )

    async def _resume_linked_control_successor(
        self,
        session_id: str,
        terminal_turn_id: str,
        *,
        observation: RuntimeDeliveryObservation | None = None,
    ) -> str | None:
        """Start only the exact replacement linked from a settled control Turn."""
        if self._defer_for_pending_terminal(session_id):
            return None
        start_attempt_id = ""
        with self._sqlite_engine().connect() as conn:
            observed_terminal = delivery_store.get_turn(conn, terminal_turn_id)
            if not (observed_terminal or {}).get("control_successor_turn_id"):
                return None  # Ordinary completions have no replacement to resume.
            observed_successor = delivery_store.get_turn(
                conn,
                str((observed_terminal or {}).get("control_successor_turn_id") or ""),
            )
        owner_backend = str(
            (observed_successor or observed_terminal or {}).get("backend") or ""
        )
        with self._runtime_start_owner(session_id, owner_backend) as start_owner, self._sqlite_engine().begin() as conn:
            reserve_write_lock(conn)
            terminal = delivery_store.get_turn(conn, terminal_turn_id)
            successor_id = str(
                (terminal or {}).get("control_successor_turn_id") or ""
            )
            successor_delivery_id = str(
                (terminal or {}).get("control_successor_delivery_id") or ""
            )
            predecessors = list(
                conn.execute(
                    select(session_turn_rows.c.id).where(
                        session_turn_rows.c.control_successor_turn_id == successor_id,
                        session_turn_rows.c.control_successor_delivery_id
                        == successor_delivery_id,
                    ).limit(2)  # Two already disprove unique ownership.
                ).scalars()
            )
            session_status = conn.execute(
                select(agent_sessions.c.status)
                .where(agent_sessions.c.id == session_id)
                .limit(1)
            ).scalar_one_or_none()
            if (
                terminal is None
                or terminal["state"] != "terminal"
                or str(terminal["session_id"]) != session_id
                or terminal.get("control_mode") != "replace"
                or not successor_id
                or not successor_delivery_id
                or predecessors != [terminal_turn_id]
                or session_status != "active"
                or (
                    observation is not None
                    and not self._terminal_predecessor_matches_observation(
                        terminal,
                        observation,
                    )
                )
            ):
                return None
            successor = delivery_store.get_turn(conn, successor_id)
            successor_delivery = delivery_store.get_delivery(
                conn, successor_delivery_id
            )
            if (
                successor is None
                or successor_delivery is None
                or str(successor.get("session_id") or "") != session_id
                or str(successor.get("initial_delivery_id") or "")
                != successor_delivery_id
                or str(successor_delivery.get("session_id") or "") != session_id
                or str(successor_delivery.get("turn_id") or "") != successor_id
                or str(successor_delivery.get("turn_role") or "") != "initial"
                or successor_delivery.get("turn_position") != 0
                or (
                    observation is not None
                    and (
                        str(successor.get("id") or "")
                        != str(observation.turn_id or "")
                        or str(successor.get("state") or "")
                        != str(observation.turn_state or "")
                        or int(successor.get("version") or 0)
                        != observation.turn_version
                        or str(successor.get("start_attempt_id") or "")
                        != str(observation.start_attempt_id or "")
                        or str(successor.get("native_turn_id") or "")
                        != str(observation.native_turn_id or "")
                        or str(successor_delivery.get("id") or "")
                        != str(observation.delivery_id or "")
                        or str(successor_delivery.get("state") or "")
                        != str(observation.delivery_state or "")
                        or int(successor_delivery.get("version") or 0)
                        != observation.delivery_version
                        or str(successor_delivery.get("current_attempt_id") or "")
                        != str(observation.delivery_attempt_id or "")
                        or str(
                            successor_delivery.get("current_target_turn_id") or ""
                        )
                        != str(observation.delivery_target_turn_id or "")
                        or str(
                            successor_delivery.get(
                                "current_expected_native_turn_id"
                            )
                            or ""
                        )
                        != str(observation.delivery_expected_native_turn_id or "")
                    )
                )
            ):
                return None
            if successor["state"] == "waiting":
                started = self._activate_linked_waiting_successor(
                    conn,
                    owner=start_owner,
                    predecessor=terminal,
                )
                if started is None:
                    return None
                successor = started
            elif successor["state"] != "starting" or successor_delivery["state"] != "claimed":
                return None
            start_attempt_id = str(successor.get("start_attempt_id") or "")
            if not start_attempt_id:
                raise RuntimeError("linked successor activation has no start attempt")
            if terminal.get("control_state") in {
                "pending",
                "interrupting",
                "waiting_terminal",
                "reconciling",
            }:
                settled = delivery_store.cas_turn(
                    conn,
                    terminal_turn_id,
                    expected_version=int(terminal["version"]),
                    expected_states=("terminal",),
                    values={
                        "control_state": "settled",
                        "control_receipt_outcome": (
                            terminal.get("control_receipt_outcome") or "accepted"
                        ),
                    },
                )
                if settled is None:
                    raise RuntimeError("linked successor terminal resume lost")
        await self._start_persisted_turn(
            successor_id,
            expected_start_attempt_id=start_attempt_id,
        )
        return successor_id

    async def _resume_post_terminal(self, session_id: str) -> None:
        # A read: both continuations recheck under their own writer.
        with self._sqlite_engine().connect() as conn:
            owner = delivery_store.active_turn(conn, session_id)
        if owner is not None:
            await self._resume_durable_session(session_id)
        elif not await self.drain_delivery_queue(session_id):
            # What is held for a provider is the lane's to start. It may have looked while this Turn still counted as running.
            from core.runtime_work import RuntimeWorkLane

            supervisor = getattr(self.controller, "runtime_work_supervisor", None)
            if supervisor is not None:
                supervisor.notify(RuntimeWorkLane.SESSION_DELIVERIES, reset_cursor=True)

    async def _run_dispatch_allowed(self, turn_id: str, attempt_id: str | None) -> bool:
        """An ordinary Run must durably fence dispatch even if the later native bind fails."""
        with self._sqlite_engine().connect() as conn:
            deliveries = delivery_store.initial_deliveries_for_turn(conn, turn_id)
            run_ids = [rid for row in deliveries for rid in delivery_store.agent_run_ids_for_delivery(conn, row)]
            if not run_ids:
                return True
            if all(row["state"] == "accepted" for row in deliveries):
                # A transferred runner already owns native work, including its
                # pending Stop. Only a terminal Run prevents it from joining.
                statuses = conn.execute(select(agent_runs.c.status).where(agent_runs.c.id.in_(run_ids))).scalars().all()
                return len(statuses) == len(run_ids) and all(
                    normalize_run_status(status) in {"queued", "running"} for status in statuses
                )

        def fence() -> bool:
            with self._sqlite_engine().begin() as conn:
                reserve_write_lock(conn)
                turn = delivery_store.get_turn(conn, turn_id)
                if (
                    turn is None or turn["state"] != "starting"
                    or (attempt_id and turn["start_attempt_id"] != attempt_id)
                ):
                    return False
                runs = conn.execute(select(agent_runs.c.status, agent_runs.c.cancel_requested).where(
                    agent_runs.c.id.in_(run_ids), agent_runs.c.delivery_id.in_([row["id"] for row in deliveries]),
                )).all()
                if len(runs) != len(run_ids) or any(
                    run.cancel_requested or normalize_run_status(run.status) not in {"queued", "running"} for run in runs
                ):
                    return False
                # Outage trials already fenced before _run.
                if any(delivery_store.no_automatic_unknown_start_replay(row, turn_id) for row in deliveries):
                    return True
                return turn.get("start_receipt_outcome") is None and delivery_store.mark_start_unknown(
                    conn, turn_id, expected_version=int(turn["version"]), receipt={"reason": "run_dispatch_attempted"},
                ) is not None

        return await self._run_off_loop(partial(retry_sqlite_write, fence))

    async def submit(
        self,
        session_id: Optional[str],
        context: "MessageContext",
        text: str,
        *,
        source: str = SOURCE_HUMAN,
        delivery_intent: Literal["queue", "replace", "steer"] = "queue",
    ) -> TurnSubmissionResult:
        """Admit one caller through the durable Delivery owner."""
        require_runnable_session(session_id)
        from core.message_priority import priority_for_delivery_intent

        priority = priority_for_delivery_intent(delivery_intent)
        if not (isinstance(session_id, str) and session_id):
            # No session key (CLI-style) — just run; nothing to queue against.
            await self._run(None, context, text, source=source)
            return TurnSubmissionResult(
                route="ran",
                delivery_status="ran" if delivery_intent == "replace" else None,
            )

        spec = dict(getattr(context, "platform_specific", None) or {})
        dispatch_text = text
        scheduled_metadata = (
            dict(spec.get("message_metadata") or {})
            if isinstance(spec.get("message_metadata"), dict)
            else {}
        )
        if source == SOURCE_SCHEDULED:
            scheduled_metadata[SCHEDULED_PROVENANCE_KEY] = capture_scheduled_provenance(
                context
            )

        def is_busy() -> bool:
            with self._sqlite_engine().connect() as conn:
                return delivery_store.active_turn(conn, session_id) is not None

        busy = await self._run_off_loop(is_busy)
        source_value = "harness" if source == SOURCE_SCHEDULED else "user"
        delivery_id = str(spec.get("delivery_id") or "").strip() or None
        native_message_id = str(spec.get("native_message_id") or "").strip() or None
        if native_message_id is None and source == SOURCE_SCHEDULED:
            native_message_id = str(getattr(context, "message_id", None) or "").strip() or None
        if delivery_id is None:
            candidate = str(getattr(context, "message_id", None) or "").strip()
            if candidate.startswith("msg_"):
                delivery_id = candidate
        request = DeliveryRequest(
            session_id=session_id,
            priority=priority,
            content=dispatch_text,
            has_content=delivery_store.has_substantive_input(
                text,
                has_attachments=bool(getattr(context, "files", None)),
            ),
            delivery_id=delivery_id,
            scope_id=str(spec.get("scope_id") or "").strip() or None,
            platform=str(getattr(context, "platform", None) or "avibe"),
            source=source_value,
            author="harness" if source == SOURCE_SCHEDULED else "user",
            message_type="harness" if source == SOURCE_SCHEDULED else "user",
            display_text=str(spec.get("display_text") or text),
            content_json=spec.get("message_content") if isinstance(spec.get("message_content"), dict) else None,
            metadata=scheduled_metadata,
            author_id=str(
                spec.get("author_id")
                or (spec.get("task_definition_id") if source == SOURCE_SCHEDULED else "")
                or ""
            ).strip() or None,
            author_name=str(
                spec.get("author_name")
                or (spec.get("task_trigger_kind") if source == SOURCE_SCHEDULED else "")
                or ""
            ).strip() or None,
            native_message_id=native_message_id,
            message_kind=str(
                spec.get("message_kind")
                or (
                    "original"
                    if getattr(context, "is_original_human_text", None) is True
                    or getattr(context, "is_original_human_attachment", None) is True
                    else getattr(context, "message_kind", "unknown")
                )
            ),
        )
        result = await self.deliver(request, context=context)
        enqueued = result.state in ENQUEUED_SUBMISSION_STATES
        if enqueued and not result.queue_update_published:
            from core.inbox_events import bus

            bus.publish("queue.updated", {"session_id": session_id})
        # A named wake can only attest to its own receipt, not a different FIFO head.
        same_input = delivery_id is None or result.delivery_id == delivery_id
        return TurnSubmissionResult(
            route="enqueued" if enqueued else "ran",
            queue_persisted=True,
            target_was_busy=busy,
            delivery_status=result.state if delivery_intent == "replace" else None,
            delivery_state=result.state if same_input else None,
            message_id=result.message_id if same_input else None,
        )

    def browser_receiving_turn_live(self, session_id: str, turn_id: str) -> bool:
        entry = self.in_flight.get(session_id)
        return (
            entry is not None and entry.logical_turn_id == turn_id
            and not (entry.finishing or entry.task.done() or entry.cancel_settled_by)
            and turn_id not in self._pending_terminals
            and turn_id not in getattr(self, "_inflight_terminals", {})
        )

    @staticmethod
    async def _run_browser_hook(hook, *args, **kwargs) -> None:
        try:
            await hook(*args, **kwargs)
        except Exception:
            # Browser lifecycle is ancillary to delivery. Never swallow task cancellation.
            logger.warning("Browser turn lifecycle hook failed")

    async def _run(
        self,
        session_id: Optional[str],
        context: "MessageContext",
        text: str,
        *,
        source: str = SOURCE_HUMAN,
        logical_turn_id: str | None = None,
        delivery_id: str | None = None,
        durable_preallocated: bool = False,
        lifecycle_snapshot: object | None = None,
        defer_status_projection: bool = False,
        managed_resume: _ManagedResume | None = None,
    ) -> None:
        """Start a fire-and-forget turn and HOLD it open until it settles.

        A no-op chunk sink keeps ``dispatch_turn`` alive for the turn's lifetime so
        ``in_flight`` stays populated (Stop works) and the session-level
        ``turn.start`` / ``turn.end`` lifecycle is published for the browser's
        working indicator. After every definitive terminal outcome, the oldest
        compatible queued segment starts immediately. A real safety fence can defer
        that resume, but an idle Session never keeps claimable backlog by policy.

        ``source`` selects the human vs. scheduler turn path in ``dispatch_turn``;
        a scheduled / watch run passes ``SOURCE_SCHEDULED`` so it goes through the
        SAME gate (in_flight + turn.start/turn.end + queue draining) as a Chat turn.
        There is NO turn-duration timeout: a long agent runs for hours and is freed
        only by a real terminal signal (Phase 1a — STUCK/sentinel removed).
        """
        from core.inbox_events import bus

        durable_turn_registered = durable_preallocated
        if durable_preallocated and not logical_turn_id:
            raise ValueError("preallocated durable Turn requires its logical id")
        if context.platform_specific is None:
            context.platform_specific = {}
        context_turn_id = str(context.platform_specific.get("turn_token") or "").strip()
        if isinstance(session_id, str) and session_id:
            if self._durable_schema_available() and not durable_preallocated:
                raise RuntimeError("Session native dispatch requires a preallocated Delivery Turn")
            logical_turn_id = logical_turn_id or context_turn_id or uuid.uuid4().hex
        else:
            logical_turn_id = logical_turn_id or context_turn_id or uuid.uuid4().hex
        context.platform_specific["turn_token"] = logical_turn_id
        startup_gate = (
            self._startup_dispatch_gate
            if (
                durable_turn_registered
                and self._startup_dispatch_gate is not None
                and not self._startup_dispatch_gate.is_set()
            )
            else None
        )

        async def _runner() -> None:
            nonlocal lifecycle_snapshot
            browser = getattr(self, "browser_channel", None)
            browser_caller = None
            if browser is not None and session_id:
                from core.caller_context import CallerContext

                browser_caller = CallerContext(session_id, turn_id=logical_turn_id)
            cancelled = False
            failed = False
            prewrite_refused = False
            durable_terminal_result: dict[str, Any] = {}
            definitive_prewrite_exit = False
            # How this turn's waiter was released, in the ``core.run_settlement``
            # vocabulary. Anything other than a real terminal result means no result
            # is coming, so an ``agent_runs`` row this turn owns has to be settled
            # here — the gate lane returns to ``_execute_agent_run`` long before the
            # turn ends, so nobody downstream can do it (Codex P1).
            settled_by: Optional[str] = None

            deferred_dispatch = False

            def restart_blocks_dispatch() -> bool:
                if managed_resume is not None:
                    return self._resume_dispatch_fenced(managed_resume.restart_epoch)
                # Startup can park a first dispatch as well as a continuation.
                # Releasing the startup gate does not release the restart fence.
                return startup_gate is not None and self._managed_restart is not None

            def defer_restart_dispatch() -> None:
                nonlocal deferred_dispatch, settled_by
                current = self.in_flight.get(session_id)
                if current is not None and current.task is asyncio.current_task():
                    if current.cancel_settled_by == SETTLED_BY_STOPPED:
                        settled_by = SETTLED_BY_STOPPED
                        return
                    current.resume_dispatch_deferred = True
                    current.task.add_done_callback(
                        lambda _task: self._retry_restart_recovery(session_id, logical_turn_id)
                    )
                deferred_dispatch = True

            admitted = False
            try:
                if startup_gate is not None and not startup_gate.is_set():
                    if logical_turn_id:
                        self._startup_gated_turns.add(logical_turn_id)
                    try:
                        await startup_gate.wait()
                    finally:
                        if logical_turn_id:
                            self._startup_gated_turns.discard(logical_turn_id)
                if restart_blocks_dispatch():
                    defer_restart_dispatch()
                    return
                if startup_gate is not None and (
                    self._shutting_down or getattr(self.controller, "shutdown_requested", False) is True
                ):
                    durable_terminal_result = {"changed": False, "defer_queue_resume": True}
                    return
                attempt_id = context.platform_specific.get("delivery_start_attempt_id")
                if durable_turn_registered and logical_turn_id:
                    try:
                        allowed = await self._run_dispatch_allowed(logical_turn_id, attempt_id)
                        if restart_blocks_dispatch():
                            defer_restart_dispatch()
                            return
                        if not allowed:
                            durable_terminal_result = await self._terminalize_durable_turn_async(
                                logical_turn_id,
                                "not_written",
                                settled_by="terminal_run",
                                evidence_kind="terminal_run_before_native_dispatch",
                                expected_start_attempt_id=attempt_id,
                            )
                            return
                    except Exception as exc:
                        if restart_blocks_dispatch():
                            defer_restart_dispatch()
                            return
                        if not _is_sqlite_busy(exc):
                            raise
                        # Neither the guard nor its refusal dispatches. Leave the
                        # durable claim for normal recovery, not a hot resume or
                        # generic dispatch-failure settlement in finally.
                        logger.warning("Run dispatch guard still busy for Turn=%s", logical_turn_id)
                        durable_terminal_result = {"changed": False, "defer_queue_resume": True}
                        return
                snapshot_options = (
                    {"lifecycle_snapshot": lifecycle_snapshot}
                    if lifecycle_snapshot is not None
                    else {}
                )
                dispatch = partial(
                    dispatch_turn_with_outcome,
                    self.controller,
                    context,
                    text,
                    source=source,
                    # ALWAYS pass the no-op sink — even for scheduled runs. It isn't
                    # about the browser (chunks are discarded; avibe renders from
                    # message.new); it makes ``dispatch_turn`` HOLD the turn open
                    # until the backend's terminal result, keeping ``in_flight``
                    # populated for the turn's whole lifetime. With ``on_chunk=None``
                    # an async backend (Codex/Claude) returns at prompt-submit, so the
                    # slot would free + a Chat send could preempt the still-running
                    # scheduled turn (Codex P2).
                    on_chunk=self._noop_chunk,
                    **snapshot_options,
                )
                snapshot_options.clear()
                lifecycle_snapshot = None
                async with bot_im_indicators(self.controller, context):
                    if managed_resume is not None:
                        if not await self._admit_managed_resume(logical_turn_id, managed_resume):
                            defer_restart_dispatch()
                            return
                    elif restart_blocks_dispatch():
                        defer_restart_dispatch()
                        return
                    admitted = True
                    outcome = await dispatch()
                settled_by = outcome.settled_by
                definitive_prewrite_exit = outcome.backend_dispatch_attempted is False
                current = self.in_flight.get(str(session_id or ""))
                if (
                    definitive_prewrite_exit
                    and current is not None
                    and current.task is asyncio.current_task()
                    and current.logical_turn_id == logical_turn_id
                    and current.cancel_settled_by == SETTLED_BY_STOPPED
                ):
                    # OpenCode intentionally absorbs the inner cancellation after
                    # cleaning up its request. Preserve the Stop attribution at
                    # this outer durable boundary so the input is retired instead
                    # of becoming a queued retry.
                    settled_by = SETTLED_BY_STOPPED
            except asyncio.CancelledError:
                cancelled = True
                if not admitted and (managed_resume is not None or restart_blocks_dispatch()):
                    defer_restart_dispatch()
                # Do NOT decide the reason here: the canceller knows it, and it is
                # recorded on the Turn (``cancel_settled_by``) which is only popped
                # in the ``finally`` below. The Stop path sets ``stopped`` before
                # cancellation; an unrelated task cancellation remains unknown and
                # must not release queued work as though the user had stopped it.
                raise
            except Exception:
                if not admitted and restart_blocks_dispatch():
                    defer_restart_dispatch()
                    return
                # Preserve the exact boundary phase even when the handler's own
                # terminal-error persistence raises. A proven pre-write failure is
                # safe to requeue; anything at or beyond adapter entry is logged and
                # retained as an unknown start instead of guessing that it was absent.
                definitive_prewrite_exit = backend_dispatch_attempted(context) is False
                failed = not definitive_prewrite_exit
                settled_by = SETTLED_BY_NO_TERMINAL_RESULT
                logger.exception("internal async dispatch failed for session=%s", session_id)
            finally:
                if deferred_dispatch:
                    # This projection never acquired dispatch. Leave all of
                    # the Turn's durable and backend owners alone.
                    entry = self.in_flight.get(session_id)
                    if entry is not None and entry.task is asyncio.current_task():
                        self.in_flight.pop(session_id, None)
                elif isinstance(session_id, str):
                    entry = self.in_flight.get(session_id)
                    if entry is not None and entry.task is asyncio.current_task():
                        entry.finishing = True
                        self._close_turn_computer_use_admission(entry)
                    self._mark_model_hub_turn_finishing(
                        context, fallback_turn_id=logical_turn_id
                    )
                    await self._join_pending_native_start(logical_turn_id)
                    await self._join_terminal_cleanup(logical_turn_id)
                    prewrite_refused = prewrite_refused or (
                        settled_by == SETTLED_BY_REFUSED_CONCURRENT_TURN
                    )
                    # The turn is over — the agent emitted its terminal result, the
                    # user stopped it, or dispatch raised before any backend turn.
                    # NO turn-duration timeout: the slot is freed only by a real
                    # terminal signal here (Phase 1a — STUCK/sentinel removed).
                    current = self.in_flight.get(session_id)
                    turn = (
                        current
                        if current is not None
                        and current.task is asyncio.current_task()
                        and current.logical_turn_id == logical_turn_id
                        else None
                    )
                    terminal_is_error = bool(
                        turn is not None and turn.terminal_is_error
                    )
                    cancel_defers_queue_resume = bool(
                        turn is not None and turn.cancel_defers_queue_resume
                    )
                    if cancelled:
                        # Attribute the cancellation to whoever caused it. The Turn
                        # carries the cause when the canceller had a more specific one
                        # than an unrelated runner cancellation. Only an explicit
                        # Stop is allowed to project ``stopped`` and release backlog.
                        settled_by = (
                            getattr(turn, "cancel_settled_by", None) if turn is not None else None
                        ) or SETTLED_BY_NO_TERMINAL_RESULT
                    terminal_commit = (context.platform_specific or {}).pop(
                        TERMINAL_COMMIT_KEY, None
                    )
                    preserve_cut = bool(
                        (self._shutting_down or getattr(self.controller, "shutdown_requested", False) is True)
                        and durable_turn_registered and terminal_commit is None
                        and settled_by in (SETTLED_BY_NO_TERMINAL_RESULT, SETTLED_BY_RESTARTED)
                        and not cancel_defers_queue_resume and self.preserve_native_cut(logical_turn_id)
                    )
                    if preserve_cut:
                        durable_terminal_result = {"changed": False, "defer_queue_resume": True}
                        settled_by = SETTLED_BY_RESTARTED
                    reconciled = "changed" in durable_terminal_result

                    async def reconcile_release() -> dict[str, Any]:
                        result = await self._reconcile_durable_runner_release_async(
                            logical_turn_id,
                            cancelled=cancelled,
                            failed=failed,
                            prewrite_refused=prewrite_refused,
                            definitive_prewrite_exit=definitive_prewrite_exit,
                            settled_by=settled_by,
                            terminal_is_error=terminal_is_error,
                            cancel_defers_queue_resume=cancel_defers_queue_resume,
                            failure_evidence=prewrite_failure_evidence(context),
                            terminal_commit=terminal_commit,
                        )
                        if (
                            not cancelled and not definitive_prewrite_exit and not prewrite_refused
                            and not cancel_defers_queue_resume and settled_by != SETTLED_BY_RESTARTED
                            and result.get("defer_queue_resume")
                        ):
                            result = await self._settle_unowned_outage_start_async(
                                str(logical_turn_id),
                                definitive_prewrite=False,
                                suppress_cancel_rearm=True,
                            ) or result
                        if result.get("contended") or result.get("completion_pending"):
                            return await self._join_terminal_cleanup(logical_turn_id)
                        return result

                    if terminal_commit is not None and logical_turn_id and durable_turn_registered:
                        # The emit's own Turn write failed (#2714); this write stands in
                        # for it, so it lands where that one would have: before Hub
                        # finalization, which relies on the row being terminal (#2735).
                        durable_terminal_result = await reconcile_release()
                        # A write that failed again carries no ``changed``; it gets the
                        # attempt after finalization that it would have had on its own.
                        reconciled = "changed" in durable_terminal_result
                    completion = self._settle_model_hub_turn(context, settled_by)
                    if inspect.isawaitable(completion):
                        from core.handlers.model_hub.async_owner import await_owned_task

                        try:
                            await await_owned_task(asyncio.ensure_future(completion))
                        except Exception:
                            logger.warning("Model Hub turn finalization failed", exc_info=True)
                    # Keep the live runner through both Hub and any fallback
                    # completion. Otherwise the retry task can also own resume
                    # when earlier attempts expired before Hub finalized.
                    if not reconciled and logical_turn_id and durable_turn_registered:
                        durable_terminal_result = await reconcile_release()
                    released_projection = turn is not None and self.in_flight.get(session_id) is turn
                    if released_projection:
                        self.in_flight.pop(session_id, None)
                    if released_projection and not preserve_cut:
                        # After the terminal write, so its session.status precedes
                        # turn.end as it does when the emit's own write lands (#2735).
                        bus.publish(
                            "turn.end",
                            _turn_event_payload(session_id, logical_turn_id),
                        )
                    # Only definitive pre-write failure may synthesize an empty
                    # terminal result. Once native work may have produced output, a
                    # persistence failure leaves the durable Turn unresolved for
                    # exact reconciliation; an empty fallback would overwrite that
                    # evidence with a fabricated terminal response.
                    if (
                        definitive_prewrite_exit and not preserve_cut
                        and settled_by != SETTLED_BY_STOPPED
                    ):
                        try:
                            await self.controller.emit_agent_message(
                                context,
                                "result",
                                "",
                                is_error=True,
                                output=terminal_turn_output(),
                            )
                        except Exception:
                            logger.exception(
                                "failed to persist terminal dispatch error for session=%s",
                                session_id,
                            )
                    # Settle before flushing: the next turn must not start while a run
                    # this one owned is still ``running``. Placed after the failure
                    # emit above so the honest outbound terminal writes first and this
                    # guarded write degrades to a no-op.
                    if not preserve_cut:
                        self._settle_turn_owned_agent_runs(context, settled_by)
                    if browser_caller is not None:
                        await self._run_browser_hook(browser.finish_turn, browser_caller)
                    await self._flush_controller_session_bind(session_id)
                    # A real start/reconciliation fence may defer resume. Stop,
                    # failure, and natural completion are all terminal and therefore
                    # all release the Session to its oldest claimable queue segment.
                    defer_durable_resume = bool(
                        durable_turn_registered
                        and durable_terminal_result.get("defer_queue_resume")
                    )
                    should_flush = not (defer_durable_resume or cancel_defers_queue_resume)
                    backend = self._context_backend(context)
                    if should_flush and backend in self._draining_backends:
                        self._deferred_restart_sessions.setdefault(backend, set()).add(session_id)
                    elif should_flush:
                        if durable_turn_registered:
                            await self._resume_post_terminal(session_id)
                        else:
                            await self.flush_queue(session_id)
                    elif (
                        durable_turn_registered
                        and not cancel_defers_queue_resume
                        and settled_by != SETTLED_BY_RESTARTED
                    ):
                        # Stop may persist the old Turn's terminal snapshot before
                        # releasing this runner. In that ordering the terminal CAS
                        # already activated the linked P0 successor, so this runner
                        # sees an idempotent no-op instead of the successor ID.
                        await self._resume_linked_control_successor(
                            session_id,
                            str(logical_turn_id or ""),
                        )

        if isinstance(session_id, str) and session_id:
            from core.runtime_work import land_step, rearm_caught_cancellation

            # Make the DB row authoritative at ACCEPTANCE, before the dispatch
            # task can start: ``update_session``'s backend lock re-checks
            # ``agent_status`` inside its UPDATE predicate, so persisting
            # ``running`` off-loop before creating ``_runner`` closes the
            # startup window without blocking the controller event loop.
            # When startup recovery holds ``startup_gate`` and batches all live
            # status writes into ``project_durable_agent_status`` before release,
            # skip the redundant per-Session write here.
            status_cancelled = False
            if not defer_status_projection:
                status_step, status_cancelled = await land_step(
                    self._set_agent_status_async(session_id, "running")
                )
                try:
                    status_step.result()
                except Exception:
                    logger.debug("set_agent_status_async failed for session=%s", session_id, exc_info=True)
            if managed_resume is not None and (status_cancelled or self._resume_dispatch_fenced(managed_resume.restart_epoch)):
                self._retry_restart_recovery(session_id, logical_turn_id)
                if status_cancelled:
                    rearm_caught_cancellation()
                return
            if durable_turn_registered and logical_turn_id:
                backend = self._context_backend(context)
                projected = self.in_flight.get(session_id)
                aborted = bool(
                    (projected is not None and not projected.task.done())
                    or session_id in self._resetting_conversations
                    or self._defer_for_pending_terminal(session_id)
                    or backend in self._draining_backends
                )
                if (
                    not aborted
                    and isinstance(lifecycle_snapshot, SessionLifecycleSnapshot)
                    and lifecycle_snapshot._state.epoch != lifecycle_snapshot.epoch
                ):
                    aborted = True
                if not aborted:
                    with self._sqlite_engine().connect() as conn:
                        latest_turn = delivery_store.get_turn(conn, logical_turn_id)
                        session_status = conn.execute(
                            select(agent_sessions.c.status).where(agent_sessions.c.id == session_id)
                        ).scalar_one_or_none()
                    if (
                        latest_turn is None
                        or latest_turn["state"] not in delivery_store.TURN_OWNER_STATES
                        or session_status != "active"
                    ):
                        aborted = True
                if aborted:
                    if backend in self._draining_backends:
                        self._deferred_restart_sessions.setdefault(backend, set()).add(session_id)
                    if projected is None or projected.task.done():
                        with self._sqlite_engine().connect() as conn:
                            live_owner = delivery_store.active_turn(conn, session_id)
                            current_status = conn.execute(
                                select(agent_sessions.c.agent_status).where(
                                    agent_sessions.c.id == session_id
                                )
                            ).scalar_one_or_none()
                        same_or_no_owner = (
                            live_owner is None
                            or str(live_owner["id"]) == str(logical_turn_id)
                        )
                        if same_or_no_owner and current_status == "running":
                            idle_step, idle_cancelled = await land_step(
                                self._set_agent_status_async(session_id, "idle")
                            )
                            status_cancelled = status_cancelled or idle_cancelled
                            try:
                                idle_step.result()
                            except Exception:
                                logger.debug(
                                    "set_agent_status_async(idle) rollback failed for session=%s",
                                    session_id,
                                    exc_info=True,
                                )
                    if status_cancelled:
                        rearm_caught_cancellation()
                    return
            task = asyncio.create_task(_runner(), name="internal-dispatch-async")
            if monitor := getattr(self.controller, 'folder_monitor', None):
                monitor.check_later(task, session_id)
            self.in_flight[session_id] = Turn(
                task=task,
                context=context,
                started_at=_utc_now_iso(),
                logical_turn_id=logical_turn_id,
                delivery_id=delivery_id,
            )
            bus.publish(
                "turn.start",
                _turn_event_payload(session_id, logical_turn_id),
            )
            if status_cancelled:
                rearm_caught_cancellation()
        else:
            asyncio.create_task(_runner(), name="internal-dispatch-async")

    async def flush_queue(self, session_id: str) -> bool:
        """Drain one claimable Delivery through the sole FIFO owner."""
        return await self.drain_delivery_queue(session_id)

    async def reconcile_terminal_run_delivery(
        self,
        run_id: str,
        *,
        session_id: str,
    ) -> dict[str, Any]:
        """Retire an exact terminal Run input when no native effect is possible."""

        retired = False
        state: str | None = None
        with run_update_event_transaction(self._sqlite_engine()) as conn:
            reserve_write_lock(conn)
            run = conn.execute(
                select(
                    agent_runs.c.status,
                    agent_runs.c.session_id,
                    agent_runs.c.delivery_id,
                    agent_runs.c.metadata_json,
                )
                .where(agent_runs.c.id == run_id)
                .limit(1)
            ).mappings().first()
            if (
                run is None
                or normalize_run_status(run["status"]) in {"queued", "running"}
                or str(run["session_id"] or "") != session_id
                or not run["delivery_id"]
            ):
                return {"changed": False, "state": None}
            delivery = delivery_store.get_delivery(conn, str(run["delivery_id"]))
            if delivery is None or str(delivery["session_id"]) != session_id:
                return {"changed": False, "state": None}
            state = str(delivery["state"])
            if delivery_store.policy_for(state).run_cancel == "retire":
                if delivery_store.is_quota_row(delivery):
                    # A scheduler refusing a terminal stamp is not a Run cancel,
                    # but must retire the same complete group under the writer.
                    from storage.background_turn_runs import defer_quota_stop

                    retired = delivery_store.retire_for_run_cancellation(conn, session_id, delivery["id"])
                    if retired:
                        defer_quota_stop(conn, run)
                else:
                    retired = self._retire_delivery_not_written(
                        conn, session_id, str(delivery["id"]), reason="terminal_run_before_native_write",
                    )
                if retired:
                    state = "retired"
        if retired:
            from core.inbox_events import bus

            bus.publish("queue.updated", {"session_id": session_id})
        return {"changed": retired, "state": state}

    async def recover_persisted_agent_run_queue(
        self,
        session_id: Optional[str] = None,
    ) -> list[str]:
        """Resume durable Workbench Agent Run queues after their owner vanished.

        The Delivery relation is the durable owner. A restart may resume its
        exact FIFO head only while the linked Agent Run remains nonterminal.
        """

        if self._build_context is None:
            return []
        with self._sqlite_engine().connect() as conn:
            session_ids = delivery_store.queued_session_ids_without_live_turns(
                conn,
                session_id,
            )
        recovered: list[str] = []
        for queued_session_id in session_ids:
            lock = self._queue_recovery_locks.setdefault(queued_session_id, asyncio.Lock())
            async with lock:
                with self._sqlite_engine().connect() as conn:
                    head = delivery_store.claimable_fifo_head(conn, queued_session_id)
                    if head is None:
                        continue
                    head_payload = delivery_store.delivery_payload(head)
                    provenance = delivery_store.scheduled_delivery_provenance(head_payload)
                    spec = (
                        provenance.get("platform_specific")
                        if isinstance(provenance, dict)
                        else None
                    )
                    run_ids = delivery_store.agent_run_ids_for_delivery(conn, head)
                    run_id = run_ids[0] if run_ids else None
                    if (
                        not isinstance(spec, dict)
                        or spec.get("task_trigger_kind") != "agent_run"
                        or not run_id
                    ):
                        continue
                    run_row = conn.execute(
                        select(agent_runs.c.status, agent_runs.c.cancel_requested)
                        .where(agent_runs.c.id == run_id)
                    ).mappings().first()
                if (
                    run_row is None
                    or bool(run_row["cancel_requested"])
                    or normalize_run_status(run_row["status"]) not in {"queued", "running"}
                ):
                    continue
                if await self.drain_delivery_queue(queued_session_id):
                    recovered.append(queued_session_id)
        return recovered

    def _live_turn(self, session_id: str) -> Turn | None:
        entry = self.in_flight.get(session_id)
        return entry if entry is not None and not entry.task.done() else None

    def _repair_ownerless_running_projection(self, session_id: str, *, observed_running: bool = False) -> bool:
        """Clear a legacy running projection only after an exact owner recheck.

        Runs on the controller loop, so no loop-side section that writes the running
        projection before it creates the owner (an agent-initiated Turn's ``on_running``,
        then ``register_agent_initiated_turn``) can interleave with the recheck. It
        therefore never WAITS for SQLite's writer, which another process may hold for
        the whole busy timeout (#2706): a busy writer skips the repair, and the next
        turn-state read retries it.
        """

        engine = self._sqlite_engine()
        if not callable(getattr(engine, "connect", None)):
            return False
        if not observed_running:
            # Stop has no turn-state read to reuse.
            with engine.connect() as conn:
                if not self._has_durable_schema(conn) or not self._projected_running(conn, session_id):
                    return False
        if self._live_turn(session_id) is not None:
            return False
        with engine.begin() as conn:
            if not _try_reserve_write_lock(conn):
                return False
            if delivery_store.active_turn(conn, session_id) is not None:
                return False
            repaired = conn.execute(
                update(agent_sessions)
                .where(agent_sessions.c.id == session_id)
                .where(agent_sessions.c.agent_status == "running")
                .values(agent_status="idle")
            )
            changed = bool(repaired.rowcount)
        if changed:
            from core.inbox_events import bus

            bus.publish(
                "session.status",
                {"session_id": session_id, "agent_status": "idle"},
            )
        return changed

    @staticmethod
    def _projected_running(conn: Connection, session_id: str) -> bool:
        return conn.execute(
            select(agent_sessions.c.agent_status).where(agent_sessions.c.id == session_id)
        ).scalar_one_or_none() == "running"

    def _restored_turn_owner(self, conn: Connection, turn: dict[str, Any]) -> dict[str, Any]:
        turn_id = str(turn["id"])
        initial = delivery_store.delivery_for_turn(conn, turn_id)
        record: dict[str, Any] = {}
        if initial is not None:
            record = delivery_store.delivery_payload(initial)
            if initial.get("message_id"):
                message = messages_service.get_message(
                    conn, str(initial["message_id"]), session_id=turn["session_id"]
                )
                if message is not None:
                    record = message
        provenance = delivery_store.scheduled_delivery_provenance(record)
        spec = provenance["platform_specific"] if provenance else {}
        run_ids = sorted(self._agent_run_ids_from_spec(spec))
        for run_id in delivery_store.accepted_agent_run_ids_for_turn(conn, turn_id):
            if run_id not in run_ids:
                run_ids.append(run_id)
        native_message_id = str(record.get("native_message_id") or "")
        if native_message_id.startswith("agent_run:"):
            native_run_id = native_message_id.removeprefix("agent_run:")
            if native_run_id and native_run_id not in run_ids:
                run_ids.insert(0, native_run_id)
        owner_run_id = str(spec.get("task_execution_id") or "").strip()
        return {
            "source": str(
                spec.get("task_trigger_kind") or spec.get("turn_source") or ("scheduled" if provenance else "human")
            ),
            "acquired_at": turn.get("started_at") or turn.get("created_at"),
            "run_id": owner_run_id or (run_ids[0] if run_ids else None),
            "run_ids": run_ids,
            "runtime_key": str(turn.get("runtime_key") or "").strip() or None,
            "native_turn_started": turn["state"] == "active",
            "backend_alive": None,
        }

    def _read_turn_state(self, session_id: str, live: bool) -> _TurnStateRead:
        """Read SQLite only; never access loop-owned Turns, probes or registries here."""
        read = _TurnStateRead()
        try:
            with self._sqlite_engine().connect() as conn:
                read.pending_input_count = delivery_store.count_queued(conn, session_id)
                if self._has_durable_schema(conn):
                    read.durable_turn = delivery_store.active_turn(conn, session_id)
                    if not live:
                        if read.durable_turn is None:
                            read.projected_running = self._projected_running(conn, session_id)
                        else:
                            read.restored_owner = self._restored_turn_owner(conn, read.durable_turn)
                read.harness_activities = derive_session_harness_activities(conn, session_id)
        except Exception:
            logger.debug("turn_state: incomplete durable projection", exc_info=True)
        return read

    def turn_state(self, session_id: str) -> dict:
        """Compose orthogonal foreground, inbox, Activity, and connection facts."""
        read = self._read_turn_state(session_id, self._live_turn(session_id) is not None)
        return self._compose_turn_state(session_id, read)

    async def turn_state_async(self, session_id: str) -> dict:
        live = self._live_turn(session_id) is not None
        read = await asyncio.to_thread(self._read_turn_state, session_id, live)
        if live and self._live_turn(session_id) is None:
            # The owner finished while reading. Refresh the durable fallback we
            # skipped, rather than resurrecting a stale Turn or losing its successor.
            read = await asyncio.to_thread(self._read_turn_state, session_id, False)
        return self._compose_turn_state(session_id, read)

    def _compose_turn_state(self, session_id: str, read: _TurnStateRead) -> dict:
        # Sample all loop-owned facts together *after* the last await. A Turn
        # registered during the read always wins over the durable projection.
        entry = self._live_turn(session_id)
        durable_turn = read.durable_turn
        active = entry is not None or durable_turn is not None
        native_turn_started = False
        native_turn_id: str | None = None
        active_turn_id: str | None = None
        backend = ""
        backend_alive: Optional[bool] = None
        owner: dict[str, Any] | None = None
        if entry is not None:
            payload = getattr(entry.context, "platform_specific", None) or {}
            active_turn_id = str(payload.get("turn_token") or "").strip() or None
            target = payload.get("agent_session_target")
            if isinstance(target, dict):
                backend = str(target.get("agent_backend") or "").strip()
            service = getattr(self.controller, "agent_service", None) if self.controller is not None else None
            started = getattr(service, "runtime_turn_started", None)
            if callable(started):
                native_turn_started = started(entry.context) is True
            probe = getattr(self.controller, "backend_alive", None) if self.controller is not None else None
            if native_turn_started and callable(probe):
                try:
                    backend_alive = probe(entry.context)
                except Exception:
                    logger.debug("turn_state: backend liveness probe failed", exc_info=True)
            owner_run_ids = sorted(self._agent_run_ids_from_spec(payload))
            owner_run_id = str(payload.get("task_execution_id") or "").strip()
            if owner_run_id and owner_run_id not in owner_run_ids:
                owner_run_ids.insert(0, owner_run_id)
            if not owner_run_id and owner_run_ids:
                owner_run_id = owner_run_ids[0]
            owner = {
                "source": str(
                    payload.get("task_trigger_kind")
                    or payload.get("turn_source")
                    or ("agent_run" if payload.get("accepted_agent_run_ids") else "human")
                ),
                "acquired_at": entry.started_at or None,
                "run_id": owner_run_id or None,
                "run_ids": owner_run_ids,
                "runtime_key": str(payload.get("agent_runtime_turn_key") or "").strip() or None,
                "native_turn_started": native_turn_started,
                "backend_alive": backend_alive,
            }
        elif durable_turn is not None:
            active_turn_id = str(durable_turn["id"])
            native_turn_started = durable_turn["state"] == "active"
            backend = str(durable_turn.get("backend") or "").strip()
            owner = read.restored_owner
        if durable_turn is not None and str(durable_turn["id"]) == str(active_turn_id or ""):
            native_turn_id = str(durable_turn.get("native_turn_id") or "").strip() or None
        activity_state: dict[str, Any] = {
            "background_activities": [],
            "pending_activity_output_count": 0,
            "connection": "unknown",
        }
        service = getattr(self.controller, "agent_service", None) if self.controller is not None else None
        registry = getattr(service, "activities", None)
        project = getattr(registry, "session_state", None)
        if callable(project):
            try:
                activity_state = project(session_id)
            except Exception:
                logger.debug("turn_state: failed to project Activity state", exc_info=True)
        # Unified background-work banner: process-local backend activities from the
        # registry, then live-derived harness items from the durable store. The
        # registry is never mutated — harness items are appended only to this
        # projection so the banner survives restarts correct-by-construction.
        background_activities = [
            _as_backend_activity_item(item)
            for item in activity_state.get("background_activities", [])
            if isinstance(item, dict)
        ]
        background_activities.extend(read.harness_activities)
        result = {
            "ok": True,
            "session_id": session_id,
            "in_flight": active,
            "native_turn_started": native_turn_started,
            "foreground": "running" if active else "idle",
            "pending_input_count": read.pending_input_count,
            "background_activities": background_activities,
            "pending_activity_output_count": activity_state.get(
                "pending_activity_output_count",
                0,
            ),
            "connection": activity_state.get("connection", "unknown"),
            "recovered_agent_status": (
                not active
                and read.projected_running
                and self._repair_ownerless_running_projection(session_id, observed_running=True)
            ),
        }
        if backend:
            result["backend"] = backend
        if entry is None and durable_turn and (since := delivery_store.leftover_since(durable_turn)):
            result["leftover_since"] = since
        if native_turn_id:
            result["native_turn_id"] = native_turn_id
        if owner is not None:
            result["owner"] = owner
        if active and active_turn_id:
            from core.model_hub_progress import recovery_snapshot

            recovery = recovery_snapshot(self.controller, active_turn_id)
            if recovery:
                result["model_recovery"] = recovery
        return result

    def native_turn_id_for_initial_message(
        self,
        session_id: str,
        message_id: str,
    ) -> str | None:
        """Return the persisted native turn id for one turn's initial message."""

        normalized_session_id = str(session_id or "").strip()
        normalized_message_id = str(message_id or "").strip()
        if not normalized_session_id or not normalized_message_id:
            return None
        try:
            with self._sqlite_engine().connect() as conn:
                row = conn.execute(
                    select(session_turn_rows.c.native_turn_id)
                    .select_from(
                        session_turn_rows.join(
                            delivery_rows,
                            session_turn_rows.c.initial_delivery_id == delivery_rows.c.id,
                        )
                    )
                    .where(session_turn_rows.c.session_id == normalized_session_id)
                    .where(delivery_rows.c.message_id == normalized_message_id)
                    .order_by(
                        session_turn_rows.c.created_at.desc(),
                        session_turn_rows.c.id.desc(),
                    )
                    .limit(1)
                ).mappings().first()
        except Exception:
            logger.debug(
                "Failed to read native turn id for initial message %s",
                normalized_message_id,
                exc_info=True,
            )
            return None
        return str((row or {}).get("native_turn_id") or "").strip() or None

    MANAGED_RESTART_GRACE = 30.0
    MANAGED_RESTART_PROOF_TIMEOUT = 2.0
    MANAGED_RESTART_HANDOFF_LEASE = 10.0
    DESKTOP_UPDATE_HANDOFF_LIMIT = 15 * 60.0

    async def prepare_managed_restart(self, token: str, *, desktop_holder: str | None = None) -> bool:
        """Fence execution only; keep the listeners and durable input admission online."""
        if self._shutting_down or getattr(self.controller, "shutdown_requested", False) is True:
            return False
        current = self._managed_restart
        if current is not None:
            if token != current.token or current.desktop_holder != desktop_holder or current.task is None:
                return False
            drained = await asyncio.shield(current.task)
            return drained and (desktop_holder is None or self.renew_desktop_update_handoff(token, desktop_holder))
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.MANAGED_RESTART_GRACE
        old_admissions = tuple(self._inflight_admissions.values())
        self._managed_restart = current = _ManagedRestart(token)
        if desktop_holder is not None:
            current.renew_until = loop.time() + self.DESKTOP_UPDATE_HANDOFF_LIMIT
            current.desktop_holder = desktop_holder
        self._managed_restart_epoch += 1
        task = current.task = asyncio.create_task(self._drain_for_managed_restart(deadline, old_admissions, current))

        self._arm_managed_restart_expiry(
            current, deadline + self.MANAGED_RESTART_PROOF_TIMEOUT + self.MANAGED_RESTART_HANDOFF_LEASE,
        )
        try:
            drained = await asyncio.shield(task)
            # Completing grace does not prove that the admitting lease still
            # exists: a concurrent withdrawal can win before we acknowledge.
            return drained and (desktop_holder is None or self.renew_desktop_update_handoff(token, desktop_holder))
        except Exception:
            await self.abort_managed_restart(token, desktop_holder=current.desktop_holder)
            raise

    def _arm_managed_restart_expiry(self, handoff: _ManagedRestart, expires_at: float) -> None:
        loop = asyncio.get_running_loop()
        if self._managed_restart_expiry is not None:
            self._managed_restart_expiry.cancel()
        handoff.expires_at = expires_at

        async def expire() -> None:
            if self._managed_restart is handoff:
                if loop.time() >= handoff.expires_at:
                    await self.abort_managed_restart(handoff.token, desktop_holder=handoff.desktop_holder)
                else:
                    self._arm_managed_restart_expiry(handoff, handoff.expires_at)

        self._managed_restart_expiry = loop.call_at(expires_at, lambda: asyncio.create_task(expire()))

    def renew_desktop_update_handoff(self, token: str, holder: str, next_holder: str | None = None) -> bool:
        """Extend only the exact, confirmed fence; a late worker cannot recreate it."""
        handoff = self._managed_restart
        now = asyncio.get_running_loop().time()
        if (handoff is None or handoff.token != token or handoff.desktop_holder != holder or handoff.renew_until is None
                or not handoff.task or not handoff.task.done() or handoff.task.cancelled()
                or handoff.task.exception() is not None or not handoff.task.result()
                or now >= min(handoff.expires_at, handoff.renew_until)):
            return False
        self._arm_managed_restart_expiry(
            handoff, min(now + self.MANAGED_RESTART_HANDOFF_LEASE, handoff.renew_until),
        )
        if next_holder is not None:
            handoff.desktop_holder = next_holder
        return True

    async def abort_desktop_update_handoff(self, token: str, holder: str) -> bool:
        handoff = self._managed_restart
        if handoff is None or handoff.desktop_holder != holder:
            return False
        return await self.abort_managed_restart(token, desktop_holder=holder)

    async def abort_managed_restart(self, token: str, *, desktop_holder: str | None = None) -> bool:
        current = self._managed_restart
        if (current is None or current.token != token or current.desktop_holder != desktop_holder
                or current.released.is_set()):
            return False
        current.released.set()
        if self._managed_restart_expiry is not None:
            self._managed_restart_expiry.cancel()
            self._managed_restart_expiry = None
        self._managed_restart = None
        self._schedule_delivery_recovery_recheck(delay=0)
        for _, wake in self._restart_recovery_wakes.values():
            wake.set()
        return True

    def _managed_restart_busy(self) -> bool:
        # A durable owner can be waiting for transport with no runner. Only
        # executable work can finish during grace. Adapters can also own a
        # live native task without a SessionTurnManager projection (restored polls).
        service = getattr(self.controller, "agent_service", None)
        for adapter in getattr(service, "agents", {}).values():
            probe = getattr(type(adapter), "runtime_has_active_turns", None)
            if callable(probe) and probe(adapter):
                return True
        return False

    async def _drain_for_managed_restart(
        self, deadline: float, old_admissions: tuple[_InFlightAdmission, ...], handoff: _ManagedRestart,
    ) -> bool:
        loop = asyncio.get_running_loop()
        while not handoff.released.is_set():
            local_busy = bool(any(not run.task.done() for run in self.in_flight.values())
                              or self._dispatching_starts or self._dispatching_steers
                              or self._managed_resume_claims
                              or self._inflight_terminals or self._pending_terminals
                              or any(not entry.done.is_set() for entry in old_admissions))
            if not local_busy and not self._managed_restart_busy():
                break
            remaining = deadline - loop.time()
            if remaining <= 0:
                break
            try:
                await asyncio.wait_for(handoff.released.wait(), min(0.2, remaining))
            except asyncio.TimeoutError:
                pass
        if handoff.released.is_set() or getattr(self.controller, "shutdown_requested", False) is True:
            return False
        # Only a delegated dispatch writer needs positive settlement before the
        # supervisor can stop. Native work keeps the ordinary shutdown path.
        if self._managed_resume_claims:
            deadline = loop.time() + self.MANAGED_RESTART_PROOF_TIMEOUT
            done, outstanding = await asyncio.wait(self._managed_resume_claims, timeout=max(0.0, deadline - loop.time()))
            if outstanding or loop.time() >= deadline or not all(claim.result() for claim in done):
                return False
        return not handoff.released.is_set() and not handoff.resume_claim_failed

    async def release_for_service_shutdown(self) -> int:
        """Settle accepted Run owners and early Stops without draining replacement work.

        A Vibey Turn nobody asked to stop is left as it is, Runs included: startup
        recovery continues it from its committed transcript and its Runs settle
        from the continued work (``docs/plans/vibey-restart-auto-resume.md``).
        """

        self._shutting_down = True
        waiting = [note.task for note in self._early_stops.values() if note.task and not note.task.done()]
        waiting.extend(self._owner_observers.values())
        waiting.extend(self._owner_notices)
        for task in waiting:
            task.cancel()
        # Don't abandon a signal already sent. Give its recorder one final
        # non-waiting BEGIN, never start a pending interrupt or steer here.
        waiting.extend(task for (kind, _), task in self._control_writers.items() if kind == "receipt")
        if waiting:
            await asyncio.gather(*waiting, return_exceptions=True)
        # Keep accepted control visible to pending terminal writers while
        # flushing. Only their retry tasks, not the Stop waiter, own this drain.
        try:
            return await self._flush_service_shutdown()
        finally:
            self._early_stops.clear()
            self._early_stop_waits.clear()
            self._unknown_interrupts.clear()
            self._unwritten_acceptances.clear()
            self._handed_unrecorded.clear()

    async def _flush_service_shutdown(self) -> int:
        if not self._durable_schema_available():
            return 0
        await self._join_all_delivery_admissions(fence_shutdown=True)
        await self._join_all_pending_native_starts()

        def live_owners() -> dict[str, dict[str, Any]]:
            with self._sqlite_engine().connect() as conn:
                rows = conn.execute(
                    text(
                        "SELECT session_turns.id AS turn_id, session_turns.session_id, "
                        "session_turns.backend, session_turns.control_mode, agent_runs.cancel_requested"
                        + _LIVE_ACCEPTED_OWNERS
                        + " AND session_turns.state IN :owners"
                    ).bindparams(bindparam("owners", delivery_store.TURN_OWNER_STATES, expanding=True))
                ).mappings()
                owners: dict[str, dict[str, Any]] = {}
                for row in rows:
                    turn_id = str(row["turn_id"])
                    owner = owners.setdefault(
                        turn_id,
                        {
                            "turn_id": turn_id,
                            "session_id": str(row["session_id"]),
                            "backend": str(row["backend"] or ""),
                            "control_mode": row["control_mode"],
                            "cancel_requested": False,
                        },
                    )
                    owner["cancel_requested"] = bool(
                        owner["cancel_requested"] or row["cancel_requested"]
                    )
                # A direct Web/IM Turn has no Run. Only accepted Stops survive
                # cancellation of the recorder; never infer one from a signal.
                for turn_id, note in self._early_stops.items():
                    if turn_id in owners:
                        continue
                    turn = delivery_store.get_turn(conn, turn_id)
                    if not turn or turn["state"] not in delivery_store.TURN_OWNER_STATES or not note.matches(turn):
                        continue
                    projected = self.in_flight.get(turn["session_id"])
                    if not projected or projected.logical_turn_id != turn_id or projected.task.done():
                        continue
                    if (projected.context.platform_specific or {}).get("delivery_start_attempt_id") != note.start_attempt:
                        continue
                    owners[turn_id] = {
                        "turn_id": turn_id,
                        "session_id": turn["session_id"],
                        "backend": turn["backend"],
                        "control_mode": turn["control_mode"],
                        "cancel_requested": True,
                        "stop_attempt": note.start_attempt,
                    }
                return owners

        pending_tasks: list[asyncio.Task[Any]] = []
        for pending in list(self._pending_terminals.values()):
            pending.resume_successors = False
            projected = self.in_flight.get(pending.session_id)
            if projected is not None and projected.logical_turn_id == pending.turn_id:
                projected.cancel_defers_queue_resume = True
            pending_tasks.append(self._ensure_terminal_completion(pending))
        inflight_waiters: list[asyncio.Task[Any]] = []
        current_task = asyncio.current_task()
        for entry in list(getattr(self, "_inflight_terminals", {}).values()):
            entry.resume_successors = False
            if entry.session_id:
                projected = self.in_flight.get(entry.session_id)
                if projected is not None and projected.logical_turn_id == entry.turn_id:
                    projected.cancel_defers_queue_resume = True
            if not entry.done.is_set() and entry.task is not current_task:
                inflight_waiters.append(asyncio.create_task(entry.done.wait()))
        native_tasks = [
            task
            for task in list(getattr(self, "_native_terminal_tasks", ()))
            if not task.done() and task is not current_task
        ]
        shutdown_waiters = [*pending_tasks, *inflight_waiters, *native_tasks]
        if shutdown_waiters:
            # Each write retry is bounded; do not cancel its evidence owner if
            # shutdown's flush window expires. The runners below still join it.
            await asyncio.wait(shutdown_waiters, timeout=self.TERMINAL_WRITE_RETRY_SECONDS)
            for waiter in inflight_waiters:
                if not waiter.done():
                    waiter.cancel()
        owners = live_owners()
        done_tasks: list[asyncio.Task] = []
        for owner in owners.values():
            projected = self.in_flight.get(str(owner["session_id"]))
            if (
                projected is not None
                and projected.logical_turn_id == owner["turn_id"]
                and projected.task.done()
            ):
                done_tasks.append(projected.task)
        if done_tasks:
            await asyncio.gather(*done_tasks, return_exceptions=True)

        owners = live_owners()
        tasks_to_cancel: list[asyncio.Task] = []
        released_sessions: set[str] = set()
        for owner in owners.values():
            session_id = str(owner["session_id"])
            turn_id = str(owner["turn_id"])
            projected = self.in_flight.get(session_id)
            if projected is None or projected.logical_turn_id != turn_id:
                continue
            user_stopped = bool(
                owner["control_mode"] == "stop_only"
                or owner["cancel_requested"]
                or projected.cancel_settled_by == SETTLED_BY_STOPPED
            )
            if not user_stopped and owner["backend"] == "vibey":
                continue
            if not user_stopped and owner["backend"] in delivery_store.NATIVE_RESTART_BACKENDS and self.preserve_native_cut(turn_id):
                continue  # Startup owns this accepted Turn, including its Runs.
            if (not user_stopped and owner["backend"] in ("codex", "claude")
                    and await asyncio.to_thread(self._native_final, turn_id, shutdown=True)):
                continue  # Preserve the accepted Turn and its Runs for startup delivery.
            settled_by = SETTLED_BY_STOPPED if user_stopped else SETTLED_BY_RESTARTED
            try:
                terminal = await self._terminalize_durable_turn_async(
                    turn_id,
                    "canceled" if user_stopped else "failed",
                    settled_by=settled_by,
                    evidence_kind=(
                        "service_shutdown_after_user_stop"
                        if user_stopped
                        else "service_shutdown"
                    ),
                    evidence={"reason": "scheduled_service_shutdown"},
                    expected_start_attempt_id=owner.get("stop_attempt"),
                    resume_successors=False,
                )
            except OperationalError as exc:
                if "stop_attempt" not in owner or not _is_sqlite_busy(exc):
                    raise
                # Direct Stops follow the Run owners. Don't spend another
                # writer timeout per Session when the database stays busy.
                logger.warning("SQLite still busy at shutdown; could not record Stop for Turn=%s", turn_id)
                break
            if terminal.get("changed"):
                released_sessions.add(session_id)
            elif "stop_attempt" in owner:
                continue
            projected.cancel_defers_queue_resume = True
            if not projected.task.done():
                projected.cancel_settled_by = settled_by
                projected.task.cancel()
                tasks_to_cancel.append(projected.task)

        if tasks_to_cancel:
            await asyncio.gather(*tasks_to_cancel, return_exceptions=True)
        return len(released_sessions)

    async def release_for_backend_refresh(
        self,
        *,
        backend: str,
        base_session_ids: set[str],
        settled_by: str = SETTLED_BY_BACKEND_REFRESH,
    ) -> int:
        """Release active Workbench turns whose backend runtime is being refreshed.

        ``settled_by`` names why: a runtime refresh, the user disabling the
        backend (``SETTLED_BY_BACKEND_DISABLED``), which also chooses the notice,
        or the user ending the runtime (``SETTLED_BY_STOPPED``), which needs none.

        A backend refresh is a terminal runtime event: Codex/OpenCode/Claude cached
        process state can disappear underneath a Workbench turn before that turn's
        normal result path emits ``turn.end``. The manager owns the Workbench gate,
        so it must explicitly retire matching in-flight turns before the backend
        adapter clears its private registry. Otherwise Stop keeps targeting a turn
        id that no longer exists in the backend.
        """
        if not backend or not base_session_ids:
            return 0
        for pending_sid in list(base_session_ids):
            await self._join_session_delivery_admission(pending_sid)
            await self._join_session_native_start(pending_sid)
        delivered_turns = {
            pending.turn_id for pending in self._pending_terminals.values()
            if pending.session_id in base_session_ids
        }
        inflight_refresh_turns = {
            entry.turn_id
            for entry in getattr(self, "_inflight_terminals", {}).values()
            if not entry.done.is_set()
            and (entry.session_id in base_session_ids or entry.session_id is None)
        }
        released_sessions: set[str] = set()
        legacy_projection_sessions: set[str] = set()
        tasks_to_settle: list[asyncio.Task] = []
        restored_owners: list[dict[str, Any]] = []
        # Harness Runs report their own interruption; a conversation turn has
        # nothing else to tell the user why it stopped.
        interrupted_turns: list[tuple[str, Turn]] = []
        if self._durable_schema_available():
            with self._sqlite_engine().connect() as conn:
                # Refresh owns exactly the generation that existed when draining
                # began. Cancelling one of these Turns may activate a replacement;
                # that successor belongs to the post-refresh generation and must
                # remain deferred until the backend reopens.
                restored_owners = delivery_store.live_turns_for_backend_sessions(
                    conn,
                    backend,
                    base_session_ids,
                )
        projected_owners = list(self.in_flight.items())
        for turn_id in delivered_turns | inflight_refresh_turns:
            await self._join_terminal_cleanup(turn_id)
        for session_id, turn in projected_owners:
            if self.in_flight.get(session_id) is not turn:
                continue
            if session_id not in base_session_ids:
                continue
            spec = getattr(turn.context, "platform_specific", None) or {}
            target = spec.get("agent_session_target")
            turn_backend = (
                str(target.get("agent_backend") or "").strip()
                if isinstance(target, dict)
                else ""
            )
            if turn_backend and turn_backend != backend:
                continue
            # Record the cause BEFORE cancelling: this is a runtime refresh, not a
            # user Stop, so a scheduled run this turn owns must not settle as
            # ``canceled`` with the user-stop explanation (Codex P1). ``_run`` reads
            # it off the Turn when it pops it. An outcome already decided, by a
            # Stop in flight or a result already delivered, keeps its own cause
            # and needs no refresh notice.
            refresh_owns_outcome = (
                turn.logical_turn_id not in delivered_turns
                and not self._turn_outcome_decided(turn)
            )
            if refresh_owns_outcome:
                turn.cancel_settled_by = settled_by
            turn.cancel_defers_queue_resume = True
            # The same cause for the Run this Turn's dispatch waits on: a backend
            # whose cancellation cleanup releases the waiter itself would
            # otherwise report it as a Turn that produced no result.
            mark_complete = getattr(self.controller, "mark_turn_complete", None)
            if refresh_owns_outcome and callable(mark_complete) and not turn.task.done():
                mark_complete(turn.context, settled_by=settled_by)
            if turn.task.done():
                self.in_flight.pop(session_id, None)
                from core.inbox_events import bus

                bus.publish(
                    "turn.end",
                    _turn_event_payload(session_id, turn.logical_turn_id),
                )
            else:
                turn.task.cancel()
                tasks_to_settle.append(turn.task)
                if (
                    refresh_owns_outcome
                    and settled_by != SETTLED_BY_STOPPED
                    and not harness_run_identity(turn.context, None)
                ):
                    interrupted_turns.append((session_id, turn))
            if backend in self._draining_backends:
                self._deferred_restart_sessions.setdefault(backend, set()).add(session_id)
            released_sessions.add(session_id)
            if not turn.logical_turn_id:
                legacy_projection_sessions.add(session_id)
        if tasks_to_settle:
            await asyncio.gather(*tasks_to_settle, return_exceptions=True)
        if self.controller is not None:
            for session_id in legacy_projection_sessions:
                await self._set_agent_status_async(session_id, "idle")
            for session_id, turn in interrupted_turns:
                self._notify_backend_refresh(
                    session_id, "", turn.logical_turn_id or "", backend, context=turn.context, settled_by=settled_by
                )
        released_restored: set[str] = set()
        for owner in restored_owners:
            owner_id = str(owner["id"])
            if opencode_owner.waiting(owner):
                if settled_by == SETTLED_BY_BACKEND_DISABLED:
                    result = await self._stop_opencode_owner(owner, disabled=True)
                    if result["ok"]:
                        released_restored.add(str(owner["session_id"]))
                continue
            # A restored owner has no live context, so read what the notice needs
            # before terminalizing retires the deliveries it is derived from, as
            # the service-restart report does.
            owned_by_run = bool(self.accepted_agent_run_ids_for_turn(owner_id))
            origin_message_id = self._turn_origin_native_message_id(owner_id)
            if owner["state"] == "starting":
                # An unresolved start fails on a refresh, but a disable or an
                # End is the user's own cancellation, whatever stage the start
                # reached.
                terminal = await self._terminalize_durable_turn_async(
                    owner_id,
                    "canceled" if settled_by in (SETTLED_BY_BACKEND_DISABLED, SETTLED_BY_STOPPED) else "failed",
                    settled_by=settled_by,
                    evidence_kind="backend_refresh_start_failed",
                    evidence={
                        "backend": backend,
                        "reason": "forced_refresh_during_unresolved_start",
                    },
                    abandon_unaccepted_start=True,
                )
                if terminal.get("changed"):
                    logger.error(
                        "Forced %s refresh failed unresolved durable Turn=%s",
                        backend,
                        owner_id,
                    )
            else:
                terminal = await self._terminalize_durable_turn_async(
                    owner_id,
                    "canceled",
                    settled_by=settled_by,
                    evidence_kind="backend_refresh",
                )
            if terminal.get("changed"):
                released_restored.add(str(owner["session_id"]))
                # Starting or active, the refresh retired this conversation's
                # input. The user's own stop needs no explanation.
                if (
                    not owned_by_run
                    and self.controller is not None
                    and settled_by != SETTLED_BY_STOPPED
                    and owner_id not in delivered_turns
                ):
                    self._notify_backend_refresh(
                        str(owner["session_id"]), origin_message_id, owner_id, backend, settled_by=settled_by
                    )
        for session_id in released_restored:
            if backend in self._draining_backends:
                self._deferred_restart_sessions.setdefault(backend, set()).add(session_id)
        released_sessions.update(released_restored)
        released = len(released_sessions)
        if released:
            logger.info(
                "Released %d active Workbench turn(s) for %s runtime refresh",
                released,
                backend,
            )
        return released

    def _turn_outcome_decided(self, turn: Turn) -> bool:
        """Whether a Stop or a delivered result already decided this live Turn.

        The runner can still be finishing cleanup after its result released the
        waiter, so the canceller's own cause is not the only record to consult.
        """

        if turn.cancel_settled_by is not None:
            return True
        get_sink = getattr(self.controller, "get_turn_sink", None)
        if callable(get_sink):
            sink = get_sink(resolve_turn_sink_key(self.controller, turn.context))
            if isinstance(sink, dict) and sink.get("settled_by"):
                return True
        if turn.logical_turn_id and self._durable_schema_available():
            with self._sqlite_engine().connect() as conn:
                row = delivery_store.get_turn(conn, turn.logical_turn_id)
            if row is not None and row.get("state") == "terminal":
                return True
        return False

    def _notify_backend_refresh(
        self,
        session_id: str,
        origin_native_message_id: str,
        turn_id: str,
        backend: str,
        *,
        context: "MessageContext | None" = None,
        settled_by: str = SETTLED_BY_BACKEND_REFRESH,
    ) -> None:
        # Off the teardown's path: a slow platform send must not hold the
        # runtime refresh that is waiting on this release. A send that fails is
        # held and retried like a service-restart report.
        message_key = (
            "turn.interrupted.backendDisabled"
            if settled_by == SETTLED_BY_BACKEND_DISABLED
            else "turn.interrupted.backendRefresh"
        )
        notice_name = None
        if settled_by == SETTLED_BY_BACKEND_DISABLED:
            from storage.configured_assistants import configured_id, interruption_name

            if configured_id(backend):
                with self._sqlite_engine().connect() as conn:
                    removed, notice_name = interruption_name(conn, backend)
                if removed:
                    message_key = "turn.interrupted.backendRemoved"
                    if notice_name is None:
                        notice_name = i18n_t("common.removedAssistant", self._controller_language())
        asyncio.create_task(
            self._report_interrupted_turn(
                session_id,
                origin_native_message_id,
                turn_id,
                backend,
                message_key=message_key,
                notice_name=notice_name,
                context=context,
            ),
            name=f"backend-refresh-notice:{session_id}",
        )

    def fail_restored_backend_turn(
        self,
        turn_id: str,
        *,
        backend: str,
        reason: str,
    ) -> bool:
        """Terminal-fail an exact durable owner whose backend restore cannot register."""

        terminal = self._terminalize_durable_turn(
            turn_id,
            "failed",
            settled_by=SETTLED_BY_BACKEND_REFRESH,
            evidence_kind="backend_restore_failed",
            evidence={"backend": backend, "reason": reason},
            abandon_unaccepted_start=True,
        )
        if terminal.get("changed"):
            logger.error(
                "Failed restored %s Turn=%s after backend registration error",
                backend,
                turn_id,
            )
        return bool(terminal.get("changed"))

    async def read_turn_status_async(
        self,
        logical_turn_id: str,
    ) -> tuple[str, str | None] | None:
        """Read durable state and native start outcome off-loop, excluding the restart placeholder."""

        if not logical_turn_id:
            return None

        def _query() -> tuple[str, str | None] | None:
            if not self._durable_schema_available():
                return None
            with self._sqlite_engine().connect() as conn:
                turn = delivery_store.get_turn(conn, logical_turn_id)
            if turn is None:
                return None
            outcome = turn.get("start_receipt_outcome")
            # The startup sweep marks a deferred poll unknown even when no
            # native receipt arrived. Only that exact placeholder is empty.
            if outcome == "unknown" and delivery_store._start_receipt(turn) == {
                "reason": "restart_without_native_evidence"
            }:
                outcome = None
            return str(turn.get("state") or ""), outcome

        return await asyncio.to_thread(_query)

    async def fail_restored_backend_turn_async(
        self,
        turn_id: str,
        *,
        backend: str,
        reason: str,
        notify_interrupted: bool = False,
        resume_successors: bool = True,
    ) -> bool:
        """Nonblocking terminal-fail for an exact durable owner whose backend restore failed."""

        if not turn_id:
            return False
        session_id = ""
        owning_run_ids: list[str] = []
        origin_message_id = ""
        pending = self._pending_terminals.get(turn_id)
        if pending is None:
            def _read_observed() -> tuple[dict[str, Any] | None, list[str], str]:
                if not self._durable_schema_available():
                    return None, [], ""
                with self._sqlite_engine().connect() as conn:
                    turn = delivery_store.get_turn(conn, turn_id)
                if turn is None or turn["state"] == "terminal":
                    return turn, [], ""
                runs = self.accepted_agent_run_ids_for_turn(turn_id) if notify_interrupted else []
                origin = self._turn_origin_native_message_id(turn_id) if notify_interrupted else ""
                return turn, runs, origin

            observed_turn, owning_run_ids, origin_message_id = await asyncio.to_thread(_read_observed)
            if observed_turn is None or observed_turn["state"] == "terminal":
                return False
            session_id = str(observed_turn.get("session_id") or "")
            pending = self._pending_terminals.setdefault(
                turn_id,
                _PendingDurableTerminal(
                    session_id=session_id,
                    turn_id=turn_id,
                    outcome="failed",
                    settled_by=SETTLED_BY_BACKEND_REFRESH,
                    evidence_kind="backend_restore_failed",
                    evidence={"backend": backend, "reason": reason},
                    abandon_unaccepted_start=True,
                    is_delivered_outcome=False,
                    resume_successors=resume_successors,
                ),
            )
        else:
            session_id = pending.session_id
            pending.resume_successors = pending.resume_successors and resume_successors
        result = await self._join_terminal_cleanup(turn_id)
        if self._pending_terminals.get(turn_id) is pending:
            raise RuntimeError(f"durable terminal completion is unresolved: {turn_id}")
        if result.get("changed"):
            logger.error(
                "Failed restored %s Turn=%s after backend registration error",
                backend,
                turn_id,
            )
            if notify_interrupted and session_id and not owning_run_ids:
                await self._report_interrupted_turn(session_id, origin_message_id, turn_id, backend)
            return True
        return False

    async def has_quota_wait(self, session_id: str) -> bool:
        def check() -> bool:
            with self._sqlite_engine().connect() as conn:
                return quota.pending(conn, session_id) is not None

        return await self._run_off_loop(check)

    async def hold_queue_during_end(
        self, session_id: str, end: Callable[[], Awaitable[dict]], *, active: bool, row: tuple[str | None, ...] = (),
    ) -> dict:
        """Share one admission fence, even if a second press now sees an idle runtime.

        The answer has a deadline, the End does not: adapters settle their own
        marks on their own timeouts, but none of them expects a canceled Stop.
        """
        hold = self._end_queue_holders.get(session_id)
        loop = asyncio.get_running_loop()
        if hold is None:
            # Reset/restore owns its own wake. A plain idle Disconnect needs no fence.
            if not active or session_id in self._resetting_conversations or session_id in self._conversation_reset_receipts:
                return await end()
            hold = self._end_queue_holders[session_id] = _EndQueueHold()
            hold.expiry = loop.call_later(self.END_QUEUE_LIMIT_SECONDS, self._release_end_hold, session_id, hold)
            self._resetting_conversations.add(session_id)

        async def held() -> dict:
            try:
                if hold.released.is_set():
                    return {"ok": False, "error": "stop_failed"}
                return await end()
            finally:
                hold.tasks.discard(asyncio.current_task())
                if not hold.tasks:
                    self._release_end_hold(session_id, hold)
                    if hold.resumed is not None:
                        await hold.resumed

        # A double click joins this row's End. Once that has answered "failed", the next
        # press runs its own: it cannot interrupt again, but it frees the runtime.
        task = hold.rows.get(row)
        if task is None or task.done():
            task = hold.rows[row] = asyncio.create_task(held())
            hold.tasks.add(task)
            self._end_tasks.add(task)
            task.add_done_callback(self._end_tasks.discard)
            task.add_done_callback(lambda t: None if t.cancelled() else t.exception())
        done, _ = await asyncio.wait({task}, timeout=self.END_ANSWER_SECONDS)
        if done:
            return task.result()
        if hold.rows.get(row) is task:
            del hold.rows[row]
        return {"ok": False, "error": "stop_failed"}

    def end_lost_its_hold(self, session_id: str) -> bool:
        """After the far limit the next work may run: a late End must not tear down its runtime."""
        hold, task = self._end_queue_holders.get(session_id), asyncio.current_task()
        return task in self._end_tasks and (hold is None or task not in hold.tasks)

    def _release_end_hold(self, session_id: str, hold: _EndQueueHold) -> None:
        if self._end_queue_holders.get(session_id) is not hold:
            return
        if hold.tasks:
            logger.warning("End still running; releasing queue for Session=%s", session_id)
        hold.expiry.cancel()
        del self._end_queue_holders[session_id]
        self._resetting_conversations.remove(session_id)
        hold.released.set()

        async def resume() -> None:
            if self._shutting_down:
                return
            try:
                # A terminal writer may already have observed the closed queue.
                await asyncio.wait_for(self._join_session_terminal(session_id), 2.0)
                if not self._shutting_down:
                    await self._resume_post_terminal(session_id)
            except Exception:
                logger.warning("Could not resume the queue after End for Session=%s", session_id, exc_info=True)

        if not self._shutting_down:
            hold.resumed = asyncio.create_task(resume())
            self._end_tasks.add(hold.resumed)
            hold.resumed.add_done_callback(self._end_tasks.discard)

    async def can_continue_after_stop(self, session_id: str) -> bool:
        """Include accepted Stops that SQLite cannot yet see. Let the caller handle read failures."""
        from core.restart_resume import stop_requested

        def check() -> bool:
            with self._sqlite_engine().connect() as conn:
                wait = quota.pending(conn, session_id)
                if wait and wait["state"] == "queued" and not self._stop_fences_wait(wait):
                    return True
                turn = delivery_store.active_turn(conn, session_id)
                if not turn or not turn["initial_delivery_id"].startswith("~quota_") or stop_requested(conn, turn):
                    return False
                note = self._early_stops.get(turn["id"])
                return not (note and note.matches(turn))

        return await self._run_off_loop(check)

    def _stop_writer_available(self) -> bool:
        # Probe only; the context rolls the reservation back immediately.
        with self._sqlite_engine().connect() as conn:
            return _try_reserve_write_lock(conn)

    def _record_control(
        self, kind: str, owner: str, retry: Callable[[], Awaitable[Any]], *, bounded: bool = False,
    ) -> asyncio.Task:
        """One owned wake per durable control. Never suspend a recovery pass on SQLite."""
        key = kind, owner
        if (task := self._control_writers.get(key)) and not task.done():
            return task

        def finished(done: asyncio.Task) -> None:
            if self._control_writers.get(key) is done:
                self._control_writers.pop(key)
            if not done.cancelled() and (error := done.exception()):
                logger.error("Deferred control failed: %s", key, exc_info=error)

        waiter = self._wait_for_stop_writer(None, accepted=not bounded, retry=retry, receipt=kind == "receipt")
        task = asyncio.create_task(waiter, name=f"{kind}:{owner}")
        self._control_writers[key] = task
        task.add_done_callback(finished)
        return task

    async def _wait_for_stop_writer(
        self, target: _EarlyStop | None, *, accepted: bool,
        retry: Callable[[], Awaitable[Any]] | None = None, receipt: bool = False,
    ) -> Any:
        from storage.db import SQLITE_BUSY_TIMEOUT_MS

        loop = asyncio.get_running_loop()
        deadline = loop.time() + SQLITE_BUSY_TIMEOUT_MS / 1000
        delay = 0.025
        while not self._shutting_down:
            if not accepted and ((target and target.turn_id in self._early_stops) or loop.time() >= deadline):
                # A wake for an already attempted control, or a writer with no
                # definitive receipt, may yield to a fresh press after one busy
                # window. The durable claim remains. Never expire acceptance.
                return {"state": "reconciling", "reason": "stop_error"} if receipt else None
            if retry:
                # Only a miss at BEGIN returns None. Never replay work or a failed commit.
                if (result := await retry()) is not None:
                    return result
            elif await asyncio.to_thread(self._stop_writer_available):
                return
            await asyncio.sleep(delay if accepted else min(delay, max(0, deadline - loop.time())))
            delay = min(0.5, delay * 2)
        if retry:
            if receipt and (result := await retry()) is not None:
                return result
            raise asyncio.CancelledError

    def _forget_early_stop(self, turn_id: str) -> None:
        note = self._early_stops.pop(turn_id, None)
        if note and note.wait_id and self._early_stop_waits.get(note.wait_id) == turn_id:
            self._early_stop_waits.pop(note.wait_id, None)

    async def _probe_stop_writer(self) -> None:
        async def probe() -> None:
            while not await asyncio.to_thread(self._stop_writer_available):
                await asyncio.sleep(0.01)

        await asyncio.wait_for(probe(), 0.15)

    async def _record_early_stop(self, session_id: str, note: _EarlyStop) -> None:
        try:
            delay = 0.25
            while not self._shutting_down:
                await self._wait_for_stop_writer(note, accepted=True)
                if self._shutting_down:
                    return
                result = await self.cancel(session_id, person_stop=True, _pinned=note)
                if result.get("reason") != "quota_wait_not_canceled":
                    break
                # Acceptance already answered the person. Keep this exact cut
                # fenced until retirement succeeds or a later cut replaces it.
                await asyncio.sleep(delay)
                delay = min(30.0, delay * 2)
        except Exception:
            logger.exception("Could not record early Stop for Turn=%s", note.turn_id)
        finally:
            # Keep acceptance through a late native bind/recovery re-drive.
            # Terminal publication drops the note if we finished first.
            if not self._shutting_down:
                try:
                    with self._sqlite_engine().connect() as conn:
                        active = note.matches(delivery_store.active_turn(conn, session_id))
                except Exception:
                    logger.warning("Dropping early Stop after owner read failed for Turn=%s", note.turn_id)
                    active = False
                if not active:
                    self._forget_early_stop(note.turn_id)

    async def _early_person_stop(self, session_id: str) -> _EarlyStop | None:
        # Keep the logical Turn and its wait across every yield, even if the
        # probe succeeds. Only a signal already sent belongs to one attempt.
        with self._sqlite_engine().connect() as conn:
            original = delivery_store.active_turn(conn, session_id)
            if not original:
                return None
            tid = original["id"]
            target = _EarlyStop(tid, original["start_attempt_id"], None, initial_delivery_id=original["initial_delivery_id"],
                                joined=self._interrupt_owned(original))
            # Retry a transient read before yielding. A later wait could already
            # belong to another Turn, so an unread wait is never a wildcard.
            for _ in range(2):
                try:
                    wait = quota.pending(conn, session_id)
                    if wait:  # Includes a claimed wait whose start may still fail.
                        target.wait_cut = quota.latest_cut_turn_id(wait)
                        target.wait_id = wait["id"]
                    break
                except Exception:
                    continue
            else:
                target.wait_unread = True
        if opencode_owner.waiting(original):
            return target
        # Serialize only the probe and signal, never the wait for persistence.
        async with self._stop_locks.setdefault(tid, asyncio.Lock()):
            if note := self._early_stops.get(tid):
                return note if note.task and not note.task.done() else target
            try:
                await self._probe_stop_writer()
            except asyncio.TimeoutError:
                pass
            except Exception:
                return target  # a failed probe isn't evidence of contention
            else:
                return target
            if self.end_lost_its_hold(session_id):
                return target
            with self._sqlite_engine().connect() as conn:
                owner = delivery_store.active_turn(conn, session_id)
            if owner and owner["id"] == tid:
                target.joined = target.joined or self._interrupt_owned(owner)
            if (not owner or owner["id"] != tid or target.joined or tid in self._unwritten_acceptances
                    or owner["control_state"] == "waiting_terminal"):
                return target
            if owner["control_state"] in {"interrupting", "reconciling"} and not self._may_retry_interrupt(owner, target):
                return target
            target.start_attempt = owner["start_attempt_id"]
            turn, context, _ = self._interrupt_target(session_id, tid)
            if context is None or (turn and (turn.finishing or backend_dispatch_attempted(context) is not True)):
                return target
            payload = context.platform_specific or {}
            key, token = payload.get("agent_runtime_turn_key"), payload.get("agent_runtime_turn_token")
            service = self.controller.agent_service
            if key and token and callable(getattr(service, "runtime_turn_is_current", None)):
                if (turn or service.runtime_turn_active(key)) and not service.runtime_turn_is_current(key, token):
                    return target
            target.signaled = True
            self._signaling_stops[tid] = target
            try:
                stopped, error = await self._signal_interrupt(session_id, turn, context, person_turn_id=tid)
                if not stopped:
                    reason = (context.platform_specific or {}).pop("stop_failure_reason", None)
                    if not self._definitive_interrupt_failure(tid, reason, error):
                        target.unknown_reason = str(reason or "stop_error")
                        if reason == "interrupt_failed":
                            self._unknown_interrupts.add(tid)
                elif not self._shutting_down:
                    self._unknown_interrupts.discard(tid)
                    self._early_stops[tid] = target
                    if target.wait_id:
                        self._early_stop_waits[target.wait_id] = tid
                    target.task = asyncio.create_task(self._record_early_stop(session_id, target), name=f"stop:{tid}")
                    # An accepted Stop may return before its retirement writer.
                    self._room_stops[target.task] = session_id, time.monotonic() + 60
                    target.task.add_done_callback(lambda task: self._room_stops.pop(task, None))
            finally:
                self._signaling_stops.pop(tid, None)
        if not stopped:
            await self._wait_for_stop_writer(target, accepted=False)
        return target

    @contextmanager
    def defer_room_during_stop(self, session_id: str) -> Iterator[None]:
        # An IM line cannot be corrected after delivery. Defer only the send,
        # never the interrupt, including overlapping presses and exceptions.
        press = object()
        self._room_stops[press] = session_id, time.monotonic() + 60
        try:
            yield
        finally:
            self._room_stops.pop(press, None)

    async def cancel(
        self, session_id: str, *, _pinned: _EarlyStop | None = None, agent_run_id: str | None = None,
        suppress_callback: bool = False, reset_turn_id: str | None = None, person_stop: bool = False,
        stopped_by: str | None = None, wait_for_interrupt: bool = False,
    ) -> dict:
        with self.defer_room_during_stop(session_id):
            return await self._cancel(session_id, _pinned=_pinned, agent_run_id=agent_run_id,
                                      suppress_callback=suppress_callback, reset_turn_id=reset_turn_id,
                                      person_stop=person_stop, stopped_by=stopped_by, wait_for_interrupt=wait_for_interrupt)

    async def _cancel(
        self,
        session_id: str,
        *,
        _pinned: _EarlyStop | None = None,
        agent_run_id: str | None = None,
        suppress_callback: bool = False,
        reset_turn_id: str | None = None,
        person_stop: bool = False,
        stopped_by: str | None = None,
        wait_for_interrupt: bool = False,
    ) -> dict:
        """Cancel a Session Turn, or one exact Run.

        A Run whose input may have reached the live Turn stops that whole Turn,
        exactly like Session Stop; a Run still outside it is canceled alone.
        """
        wait_failure = None
        if (_pinned is None and person_stop and agent_run_id is None and reset_turn_id is None
                and not self._shutting_down and self._durable_schema_available()):
            _pinned = await self._early_person_stop(session_id)
            if _pinned and _pinned.wait_unread:
                wait_failure = {"ok": False, "code": "stop_failed", "session_id": session_id,
                                "reason": "quota_wait_not_canceled"}
            note = self._early_stops.get(_pinned.turn_id) if _pinned else None
            if note and note.task and not note.task.done():
                return wait_failure or {"ok": True, "session_id": session_id, "status": "cancel_requested", "interrupt_accepted": True}
        await self._join_session_delivery_admission(session_id)
        await self._join_session_native_start(session_id)
        await self._join_session_terminal(session_id)
        # Graph End can outlive its hold. Recheck after waits, before choosing
        # either the in-memory target or the durable owner below.
        if self.end_lost_its_hold(session_id):
            return {"ok": False, "code": "stop_failed", "session_id": session_id}
        # The pinned wait outlives its Turn. Retire it before the exact owner
        # check in _cancel_durable_owner, even if settlement won the race.
        normalized_agent_run_id = (
            str(agent_run_id).strip() if agent_run_id is not None else None
        )
        if agent_run_id is not None and not normalized_agent_run_id:
            return {
                "ok": False,
                "code": "invalid_run_id",
                "session_id": session_id,
                "reason": "run_id_required",
            }
        turn = self.in_flight.get(session_id)
        if not self._durable_schema_available():
            if normalized_agent_run_id:
                return {
                    "ok": False,
                    "code": "atomic_run_cancel_unavailable",
                    "session_id": session_id,
                    "reason": "durable_turn_ownership_unavailable",
                }
            result = await self._cancel_legacy_turn(session_id, turn)
            if wait_for_interrupt and person_stop and turn and not result["ok"]:
                if backend := self._context_backend(turn.context, captured_only=True):
                    result["backend"] = backend
            return result
        canceled_wait = False
        hold = self._end_queue_holders.get(session_id)
        matches = _pinned.matches_wait if _pinned else None
        if matches is None and hold and asyncio.current_task() in hold.tasks:
            matches = hold.allows_wait_retirement

        async def retire_wait() -> bool:
            nonlocal wait_failure
            try:
                from storage.quota_callers import PERSON

                return await self._run_off_loop(partial(
                    quota.cancel_queued, self._sqlite_engine(), session_id, stopped_by=PERSON if person_stop else None,
                    **({"matches": matches} if matches else {}),
                ))
            except Exception:
                logger.warning("Quota wait cancellation failed")
                # A runtime interrupt cannot retire a queued continuation. Still
                # stop a live owner, but never let its success hide this failure.
                wait_failure = {"ok": False, "code": "stop_failed", "session_id": session_id,
                                "reason": "quota_wait_not_canceled"}
                return False

        # Canceling a wait releases queued work. This press can also target
        # a Turn already live, never the one that the retirement starts.
        live_before = None
        if not agent_run_id and reset_turn_id is None:
            if not _pinned:
                def live_turn():
                    with self._sqlite_engine().connect() as conn:
                        return delivery_store.active_turn(conn, session_id)

                live_before = await self._run_off_loop(live_turn)
            canceled_wait = await retire_wait()
        if self.end_lost_its_hold(session_id):
            return {"ok": False, "code": "stop_failed", "session_id": session_id}
        try:
            result = await self._cancel_durable_owner(
                session_id, turn, live_before=live_before, canceled_wait=canceled_wait, wait_failed=wait_failure is not None,
                normalized_agent_run_id=normalized_agent_run_id, suppress_callback=suppress_callback,
                reset_turn_id=reset_turn_id, person_stop=person_stop, stopped_by=stopped_by, pinned=_pinned,
                wait_for_interrupt=wait_for_interrupt and not wait_failure,
            )
        except _AcceptedInterruptError:
            # Never replay a confirmed interrupt against a possible successor.
            logger.warning("Stop accepted but receipt persistence failed")
            result = {"ok": True, "session_id": session_id, "status": "cancel_requested", "interrupt_accepted": True}
        except Exception:
            if not wait_failure:
                raise
            # A second fault (e.g. the same busy writer) must not turn the first
            # into a recoverable runtime-only failure at the caller.
            logger.warning("Turn Stop also failed after quota wait cancellation failed")
            return wait_failure
        if _pinned and result.get("status") == "stale_released":
            self._unknown_interrupts.discard(_pinned.turn_id)
            # The terminal may have committed a cut between the first wait
            # lookup and the exact owner check (including the P0 claim).
            if not canceled_wait and not wait_failure and await retire_wait():
                quota.try_wake(self.controller)
                canceled_wait = True
            if canceled_wait and "successor_running" in result:
                return {"ok": True, "session_id": session_id, "status": "canceled"}
        return wait_failure or result

    async def _joined_interrupt_accepted(self, joined: DeliveryResult) -> bool:
        # Never repeat deliver(): a refusal would let the joiner signal a new attempt.
        def read():
            c = session_turn_rows.c
            with self._sqlite_engine().connect() as conn:
                return conn.execute(select(c.control_state, c.control_receipt_outcome, c.state).where(
                    c.id == joined.turn_id, c.control_attempt_id == joined.joined_attempt_id,
                )).first()

        async def poll():
            while row := await asyncio.to_thread(read):
                if row.state == "terminal" or row.control_receipt_outcome == "accepted":
                    return True
                if row.control_state not in ("pending", "interrupting"):
                    return False
                await asyncio.sleep(_RUN_CANCEL_JOIN_POLL_SECONDS)
            return False

        try:
            return await asyncio.wait_for(poll(), _ROOM_STOP_JOIN_WAIT_SECONDS)
        except asyncio.TimeoutError:
            return False
        except Exception:
            logger.warning("Failed to read joined Stop receipt for Turn=%s", joined.turn_id)
            return False

    async def _cancel_durable_owner(
        self, session_id: str, turn: Turn | None, *, live_before: dict[str, Any] | None, canceled_wait: bool, wait_failed: bool,
        normalized_agent_run_id: str | None, suppress_callback: bool,
        reset_turn_id: str | None, person_stop: bool, stopped_by: str | None, pinned: _EarlyStop | None = None,
        wait_for_interrupt: bool = False,
    ) -> dict:
        with self._sqlite_engine().connect() as conn:
            owner = delivery_store.active_turn(conn, session_id)
        if pinned and not pinned.matches(owner):
            if canceled_wait:
                quota.try_wake(self.controller)
            result = {"ok": True, "session_id": session_id, "status": "stale_released"}
            if not pinned.signaled:
                if not owner:
                    self._repair_ownerless_running_projection(session_id)
                result["successor_running"] = owner is not None
            return result
        if wait_failed and owner is None:
            return {"ok": False, "code": "stop_failed", "session_id": session_id}
        # The claim may exist before there is a runtime to interrupt. Compete
        # with its native-write fence under the same terminal writer. If the
        # fence won, fall through to the usual whole-Turn Stop.
        if (normalized_agent_run_id and owner and owner["state"] == "starting"
                and owner["start_receipt_outcome"] is None and owner["initial_delivery_id"].startswith("~quota_")):
            terminal = await self._terminalize_durable_turn_async(
                owner["id"], "not_written", settled_by=SETTLED_BY_STOPPED,
                evidence_kind="quota_run_stop_before_fence", evidence={
                    "run_id": normalized_agent_run_id,
                    "inline_return": normalized_agent_run_id if suppress_callback else None,
                    "stopped_by": stopped_by,
                },
                expected_start_attempt_id=owner["start_attempt_id"], retire_unwritten_attempt_outcome="canceled",
            )
            if terminal.get("changed"):
                return {"ok": True, "session_id": session_id, "status": "run_detached", "reason": "prewrite_canceled"}
        if canceled_wait and not pinned and (not owner or not live_before or owner["id"] != live_before["id"]):
            quota.try_wake(self.controller)
            return {"ok": True, "session_id": session_id, "status": "canceled"}
        if reset_turn_id is not None and (owner is None or owner["id"] != reset_turn_id):
            return {"ok": False, "code": "not_in_flight", "session_id": session_id}
        if owner is None and not normalized_agent_run_id:
            return {
                "ok": False,
                "code": "not_in_flight",
                "session_id": session_id,
                "recovered_agent_status": self._repair_ownerless_running_projection(
                    session_id
                ),
            }
        person_stop = person_stop and reset_turn_id is None and normalized_agent_run_id is None
        memory_dead = turn is None or turn.task.done()
        leftover = (owner and memory_dead and owner["backend"] == "claude" and owner["state"] == "active"
                    and (writer := delivery_store.recorded_execution(owner).get("claude_writer"))
                    and not process_isolation.started_here(writer) and not self._active_identity("claude", session_id, owner["id"]))
        if leftover or opencode_owner.waiting(owner):
            def reached_owner():
                with self._sqlite_engine().connect() as conn:
                    return delivery_store.agent_run_input_reached_turn(
                        conn, run_id=normalized_agent_run_id, turn_id=owner["id"],
                    )[0]

            if person_stop or reset_turn_id or (normalized_agent_run_id and await asyncio.to_thread(reached_owner)):
                stop = self._stop_claude_leftover if leftover else self._stop_opencode_owner
                return await stop(owner, person_stop=person_stop, run_id=normalized_agent_run_id,
                                  suppress_callback=suppress_callback, stopped_by=stopped_by)
            if leftover and not normalized_agent_run_id:
                return {"ok": False, "session_id": session_id, "code": "stop_failed"}
        if owner is not None and memory_dead and not normalized_agent_run_id:
            owner_id = str(owner["id"])
            restored_identity = self._active_identity(
                str(owner["backend"]),
                session_id,
                owner_id,
            )
            if restored_identity is None or restored_identity[0] != owner_id:
                start_receipt = str(owner.get("start_receipt_outcome") or "")
                starting = str(owner.get("state") or "") == "starting"
                never_started = starting and start_receipt not in {"accepted", "unknown"}
                unknown_start = starting and start_receipt == "unknown"
                if never_started:
                    with self._sqlite_engine().connect() as conn:
                        initial_delivery_ids = {
                            str(row["id"])
                            for row in delivery_store.initial_deliveries_for_turn(
                                conn,
                                owner_id,
                            )
                            if row["state"] == "claimed"
                        }
                    terminal = await self._terminalize_durable_turn_async(
                        owner_id,
                        "not_written",
                        settled_by=SETTLED_BY_STOPPED,
                        evidence_kind="runtime_gone",
                        evidence={"reason": "stop_with_no_live_runtime",
                                  **({"origin": "person_stop"} if person_stop else {})},
                        retire_unwritten_delivery_ids=initial_delivery_ids,
                        retire_unwritten_attempt_outcome="canceled",
                    )
                elif unknown_start:
                    terminal = await self._terminalize_durable_turn_async(
                        owner_id,
                        "failed",
                        settled_by=SETTLED_BY_STOPPED,
                        evidence_kind="runtime_gone",
                        evidence={"reason": "stop_with_unknown_start"},
                        abandon_unaccepted_start=True,
                    )
                else:
                    terminal = await self._terminalize_durable_turn_async(
                        owner_id,
                        "canceled",
                        settled_by=SETTLED_BY_STOPPED,
                        evidence_kind="runtime_gone",
                        evidence={"reason": "stop_with_no_live_runtime",
                                  **({"origin": "person_stop"} if person_stop else {})},
                    )
                if terminal.get("changed"):
                    logger.info(
                        "Released durable Turn=%s for Session=%s after Stop found no live runtime",
                        owner_id,
                        session_id,
                    )
                    await self._finish_runtime_stop(session_id, owner_id, terminal)
                    return {"ok": True, "session_id": session_id, "status": "stale_released", "reason": "runtime_gone"}
        request = DeliveryRequest(
            session_id=session_id,
            priority="p0",
            content=None,
            expected_turn_id=(str(owner["id"]) if owner is not None else None),
            conversation_reset=reset_turn_id is not None,
            person_stop=person_stop,
            stop_target=pinned,
            cancel_agent_run_id=normalized_agent_run_id,
            suppress_agent_run_callback=suppress_callback,
            cancel_agent_run_by=stopped_by,
        )
        context = turn.context if turn is not None else None
        result = await self.deliver(request, context=context)
        # A Run cancel that meets another Stop awaiting its receipt waits for
        # that receipt: accepted confirms this cancel, refused lets it retry.
        deadline = asyncio.get_running_loop().time() + _RUN_CANCEL_JOIN_WAIT_SECONDS
        while (
            normalized_agent_run_id
            and result.reason == "joined_unconfirmed_interrupt"
            and asyncio.get_running_loop().time() < deadline
        ):
            await asyncio.sleep(_RUN_CANCEL_JOIN_POLL_SECONDS)
            result = await self.deliver(request, context=context)
        if result.state == "run_detached":
            return {
                "ok": True,
                "session_id": session_id,
                "status": "run_detached",
                "reason": result.reason or "shared_turn",
            }
        room_backend = {"backend": owner["backend"]} if wait_for_interrupt and person_stop and owner else {}
        if result.state in {"waiting_terminal", "interrupt_waiting"}:
            receipt = {"ok": True, "session_id": session_id, "status": "cancel_requested"}
            if person_stop and result.reason == "joined_unconfirmed_interrupt":
                if wait_for_interrupt and result.joined_attempt_id and await self._joined_interrupt_accepted(result):
                    return receipt
                receipt.update(joined_existing_interrupt=True, **room_backend)
            return receipt
        # ``claimed``: a pre-write stop settled the Turn and started its successor.
        if result.state in {"settled", "claimed"}:
            if normalized_agent_run_id and result.reason == "prewrite_canceled":
                return {
                    "ok": True,
                    "session_id": session_id,
                    "status": "cancel_requested",
                    "reason": result.reason,
                }
            if normalized_agent_run_id:
                return {
                    "ok": True,
                    "session_id": session_id,
                    "status": "run_settled",
                    "reason": result.reason or "already_terminal",
                }
            if pinned and not pinned.signaled and (result.reason == "target_turn_changed" or result.turn_id is None):
                return {"ok": True, "session_id": session_id, "status": "stale_released",
                        "successor_running": result.turn_id is not None}
            return {
                "ok": True,
                "session_id": session_id,
                "status": "stale_released",
                "reason": result.reason or "already_terminal",
            }
        return {
            "ok": False,
            "code": "stop_unknown" if result.state == "reconciling" else "stop_failed",
            "session_id": session_id,
            "reason": result.reason,
            **room_backend,
        }

    async def reset_bot_conversation(
        self, session_id: str, *, notice: str, caller_session_id: str | None = None,
    ) -> dict[str, Any]:
        """Coalesce overlapping requests without stopping work admitted after their cut."""
        # Stop would also kill the foreground tool waiting for this receipt.
        # Refuse before joining or publishing a reset shared with other callers.
        if caller_session_id == session_id and (
            self.is_in_flight(session_id) or await self._has_active_durable_turn_async(session_id)
        ):
            return {"ok": False, "session_id": session_id, "code": "session_reset_own_turn"}
        writer = self._point_writers.get(session_id)
        if writer is not None:
            try:
                await asyncio.wait_for(writer.wait(), self.POINT_WRITER_WAIT_SECONDS)
            except (asyncio.TimeoutError, TimeoutError):
                return {"ok": False, "session_id": session_id, "code": "session_reset_point_busy"}
            # No retry loop: another writer may already own admission.
            if session_id in self._point_writers:
                return {"ok": False, "session_id": session_id, "code": "session_reset_point_busy"}
        if (pending := self._conversation_reset_receipts.get(session_id)) is not None:
            return await asyncio.shield(pending)
        if session_id in self._end_queue_holders:
            return {"ok": False, "session_id": session_id, "code": "session_reset_unavailable"}
        if session_id in self._resetting_conversations:
            return {"ok": False, "session_id": session_id, "code": "session_reset_busy"}
        pending = asyncio.get_running_loop().create_future()
        self._conversation_reset_receipts[session_id] = pending
        receipt: dict[str, Any] = {"ok": False, "session_id": session_id, "code": "session_reset_busy"}
        try:
            receipt = await self._reset_bot_conversation(session_id, notice=notice, waited=writer is not None)
            return receipt
        finally:
            # A failure requires a fresh, explicit retry too. Never re-stop a
            # successor that the first attempt may already have let through.
            del self._conversation_reset_receipts[session_id]
            pending.set_result(receipt)

    async def _reset_bot_conversation(self, session_id: str, *, notice: str, waited: bool = False) -> dict[str, Any]:
        """Fence admission, stop the old writer, then append the context cut."""
        from core.bots import BOT_BACKEND
        from modules.agents.vibey.agent import VibeyAgent
        from storage.agent_session_rows import is_bot_session

        def failure(code: str) -> dict[str, Any]:
            return {"ok": False, "session_id": session_id, "code": code}

        def target() -> str | None:
            with self._sqlite_engine().connect() as conn:
                if not is_bot_session(conn, session_id):
                    return None
                return conn.execute(select(agent_sessions.c.agent_backend).where(
                    agent_sessions.c.id == session_id, agent_sessions.c.status == "active",
                )).scalar_one_or_none()

        def active() -> dict[str, Any] | None:
            with self._sqlite_engine().connect() as conn:
                return delivery_store.active_turn(conn, session_id)

        backend = await self._run_off_loop(target)
        if backend is None:
            return failure("session_reset_not_bot")
        if backend != BOT_BACKEND:
            return failure("session_reset_unsupported_backend")
        service = getattr(self.controller, "agent_service", None)
        adapter = service.agents.get(backend) if service is not None else None
        if not isinstance(adapter, VibeyAgent):
            return failure("session_reset_unavailable")
        self._resetting_conversations.add(session_id)
        predecessor: str | None = None
        try:
            await self._join_session_delivery_admission(session_id)
            await self._join_session_native_start(session_id)
            await self._drain_session_pending_terminals(session_id)
            turn = self.in_flight.get(session_id)
            owner = await self._run_off_loop(active)
            if owner is not None:
                predecessor = str(owner["id"])
            elif turn is not None:
                predecessor = turn.logical_turn_id
            # A save/return may have resumed a queued input while Reset waited.
            # Never stop that successor on the strength of an earlier click.
            if waited and predecessor:
                return failure("session_reset_point_busy")
            # Let Stop finish recording its durable interrupt receipt; only the
            # subsequent join is interruptible by the reset deadline.
            deadline = asyncio.get_running_loop().time() + 20
            if predecessor is not None and (owner is not None or (turn is not None and not turn.task.done())):
                stopped = await self.cancel(session_id, reset_turn_id=predecessor)
                if not stopped.get("ok") and stopped.get("code") != "not_in_flight":
                    return failure("session_reset_stop_failed")
            try:
                async with async_timeouts.timeout_at(deadline):
                    if turn is not None:
                        await asyncio.wait({turn.task})  # Wait without propagating Stop or canceling the Turn.
                    if await self._run_off_loop(active) is not None or session_id in self.in_flight:
                        return failure("session_reset_stop_failed")
            except (asyncio.TimeoutError, TimeoutError):
                return failure("session_reset_stop_failed")
            result = await adapter.reset_conversation(session_id, notice=notice)
            if not result.get("ok"):
                return failure(result["code"])
            from core import seen
            from core.inbox_events import bus

            await self._run_off_loop(lambda: seen.turn_over(self._sqlite_engine(), session_id))
            message = result["message"]
            lines = result.get("topics", ())
            for line, new in ((message, result["changed"]), *lines):
                if new:
                    bus.publish("message.new", line)

            def receipt(room, line):
                return {"session_id": room, "message_id": line["id"], "reset_at": line["created_at"]}

            topics = {line["session_id"]: receipt(line["session_id"], line) for line, _ in lines}
            return {"ok": True, **receipt(session_id, message), **({"topics": topics} if topics else {})}
        finally:
            self._resetting_conversations.remove(session_id)
            # Even an idempotent Reset may have briefly fenced a concurrent send.
            try:
                if not predecessor or not await self._resume_linked_control_successor(session_id, predecessor):
                    await self._resume_post_terminal(session_id)
            except Exception:
                logger.exception("Could not resume queue after conversation reset: %s", session_id)

    async def _cancel_legacy_turn(self, session_id: str, turn: Turn | None) -> dict:
        """Keep non-Workbench/test runtimes on the existing in-memory Stop path."""
        if turn is None:
            return {"ok": False, "code": "not_in_flight", "session_id": session_id}
        if turn.task.done():
            return {"ok": True, "session_id": session_id, "status": "already_finished"}
        self._close_turn_computer_use_admission(turn)
        turn.cancel_settled_by = SETTLED_BY_STOPPED
        if turn.context.platform_specific is None:
            turn.context.platform_specific = {}
        turn.context.platform_specific["suppress_stop_no_active_notice"] = True
        stopped = False
        try:
            stopped = bool(await self.controller.command_handler.handle_stop(turn.context))
        except Exception:
            logger.exception("internal cancel: backend stop failed for session=%s", session_id)
        if not stopped:
            spec = getattr(turn.context, "platform_specific", None) or {}
            reason = str(spec.get("stop_failure_reason") or "").strip()
            if reason in {"not_active", "runtime_unavailable"}:
                turn.task.cancel()
                await asyncio.gather(turn.task, return_exceptions=True)
                released_turn = self.in_flight.pop(session_id, None)
                from core.inbox_events import bus

                if released_turn is not None:
                    bus.publish(
                        "turn.end",
                        _turn_event_payload(session_id, turn.logical_turn_id),
                    )
                if self.controller is not None:
                    await self._set_agent_status_async(session_id, "idle")
                backend = self._context_backend(turn.context)
                deferred = self._deferred_restart_sessions.get(backend)
                if deferred is not None:
                    deferred.discard(session_id)
                return {
                    "ok": True,
                    "session_id": session_id,
                    "status": "stale_released",
                    "reason": reason,
                }
            turn.cancel_settled_by = None
            return {
                "ok": False,
                "code": "stop_failed",
                "session_id": session_id,
                "reason": reason or None,
            }
        backend = self._context_backend(turn.context)
        deferred = self._deferred_restart_sessions.get(backend)
        if deferred is not None:
            deferred.discard(session_id)
        turn.task.cancel()
        return {"ok": True, "session_id": session_id, "status": "cancel_requested"}

    async def send_now(
        self,
        session_id: str,
        *,
        expected_delivery_id: str | None = None,
    ) -> dict:
        """Promote the exact Delivery ordering head through empty P1."""
        require_runnable_session(session_id)
        await self._join_session_native_start(session_id)
        await self._join_session_terminal(session_id)
        with self._sqlite_engine().connect() as conn:
            head = delivery_store.ordering_head(conn, session_id)
        if head is not None and expected_delivery_id not in (None, head["id"]):
            def behind() -> None:
                with run_update_event_transaction(self._sqlite_engine()) as conn:
                    reserve_write_lock(conn)
                    delivery_store.behind_emojis(conn, session_id, expected_delivery_id)

            await self._run_off_loop(behind)
        if head is None:
            return {"ok": True, "session_id": session_id, "status": "empty"}
        result = await self.deliver(
            DeliveryRequest(
                session_id=session_id,
                priority="p1",
                content=None,
                expected_delivery_id=expected_delivery_id,
            ),
        )
        if result.state == "refused":
            return {
                "ok": False,
                "code": result.reason or "send_now_refused",
                "session_id": session_id,
            }
        return {
            "ok": True,
            "session_id": session_id,
            "status": result.state,
            "delivery_id": result.delivery_id,
            **({"reason": result.reason} if result.reason else {}),
        }

    # --- shared turn chokepoints (status + Show checkpoint projection) ------------

    def _begin_show_checkpoint(self, context: "MessageContext") -> None:
        service = getattr(self.controller, "show_git_checkpoint_service", None)
        begin_turn = getattr(service, "begin_turn", None)
        if not callable(begin_turn):
            return
        try:
            begin_turn(self.controller, context)
        except Exception:
            logger.exception("Show checkpoint start hook failed")

    def _end_show_checkpoint(self, context: "MessageContext") -> None:
        service = getattr(self.controller, "show_git_checkpoint_service", None)
        end_turn = getattr(service, "end_turn", None)
        if not callable(end_turn):
            return
        try:
            end_turn(context)
        except Exception:
            logger.exception("Show checkpoint end hook failed")

    @staticmethod
    def _set_context_flag(context: "MessageContext", key: str, value: bool) -> None:
        payload = dict(getattr(context, "platform_specific", None) or {})
        if value:
            payload[key] = True
        else:
            payload.pop(key, None)
        context.platform_specific = payload

    @staticmethod
    def _pop_context_flag(context: "MessageContext", key: str) -> bool:
        payload = dict(getattr(context, "platform_specific", None) or {})
        value = bool(payload.pop(key, False))
        context.platform_specific = payload
        return value

    def _agent_initiated_turn_will_register(self, context: "MessageContext") -> bool:
        service = getattr(self.controller, "agent_service", None)
        runtime_started = getattr(service, "runtime_turn_started", None)
        if not callable(runtime_started) or runtime_started(context) is not True:
            return False
        session_id = self.controller._session_id_from_context(context)
        if not session_id:
            return False
        session_key = resolve_turn_sink_key(self.controller, context)
        return session_id not in self.in_flight and self.get_turn_sink(session_key) is None

    def on_running(self, context: "MessageContext") -> None:
        """INBOUND turn chokepoint shared by every source and backend."""
        if self.controller is None:
            return
        if self._agent_initiated_turn_will_register(context):
            # Agent-initiated turns register their FSM bus lifecycle immediately
            # after on_running. Let that start publish first so checkpointing
            # observes path ownership and never emits a duplicate pair.
            self._set_context_flag(context, _SHOW_CHECKPOINT_DEFERRED_START_KEY, True)
        else:
            self._begin_show_checkpoint(context)
        session_id = self.controller._session_id_from_context(context)
        if session_id:
            self.controller.set_agent_status(session_id, "running")

    async def on_running_async(self, context: "MessageContext") -> None:
        """Async inbound turn chokepoint that offloads the status write."""
        if self.controller is None:
            return
        if self._agent_initiated_turn_will_register(context):
            self._set_context_flag(context, _SHOW_CHECKPOINT_DEFERRED_START_KEY, True)
        else:
            self._begin_show_checkpoint(context)
        session_id = self.controller._session_id_from_context(context)
        if session_id:
            await self._set_agent_status_async(session_id, "running")

    @staticmethod
    def _durable_terminal_outcome(*, is_error: bool, settled_by: str | None) -> str:
        """Map a release to the durable Turn outcome. The settlement wins.

        A named settlement in ``SETTLEMENTS_WITHOUT_RESULT`` says the Turn ended
        WITHOUT the backend producing a terminal result, so ``completed`` is never
        truthful for one -- yet only ``stopped`` used to be excluded, which left
        ``backend_refresh`` recording a retired runtime as a completed Turn. That is
        the same event ``release_for_backend_refresh`` writes as ``canceled``
        (``failed`` for a start it could not resolve), so the two paths for one
        service-initiated teardown disagreed depending on which reached the row
        first.

        ``canceled`` rather than ``failed`` because the Turn was retired, not broken;
        the RUN still settles ``failed`` with ``interrupt_reason=backend_refresh``
        through ``SETTLEMENT_TERMINAL_STATUS``, so invariant 2 of
        ``docs/plans/harness-run-reliability.md`` keeps its structured cause.
        ``restarted`` is deliberately absent -- its call site already forces
        ``failed`` before reaching here, and a service shutdown is not a cancellation.
        """

        non_completing = NON_COMPLETING_TURN_SETTLEMENTS.get(settled_by or "")
        if non_completing is not None:
            return non_completing
        if is_error:
            return "failed"
        return "completed"

    def _finish_durable_terminal_result(
        self,
        session_id: str,
        logical_turn_id: str,
        *,
        is_error: bool,
        settled_by: str | None,
        terminal_evidence: dict[str, Any] | None = None,
    ) -> None:
        try:
            terminal = self._terminalize_durable_turn(
                logical_turn_id,
                self._durable_terminal_outcome(
                    is_error=is_error,
                    settled_by=settled_by,
                ),
                settled_by=settled_by or SETTLED_BY_TERMINAL_RESULT,
                evidence_kind="terminal_result",
                evidence=terminal_evidence,
            )
        except Exception:
            logger.exception(
                "durable terminal reconciliation deferred after native completion for Turn=%s",
                logical_turn_id,
            )
            return
        self._resume_delivered_terminal(session_id, logical_turn_id, terminal)

    def on_terminal_result(
        self,
        context: "MessageContext",
        *,
        is_error: bool,
        settled_by: str | None = None,
        terminal_evidence: dict[str, Any] | None = None,
    ) -> None:
        """OUTBOUND turn chokepoint for the active terminal ``result``.

        ``settled_by`` is the release's named settlement, latched alongside
        ``is_error`` so the post-delivery boundary can tell a Turn that ended
        WITHOUT a result on purpose from a backend that broke. Optional because a
        release may not name one; absent, the flag decides as before.
        """
        if self.controller is None:
            return
        if not self.is_active_emit(context):
            return
        # The dispatcher calls this before delivery. Latch evidence only; the
        # controller's post-delivery boundary performs the durable transition.
        self._set_context_flag(context, _SHOW_CHECKPOINT_TERMINAL_PENDING_KEY, True)
        session_id = self.controller._session_id_from_context(context)
        if not session_id:
            return
        logical_turn_id = str(
            (getattr(context, "platform_specific", None) or {}).get("turn_token")
            or ""
        ).strip()
        if logical_turn_id:
            current = self.in_flight.get(session_id)
            if current is not None and current.logical_turn_id == logical_turn_id:
                current.finishing = True
                current.terminal_is_error = current.terminal_is_error or is_error
                self._mark_model_hub_turn_finishing(logical_turn_id)
            sink = None
            try:
                sink = self.get_turn_sink(resolve_turn_sink_key(self.controller, context))
            except Exception:
                logger.debug("failed to inspect terminal Turn sink", exc_info=True)
            if isinstance(sink, dict):
                sink["terminal_evidence"] = dict(terminal_evidence or {})
        payload = dict(getattr(context, "platform_specific", None) or {})
        payload[_TERMINAL_RESULT_LATCH_KEY] = {
            "session_id": session_id,
            "logical_turn_id": logical_turn_id,
            "is_error": is_error,
            "settled_by": settled_by or None,
            "terminal_evidence": dict(terminal_evidence or {}),
        }
        context.platform_specific = payload

    def _schedule_delivered_terminal_off_loop(
        self,
        *,
        session_id: str,
        turn_id: str,
        outcome: str,
        settled_by: str,
        evidence: dict[str, Any] | None,
        fallback_agent_status: str | None,
    ) -> asyncio.Task[dict[str, Any]]:
        """Latch delivered terminal evidence synchronously and commit its SQLite write off-loop."""
        pending = self._pending_terminals.get(turn_id)
        if pending is None:
            pending = _PendingDurableTerminal(
                session_id=session_id,
                turn_id=turn_id,
                outcome=outcome,
                settled_by=settled_by,
                evidence_kind="terminal_result",
                evidence=dict(evidence) if evidence is not None else None,
                resume_successors=True,
                is_delivered_outcome=True,
                fallback_agent_status=fallback_agent_status,
            )
            self._pending_terminals[turn_id] = pending
        elif not pending.is_delivered_outcome and pending.result is None:
            pending.outcome = outcome
            pending.settled_by = settled_by
            pending.evidence_kind = "terminal_result"
            pending.evidence = dict(evidence) if evidence is not None else None
            pending.expected_start_attempt_id = None
            pending.replay_unknown_start = False
            pending.abandon_unaccepted_start = False
            pending.retire_unwritten_delivery_ids = None
            pending.is_delivered_outcome = True
            pending.fallback_agent_status = fallback_agent_status
        return self._ensure_terminal_completion(pending)

    def on_terminal_delivery_complete(self, context: "MessageContext") -> None:
        """Commit terminal evidence after the output delivery attempt has settled."""

        if not self._pop_context_flag(context, _SHOW_CHECKPOINT_TERMINAL_PENDING_KEY):
            return
        self._end_show_checkpoint(context)
        payload = dict(getattr(context, "platform_specific", None) or {})
        latch = payload.pop(_TERMINAL_RESULT_LATCH_KEY, None)
        context.platform_specific = payload
        if not isinstance(latch, dict):
            return
        session_id = str(latch.get("session_id") or "")
        logical_turn_id = str(latch.get("logical_turn_id") or "")
        is_error = bool(latch.get("is_error"))
        latched_settlement = str(latch.get("settled_by") or "")
        if not session_id:
            return
        current = self.in_flight.get(session_id)
        if (
            logical_turn_id
            and current is not None
            and current.logical_turn_id == logical_turn_id
            and not current.task.done()
        ):
            self._mark_model_hub_turn_finishing(logical_turn_id)
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                pass
            else:
                sink = None
                try:
                    sink = self.get_turn_sink(resolve_turn_sink_key(self.controller, context))
                except Exception:
                    logger.debug("failed to inspect delivered terminal Turn sink", exc_info=True)
                effective_settled_by = (
                    str((sink or {}).get("settled_by") or "")
                    or current.cancel_settled_by
                )
                fallback_status = (
                    "failed"
                    if is_error and latched_settlement not in NON_COMPLETING_TURN_SETTLEMENTS
                    else "idle"
                )
                self._schedule_delivered_terminal_off_loop(
                    session_id=session_id,
                    turn_id=logical_turn_id,
                    outcome=self._durable_terminal_outcome(
                        is_error=is_error,
                        settled_by=effective_settled_by,
                    ),
                    settled_by=effective_settled_by or SETTLED_BY_TERMINAL_RESULT,
                    evidence=(
                        dict(latch.get("terminal_evidence") or {})
                        if isinstance(latch.get("terminal_evidence"), dict)
                        else None
                    ),
                    fallback_agent_status=fallback_status,
                )
                return
        durable_turn_exists = False
        if logical_turn_id and self._durable_schema_available():
            try:
                with self._sqlite_engine().connect() as conn:
                    durable_turn_exists = (
                        delivery_store.get_turn(conn, logical_turn_id) is not None
                    )
            except Exception:
                logger.debug(
                    "failed to inspect delivered terminal Turn authority",
                    exc_info=True,
                )
        if not durable_turn_exists:
            # No durable Turn row owns this session's outcome (IM, CLI, legacy),
            # so this projection IS the session's terminal state. ``is_error``
            # alone would call every result-less release a failure -- including a
            # release whose settlement says the Turn was ended on purpose. A
            # service-initiated backend teardown is the case that matters: the
            # flag is honestly ``True`` (nothing answered) while the settlement
            # says infrastructure, not fault, and the sidebar has no third dot to
            # say so. ``idle`` is what the stop path already projects for the
            # other member of that map, so one deliberate non-completion no
            # longer reads two different ways depending on which one it was.
            self.controller.set_agent_status(
                session_id,
                (
                    "failed"
                    if is_error and latched_settlement not in NON_COMPLETING_TURN_SETTLEMENTS
                    else "idle"
                ),
            )
            return
        current = self.in_flight.get(session_id)
        sink = None
        try:
            sink = self.get_turn_sink(resolve_turn_sink_key(self.controller, context))
        except Exception:
            logger.debug("failed to inspect delivered terminal Turn sink", exc_info=True)
        self._finish_durable_terminal_result(
            session_id,
            logical_turn_id,
            is_error=is_error,
            settled_by=(
                str((sink or {}).get("settled_by") or "")
                or (current.cancel_settled_by if current is not None else None)
                # A Turn that outlived its Avibe has no runner here to say that it was stopped; its ending says so.
                or (SETTLED_BY_STOPPED if latched_settlement == SETTLED_BY_STOPPED else None)
            ),
            terminal_evidence=(
                dict(latch.get("terminal_evidence") or {})
                if isinstance(latch.get("terminal_evidence"), dict)
                else None
            ),
        )

    def register_agent_initiated_turn(self, context: "MessageContext") -> bool:
        """Register a turn the BACKEND started on its own (agent-initiated:
        background-task completion / ScheduleWakeup) as a first-class FSM citizen,
        so the Workbench Stop button works and the browser sees ``turn.start`` /
        ``turn.end``.

        Unlike a user / scheduled turn there is NO dispatch task sending a query —
        the backend already started — so this does NOT go through ``dispatch_turn`` /
        ``_run``. The unsolicited output is ALREADY streaming on the long-lived
        receiver, so the sink + ``in_flight`` are registered SYNCHRONOUSLY here
        (before the receiver's next emit), and a small holder task keeps the turn
        open until the terminal result's ``done_event``. Settling (pop sink +
        ``in_flight`` + ``turn.end`` + flush) mirrors ``_run``'s finally. Stop works
        because ``cancel`` interrupts the backend via ``handle_stop(turn.context)``
        and cancels this holder.

        avibe-only: a turn with no workbench session id (IM / CLI) has no Stop
        control and no sink, so this is a no-op there — the gate + outbound
        chokepoint still deliver the reply. Returns ``True`` when a turn was
        registered.
        """
        if self.controller is None:
            return False
        session_id = self.controller._session_id_from_context(context)
        if not session_id:
            return False
        session_key = resolve_turn_sink_key(self.controller, context)
        # Defensive: ``begin_agent_initiated_turn`` only opens on a free gate, so a
        # turn shouldn't already be tracked/streaming — but never clobber one.
        if session_id in self.in_flight or self.get_turn_sink(session_key) is not None:
            return False
        from core.inbox_events import bus

        payload = getattr(context, "platform_specific", None) or {}
        turn_token = str(payload.get("turn_token") or delivery_store.new_turn_id())
        if context.platform_specific is None:
            context.platform_specific = {}
        context.platform_specific["turn_token"] = turn_token
        engine = self._sqlite_engine()
        durable_schema = self._durable_schema_available()
        with engine.connect() as conn:
            session_exists = durable_schema and (
                conn.execute(
                    select(agent_sessions.c.id).where(agent_sessions.c.id == session_id)
                ).scalar_one_or_none()
                is not None
            )
        durable_turn_registered = False
        materialized_delivery_id: str | None = None
        if session_exists:
            backend = self._context_backend(context)
            with self._runtime_start_owner(session_id, backend) as start_owner, run_update_event_transaction(engine) as conn:
                reserve_write_lock(conn)
                durable = delivery_store.get_turn(conn, turn_token)
                if durable is None:
                    if delivery_store.active_turn(conn, session_id) is not None:
                        return False
                    session_row = conn.execute(
                        select(
                            agent_sessions.c.scope_id,
                            agent_sessions.c.status,
                        ).where(agent_sessions.c.id == session_id)
                    ).mappings().one()
                    if session_row["status"] != "active":
                        return False
                    from core.input_admission import (
                        InputEnvelope,
                        InputProvenance,
                        InputSender,
                        admit_input,
                    )

                    delivery_id = delivery_store.new_delivery_id()
                    language = self._controller_language()
                    trigger_text = str(
                        payload.get("agent_initiated_trigger_text")
                        or i18n_t("harness.agentInitiatedContinuation", language)
                    )
                    delivery = admit_input(
                        conn,
                        InputEnvelope(
                            session_id=session_id,
                            scope_id=session_row["scope_id"],
                            sender=InputSender("harness"),
                            # This durable row owns the backend-started Turn for
                            # Stop/FSM/history, but it is not a user instruction
                            # and must not render as a chat bubble.
                            kind="agent_initiated",
                            provenance=InputProvenance(
                                source="agent_initiated", origin="harness"
                            ),
                            text=trigger_text,
                            metadata={
                                "source": "agent_initiated",
                                "runtime_key": payload.get("agent_runtime_turn_key"),
                            },
                        ),
                        delivery_id=delivery_id,
                        history={
                            "kind": "admission",
                            "turn_id": turn_token,
                            "outcome": "backend_initiated",
                        },
                    ).delivery
                    claimed = self._claim_start_batch(
                        conn,
                        owner=start_owner,
                        turn_id=turn_token,
                        session_id=session_id,
                        backend=backend,
                        deliveries=[delivery],
                        dispatch_text="",
                        already_running=True,
                    )
                    if claimed is None:
                        return False
                    if backend != "vibey":
                        delivery_store.speak_as_before(conn, turn_token, payload)
                    durable = delivery_store.get_turn(conn, turn_token)
                if durable is None:
                    return False
                bound = delivery_store.bind_native_start(
                    conn,
                    turn_token,
                    expected_version=int(durable["version"]),
                    runtime_key=str(payload.get("agent_runtime_turn_key") or "agent-initiated"),
                    runtime_turn_id=str(payload.get("agent_runtime_turn_token") or "agent-initiated"),
                    native_turn_id=None,
                )
                durable_turn_registered = bound is not None
                if bound is not None:
                    materialized = delivery_store.materialize_start_acceptance(
                        conn,
                        turn_id=turn_token,
                        evidence={"kind": "backend_initiated_output"},
                    )
                    if not materialized:
                        raise RuntimeError(
                            "agent-initiated Turn could not materialize its trigger Delivery"
                        )
                    materialized_delivery_id = str(
                        materialized[0].get("message_id") or materialized[0]["id"]
                    )
            if not durable_turn_registered:
                return False
            if materialized_delivery_id:
                context.message_id = materialized_delivery_id
                self._publish_materialized_delivery_sync(materialized_delivery_id, *materialized[0].get('_successors', ()))
        done = asyncio.Event()
        self.register_turn_sink(
            session_key,
            on_chunk=self._noop_chunk,
            done_event=done,
            turn_token=turn_token,
            context=context,
        )

        async def _holder() -> None:
            cancelled = False
            durable_terminal_result: dict[str, Any] = {}
            try:
                await done.wait()
            except asyncio.CancelledError:
                cancelled = True
                raise
            finally:
                current = self.in_flight.get(session_id)
                if current is not None and current.task is asyncio.current_task():
                    current.finishing = True
                    self._close_turn_computer_use_admission(current)
                await self._join_pending_native_start(turn_token)
                await self._join_terminal_cleanup(turn_token)
                sink = self.get_turn_sink(session_key)
                settled_by = str((sink or {}).get("settled_by") or "")
                current = self.in_flight.get(session_id)
                turn = (
                    current
                    if current is not None
                    and current.task is asyncio.current_task()
                    else None
                )
                effective_settled_by = (
                    (turn.cancel_settled_by if turn is not None else None)
                    or SETTLED_BY_STOPPED
                    if cancelled
                    else settled_by
                )
                terminal_evidence = (sink or {}).get("terminal_evidence")
                self.pop_turn_sink(session_key, done)
                terminal_is_error = bool(
                    turn is not None and turn.terminal_is_error
                )
                cancel_defers_queue_resume = bool(
                    turn is not None and turn.cancel_defers_queue_resume
                )
                queue_resume_deferred = bool(
                    cancel_defers_queue_resume
                    or effective_settled_by == SETTLED_BY_RESTARTED
                )
                if durable_turn_registered:
                    try:
                        durable_terminal_result = await self._terminalize_durable_turn_async(
                            turn_token,
                            (
                                "failed"
                                if effective_settled_by == SETTLED_BY_RESTARTED
                                else self._durable_terminal_outcome(
                                    is_error=terminal_is_error,
                                    settled_by=effective_settled_by or None,
                                )
                            ),
                            settled_by=(
                                effective_settled_by or SETTLED_BY_TERMINAL_RESULT
                            ),
                            evidence_kind=(
                                "service_shutdown"
                                if effective_settled_by == SETTLED_BY_RESTARTED
                                else "agent_initiated_terminal"
                            ),
                            evidence=(
                                dict(terminal_evidence)
                                if isinstance(terminal_evidence, dict)
                                else None
                            ),
                            resume_successors=not queue_resume_deferred,
                            suppress_cancel_rearm=True,
                        )
                        if durable_terminal_result.get("contended") or durable_terminal_result.get("completion_pending"):
                            durable_terminal_result = await self._join_terminal_cleanup(turn_token)
                        if queue_resume_deferred:
                            durable_terminal_result["defer_queue_resume"] = True
                    except Exception:
                        logger.exception(
                            "agent-initiated durable terminal reconciliation deferred "
                            "for Turn=%s",
                            turn_token,
                        )
                        durable_terminal_result = {"defer_queue_resume": True}
                if turn is not None:
                    browser = getattr(self, "browser_channel", None)
                    if browser is not None:
                        from core.caller_context import CallerContext

                        await self._run_browser_hook(browser.finish_turn, CallerContext(session_id, turn_id=turn_token))
                    if self.in_flight.get(session_id) is turn:
                        self.in_flight.pop(session_id, None)
                    # After the terminal write, so its session.status precedes
                    # turn.end (#2735).
                    bus.publish(
                        "turn.end",
                        _turn_event_payload(session_id, turn_token),
                    )
                should_flush = not (
                    queue_resume_deferred
                    or bool(durable_terminal_result.get("defer_queue_resume"))
                )
                if should_flush:
                    try:
                        if durable_turn_registered:
                            await self._resume_post_terminal(session_id)
                        else:
                            await self.flush_queue(session_id)
                    except Exception:
                        logger.debug("agent-initiated turn: queue resume failed", exc_info=True)
                elif (
                    durable_turn_registered
                    and not cancel_defers_queue_resume
                    and effective_settled_by != SETTLED_BY_RESTARTED
                ):
                    await self._resume_linked_control_successor(
                        session_id,
                        turn_token,
                    )

        try:
            task = asyncio.create_task(_holder(), name="agent-initiated-turn-holder")
        except RuntimeError:
            # No running loop (sync test/stub context): can't hold the turn open —
            # roll the sink back so it doesn't leak, and skip FSM registration.
            self.pop_turn_sink(session_key, done)
            return False
        if monitor := getattr(self.controller, 'folder_monitor', None):
            monitor.check_later(task, session_id)
        self.in_flight[session_id] = Turn(
            task=task,
            context=context,
            started_at=_utc_now_iso(),
            logical_turn_id=turn_token,
        )
        bus.publish(
            "turn.start",
            _turn_event_payload(session_id, turn_token),
        )
        if self._pop_context_flag(context, _SHOW_CHECKPOINT_DEFERRED_START_KEY):
            self._begin_show_checkpoint(context)
        return True

    def is_active_emit(self, context: "MessageContext") -> bool:
        """Whether an emit belongs to the live turn (not a superseded one). Fail-open
        when there's no sink registry / no live sink (non-streaming turns still
        settle), else apply the one token rule. Centralizes the old
        ``ConsolidatedMessageDispatcher._is_active_turn``."""
        get_sink = getattr(self.controller, "get_turn_sink", None)
        if not callable(get_sink):
            return True
        try:
            sink = get_sink(resolve_turn_sink_key(self.controller, context))
        except Exception:
            return True
        if sink is None:
            return True
        return emit_matches_active_turn(sink, context)

    # --- the live streaming turn sink (owned here; Controller delegates) ----------

    @staticmethod
    def _turn_sink_identity(context: Optional["MessageContext"]) -> dict[str, Any]:
        raw_spec = getattr(context, "platform_specific", None) or {}
        spec = raw_spec if isinstance(raw_spec, dict) else {}
        target = spec.get("agent_session_target")
        target = target if isinstance(target, dict) else {}
        agent_session_id = str(spec.get("agent_session_id") or target.get("id") or "").strip()
        backend_base_session_id = str(
            spec.get("backend_base_session_id")
            or target.get("session_anchor")
            or ""
        ).strip()
        identity: dict[str, Any] = {
            "agent_session_id": agent_session_id,
            "backend_base_session_id": backend_base_session_id,
        }
        task_trigger_kind = str(spec.get("task_trigger_kind") or "").strip()
        if task_trigger_kind:
            identity["task_trigger_kind"] = task_trigger_kind
        task_execution_id = str(spec.get("task_execution_id") or "").strip()
        if task_execution_id:
            identity["task_execution_id"] = task_execution_id
        accepted_run_ids = spec.get("accepted_agent_run_ids")
        if isinstance(accepted_run_ids, list):
            identity["accepted_agent_run_ids"] = list(accepted_run_ids)
        return identity

    def register_turn_sink(self, session_key: str, *, on_chunk, done_event, turn_token=None, context=None) -> None:
        if session_key in self.active_turn_sinks:
            # dispatch_turn serializes streaming turns per session, so this should not
            # happen; if it does, keep the in-flight turn's sink rather than clobbering
            # it (replacing it once let a stale result satisfy a replacement sink).
            logger.warning("Ignoring duplicate turn sink registration for %s", session_key)
            return
        # turn_token correlates emits to this exact turn so a late straggler from a
        # superseded turn (same session key) is dropped in _stream_chunk.
        identity = self._turn_sink_identity(context)
        self.active_turn_sinks[session_key] = {
            "on_chunk": on_chunk,
            "done_event": done_event,
            "turn_token": turn_token,
            **identity,
        }

    def pop_turn_sink(self, session_key: str, done_event=None) -> None:
        # Identity-guarded: only remove the sink THIS turn registered. A concurrent /
        # retried turn may have replaced it (same session key, different done_event);
        # the older turn's cleanup must not evict the newer turn's sink. done_event=None
        # pops unconditionally (non-streaming / legacy callers).
        sink = self.active_turn_sinks.get(session_key)
        if sink is None:
            return
        if done_event is not None and sink.get("done_event") is not done_event:
            return
        self.active_turn_sinks.pop(session_key, None)

    def get_turn_sink(self, session_key: str) -> Optional[dict]:
        return self.active_turn_sinks.get(session_key)

    @staticmethod
    def _sink_identity_matches(
        sink: dict,
        *,
        agent_session_id: Optional[str],
        backend_base_session_id: Optional[str],
    ) -> bool:
        expected_session = str(agent_session_id or "").strip()
        expected_base = str(backend_base_session_id or "").strip()
        if expected_session and sink.get("agent_session_id") != expected_session:
            return False
        if expected_base and sink.get("backend_base_session_id") != expected_base:
            return False
        return True

    def bind_context_to_turn_sink(
        self,
        context: "MessageContext",
        *,
        agent_session_id: Optional[str] = None,
        backend_base_session_id: Optional[str] = None,
    ) -> Optional[dict]:
        """Stamp the live sink's token onto an external stop context.

        Running-tab End may stop an agent-run turn from outside the original
        dispatch context. Rebuild the context to the same session key, require the
        registered sink's session/base identity to match the clicked row, then copy
        that sink's token so the backend's silent terminal result satisfies the
        normal active-turn guard. The returned binding can be used as an
        identity-guarded fallback if the backend stops without emitting.
        """
        if self.controller is None:
            return None
        try:
            session_key = resolve_turn_sink_key(self.controller, context)
        except Exception:
            logger.debug("turn sink bind: failed to derive session key", exc_info=True)
            return None
        sink = self.active_turn_sinks.get(session_key)
        if sink is None:
            return None
        if not self._sink_identity_matches(
            sink,
            agent_session_id=agent_session_id,
            backend_base_session_id=backend_base_session_id,
        ):
            return None
        token = sink.get("turn_token")
        attribution_keys = (
            "task_trigger_kind",
            "task_execution_id",
            "accepted_agent_run_ids",
        )
        if token or any(key in sink for key in attribution_keys):
            if context.platform_specific is None:
                context.platform_specific = {}
        if token:
            context.platform_specific["turn_token"] = token
        for key in attribution_keys:
            if key not in sink:
                continue
            value = sink[key]
            if isinstance(value, dict):
                copied_value = dict(value)
                execution_ids = copied_value.get("execution_ids")
                if isinstance(execution_ids, list):
                    copied_value["execution_ids"] = list(execution_ids)
                value = copied_value
            elif isinstance(value, list):
                value = list(value)
            context.platform_specific[key] = value
        return {
            "session_key": session_key,
            "sink": sink,
            "done_event": sink.get("done_event"),
            "turn_token": token,
        }

    def settle_bound_turn_sink(self, binding: Optional[dict]) -> bool:
        """Settle the same sink returned by ``bind_context_to_turn_sink``.

        This is a fallback for stop paths that successfully interrupt a backend
        but do not emit a terminal result. It only releases the dispatch waiter;
        run completion is still owned by the backend's terminal emit when one
        arrives, and the bound stop context carries the original agent-run
        attribution so that emit records the run terminal. The identity guard is
        intentionally object-based so a late stop cannot complete a newer sink
        registered under the same session key.

        Ordering against a real terminal result is resolved by precedence, not by
        timing luck. A terminal that lands *before* this call finds ``done`` already
        set and we bail out, leaving ``settled_by="terminal_result"`` so the run
        settles from its true result. A terminal that lands *after* the stop was
        acknowledged cannot take the reason back — the dispatcher refuses to overwrite
        a recorded ``stopped`` — so this run is always settled through the ``canceled``
        mapping (``SETTLEMENT_TERMINAL_STATUS``). Whether ``canceled`` reaches the row
        is then ordinary first-writer-wins: both writers are scoped to
        ``queued|running``, so if the result's own row write got there first the run
        keeps ``succeeded``. That is deliberate rather than lossy — the backend really
        did finish, its text is recorded in the run's outputs either way, and forcing
        ``canceled`` over an existing terminal status would mean breaking the single
        guarantee every other settlement path relies on.
        """
        if not isinstance(binding, dict):
            return False
        session_key = binding.get("session_key")
        sink = binding.get("sink")
        if not session_key or self.active_turn_sinks.get(session_key) is not sink:
            return False
        done = sink.get("done_event") if isinstance(sink, dict) else None
        if done is None or done is not binding.get("done_event"):
            return False
        token = binding.get("turn_token")
        if token is not None and sink.get("turn_token") != token:
            return False
        is_set = getattr(done, "is_set", None)
        if callable(is_set) and is_set():
            return False
        # A stop that interrupted the backend without a terminal result: record it so
        # ``dispatch_turn``'s caller settles the run instead of leaving it ``running``
        # forever. ``setdefault`` keeps an already-recorded real terminal result.
        sink.setdefault("settled_by", SETTLED_BY_STOPPED)
        done.set()
        return True

    # --- boot / restore edge transitions -----------------------------------------

    @staticmethod
    def reset_legacy_ownerless_status() -> None:
        """Reset only legacy running projections with no durable Turn owner."""
        try:
            engine = get_cached_sqlite_engine()
            with engine.begin() as conn:
                reserve_write_lock(conn)
                live = select(session_turn_rows.c.session_id).where(
                    session_turn_rows.c.state.in_(delivery_store.TURN_OWNER_STATES)
                )
                result = conn.execute(
                    update(agent_sessions)
                    .where(agent_sessions.c.agent_status == "running")
                    .where(agent_sessions.c.visibility != "topic")
                    .where(~agent_sessions.c.id.in_(live))
                    .values(agent_status="idle")
                )
                reset = result.rowcount or 0
            if reset:
                logger.info(
                    "Reset %s ownerless 'running' agent session(s) to idle on startup",
                    reset,
                )
        except Exception:
            logger.debug("agent_status startup reset failed", exc_info=True)

    def restore_running(self, session_id: Optional[str]) -> None:
        """Restore the status projection for pre-durable OpenCode polls only.

        Durable owners are reconciled once, after every backend identity has been
        restored.  This callback runs while OpenCode is still rebuilding its maps,
        so it must never start durable reconciliation itself.
        """
        if not session_id or self.controller is None:
            return
        if not self._durable_schema_available():
            self.controller.set_agent_status(session_id, "running")
            return
        try:
            with self._sqlite_engine().connect() as conn:
                has_history = delivery_store.session_has_turn_history(conn, session_id)
        except Exception:
            logger.debug(
                "could not inspect durable Turn history for restored poll %s",
                session_id,
                exc_info=True,
            )
            return
        if not has_history:
            self.controller.set_agent_status(session_id, "running")
