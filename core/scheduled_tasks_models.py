"""Domain models, constants, target resolvers, and helpers for scheduled tasks.

Shared test-patchable seams (``datetime``, ``_utc_now_iso``, ``paths``,
``_path_signature``, ``resolve_session_id_target``, ``SQLiteBackgroundTaskStore``,
``create_sqlite_engine``, ``i18n_t``) are resolved dynamically via
``core.scheduled_tasks`` when loaded so existing monkeypatches on
``core.scheduled_tasks`` remain effective without circular imports.
"""

from __future__ import annotations

import logging
import sys
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from typing import TYPE_CHECKING, Any, Dict, Mapping, NamedTuple, Optional
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from config import paths
from config.json_time import json_loads as _json_loads
from config.platform_registry import PLATFORM_REGISTRY
from config.v2_settings import split_thread_native_id
from core.delivery_evidence import (
    ACK_EVIDENCE_DELIVERY_ONLY,
    ACK_EVIDENCE_RECEIPT,
    DeliveryEvidence,
)
from core.message_context import (
    build_thread_session_anchor,
    resolve_context_platform,
    resolve_context_thread_id,
    thread_id_from_session_anchor,
)
from core.runtime_activation import RuntimeActivationIdentity
from core.runtime_work import OUTAGE_RECHECK_SECONDS
from modules.im import MessageContext
from storage.agent_session_rows import reserve_write_lock, session_is_runtime_owned
from storage.background import (
    COMMAND_SNAPSHOT_METADATA_KEY,
    SQLiteBackgroundTaskStore,
    failure_owner_session_id,
    is_watch_failure_report,
)
from storage.db import create_sqlite_engine
from storage.models import agent_sessions, scopes
from storage.session_delegations import turn_took_person_input
from vibe.i18n import t as i18n_t

if TYPE_CHECKING:
    from core.task_execution_store import TaskExecutionStore

logger = logging.getLogger(__name__)


def _st_attr(name: str, default: Any) -> Any:
    """Resolve a module-level seam dynamically via ``core.scheduled_tasks`` when loaded."""

    mod = sys.modules.get("core.scheduled_tasks")
    if mod is None:
        return default
    return getattr(mod, name, default)


AGENT_RUN_DELIVERY_STEER = "steer"
AGENT_RUN_DELIVERY_QUEUE = "queue"
LEGACY_AGENT_RUN_DELIVERY_SEND_NOW = "send_now"
AGENT_RUN_DELIVERY_INTENTS = frozenset(
    {
        AGENT_RUN_DELIVERY_STEER,
        AGENT_RUN_DELIVERY_QUEUE,
    }
)
AGENT_RUN_DELIVERY_INTENT_METADATA_KEY = "delivery_intent"
AGENT_RUN_DELIVERY_OUTCOME_METADATA_KEY = "delivery_outcome"
AGENT_RUN_CLOSE_AFTER_METADATA_KEY = "close_after"
#: Legacy rows without a mode return their final reply; new Agent Runs use the internal
#: failure-only route, so a run that fails, is canceled, or is interrupted still tells its sender.
AGENT_RUN_CALLBACK_MODE_METADATA_KEY = "callback_mode"
AGENT_RUN_CALLBACK_FAILURE_ONLY = "failure"
#: A new Agent Run may suppress the accepted delegation projection and its read receipt.
AGENT_RUN_NO_REPLY_METADATA_KEY = "no_reply"
FAILURE_CODE_SESSION_TURN_GATE_UNAVAILABLE = "session_turn_gate_unavailable"
SESSION_TURN_GATE_UNAVAILABLE_I18N_KEY = "harness.run.sessionTurnGateUnavailable"


def _publish_task_definitions_updated() -> None:
    try:
        from core.inbox_events import publish_definitions_updated

        publish_definitions_updated(definition_type="scheduled")
    except Exception:
        logger.debug("scheduled definition wake failed", exc_info=True)


class _ScopeAgentTarget(NamedTuple):
    agent_name: Optional[str]


class _ClaimedRequestBackendResolution(NamedTuple):
    authoritative: bool
    backend: str = ""


def _utc_now_iso() -> str:
    return _st_attr("datetime", datetime).now(timezone.utc).isoformat()


def _current_utc_now_iso() -> str:
    return _st_attr("_utc_now_iso", _utc_now_iso)()


def _adopt_delivery_evidence(target: DeliveryEvidence, source: DeliveryEvidence) -> None:
    """Copy one ladder rung's evidence onto the object the caller holds.

    The owed-notice drain hands ``_emit_failure_notice`` a single
    ``DeliveryEvidence`` and then reads it back, but a LADDER needs one per rung:
    ``delivered`` is a latch, so evidence shared across rungs cannot say which rung
    proved what. The walk therefore builds its own per rung and copies the decisive
    one out here, by field rather than by rebinding — the caller's reference is the
    contract.
    """

    target.delivered_id = source.delivered_id
    target.persisted_row = source.persisted_row
    target.send_returned = source.send_returned
    target.error = source.error
    target.error_stage = source.error_stage


#: How much of a failing command's stderr may ride the one-line error text. The full
#: stream is on the run row; this is only the hint the CLI list and the notice show.
_COMMAND_ERROR_DETAIL_MAX_CHARS = 200


def _last_nonempty_line(text: Optional[str]) -> str:
    """The LAST non-empty stderr line, trimmed -- the usual place the cause is.

    A failing command's stderr commonly ends with the sentence that explains the
    failure (a traceback's exception line, a shell's "command not found"), while the
    first lines are warnings and progress noise.
    """

    for line in reversed((text or "").splitlines()):
        stripped = line.strip()
        if stripped:
            return stripped[:_COMMAND_ERROR_DETAIL_MAX_CHARS]
    return ""


def _format_seconds(seconds: float) -> str:
    """A duration as the user wrote it: ``3600``, ``0.5``, ``1.9``.

    ``--timeout`` is a float, so ``int()`` was not rounding, it was DELETING the value
    for every sub-second limit: ``--timeout 0.5`` reported "timed out after 0
    second(s)", a sentence that describes an impossible event and hides the actual
    setting the user has to change.
    """

    value = float(seconds)
    return str(int(value)) if value.is_integer() else f"{value:g}"


def normalize_agent_run_delivery_intent(value: Any) -> str:
    """Return the durable Agent Run delivery intent or reject an unknown value."""

    from core.message_priority import normalize_delivery_intent

    normalized = normalize_delivery_intent(value or AGENT_RUN_DELIVERY_STEER)
    if normalized not in AGENT_RUN_DELIVERY_INTENTS:
        raise ValueError(f"unsupported Agent Run delivery intent: {normalized}")
    return normalized


_PathSignature = tuple[int, int, int]
_DirectoryEntrySignature = tuple[tuple[str, Optional[_PathSignature]], ...]


def _path_signature(path: Path) -> Optional[_PathSignature]:
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    return (stat.st_mtime_ns, stat.st_size, stat.st_ino)


def _directory_entry_signature(path: Path) -> _DirectoryEntrySignature:
    path_sig = _st_attr("_path_signature", _path_signature)
    return tuple(
        (entry.name, path_sig(entry))
        for entry in sorted(path.glob("*.json"), key=lambda candidate: candidate.name)
    )


def _run_file_state_for_status(status: Optional[str]) -> Optional[str]:
    if status in {None, ""}:
        return None
    return {
        "queued": "pending",
        "pending": "pending",
        "running": "processing",
        "processing": "processing",
        "succeeded": "completed",
        "failed": "completed",
        "completed": "completed",
        "canceled": "completed",
        "cancelled": "completed",
    }.get(status, status)


def _normalize_requested_run_status(status: Optional[str]) -> Optional[str]:
    if status in {None, ""}:
        return None
    return {
        "pending": "queued",
        "processing": "running",
        "completed": "succeeded",
    }.get(status, status)


def _normalize_file_run_status(payload: dict[str, Any], state: str) -> str:
    raw_status = str(payload.get("status") or "").strip()
    if raw_status in {"queued", "running", "succeeded", "failed", "canceled", "cancelled"}:
        if raw_status == "cancelled":
            return "canceled"
        return raw_status
    if state == "pending":
        return "queued"
    if state == "processing":
        return "running"
    if state == "completed":
        if payload.get("ok") is False or payload.get("error"):
            return "failed"
        return "succeeded"
    return raw_status or state


TERMINAL_RUN_STATUSES = {"succeeded", "failed", "canceled"}


#: The scope types a SESSION KEY may name. A session key addresses a conversation,
#: so it is narrower than a scope id on purpose.
SESSION_KEY_SCOPE_TYPES = frozenset({"channel", "user"})
#: The scope types a SCOPE ID may name — the same two plus the workbench's
#: ``project``, which is not a conversation and cannot carry a thread.
SCOPE_ID_SCOPE_TYPES = frozenset({"channel", "user", "project"})
#: Every scope type a failure-notice delivery target can carry, because ``_add``
#: builds every rung through exactly those two parsers and neither admits anything
#: else. One of the two axes of ``LADDER_ACK_SOURCES`` below, named here rather
#: than spelled inline in the parsers so the acknowledgement policy can be checked
#: against the real vocabulary instead of a hand-copied echo of it.
LADDER_SCOPE_TYPES = SESSION_KEY_SCOPE_TYPES | SCOPE_ID_SCOPE_TYPES


@dataclass(frozen=True)
class ParsedSessionKey:
    platform: str
    scope_type: str
    scope_id: str
    thread_id: Optional[str] = None

    @property
    def session_scope(self) -> str:
        return f"{self.platform}::{self.scope_type}::{self.scope_id}"

    @property
    def is_dm(self) -> bool:
        return self.scope_type == "user"

    def to_key(self, *, include_thread: bool = True) -> str:
        base = f"{self.platform}::{self.scope_type}::{self.scope_id}"
        if include_thread and self.thread_id:
            return f"{base}::thread::{self.thread_id}"
        return base


def parse_session_key(value: str) -> ParsedSessionKey:
    raw = (value or "").strip()
    parts = raw.split("::") if raw else []
    if len(parts) not in {3, 5}:
        raise ValueError("session key must be '<platform>::<channel|user>::<id>[::thread::<thread_id>]'")

    platform, scope_type, scope_id = parts[:3]
    if not platform or not scope_id:
        raise ValueError("session key platform and scope id are required")
    if scope_type not in SESSION_KEY_SCOPE_TYPES:
        raise ValueError("session key scope type must be 'channel' or 'user'")

    thread_id: Optional[str] = None
    if len(parts) == 5:
        if parts[3] != "thread" or not parts[4]:
            raise ValueError("session key thread segment must be '::thread::<thread_id>'")
        thread_id = parts[4]

    return ParsedSessionKey(
        platform=platform,
        scope_type=scope_type,
        scope_id=scope_id,
        thread_id=thread_id,
    )


def parse_scope_id(value: str) -> ParsedSessionKey:
    raw = (value or "").strip()
    parts = raw.split("::") if raw else []
    if len(parts) != 3:
        raise ValueError("scope id must be '<platform>::<scope_type>::<native_id>'")

    platform, scope_type, native_id = parts
    if not platform or not scope_type or not native_id:
        raise ValueError("scope id platform, scope type, and native id are required")
    if scope_type not in SCOPE_ID_SCOPE_TYPES:
        raise ValueError("scope id scope type must be 'channel', 'user', or 'project'")

    return ParsedSessionKey(
        platform=platform,
        scope_type=scope_type,
        scope_id=native_id,
        thread_id=None,
    )


# --- the failure-notice ladder's target x acknowledgement policy -------------
#
# WHICH evidence is allowed to acknowledge an owed failure notice depends on WHAT
# was addressed, and getting that wrong in the permissive direction is the worst
# outcome the drain has: a notice marked ``sent`` with nothing durable behind it is
# lost forever, which is strictly worse than the visible dead letter it replaces.
#
# It was three separate review findings before it was a table — an ``avibe``
# special case bolted onto a boolean, which answered for the target classes anyone
# had thought about and fell through to the permissive branch for the rest. So the
# policy is ENUMERATED over the two axes a target actually has, the lookup is
# TOTAL, and the answer for a class nobody declared is the strict one.

#: The transport returned an id that the PLATFORM minted, so the id itself is proof
#: a person was told; re-sending because the bookkeeping write failed afterwards
#: would spam a notice that already arrived. A persisted receipt is admitted too —
#: it is the same claim, only stronger.
ACK_SOURCE_NATIVE_DELIVERY_ID = "native_delivery_id"
#: Only a durable ``messages`` row acknowledges. For the workbench that is not
#: strictness for its own sake, it is what delivery MEANS: the inbox reads rows, an
#: SSE fan-out with no browser attached reaches nobody, and
#: ``AvibeBot.send_message`` mints and returns a synthetic ``msg_<hex>`` id
#: unconditionally — no subscriber required and nothing persisted. Its id therefore
#: proves nothing at all. Includes the dedup receipt: the duplicate short-circuit
#: reports the row it FOUND (``persist_agent_message`` already committed it before
#: the crash), which is the strongest receipt there is, so a crash-then-retry on a
#: workbench rung acknowledges instead of re-sending forever.
ACK_SOURCE_PERSISTED_RECEIPT = "persisted_receipt"

#: Which ``DeliveryEvidence.ack_evidence`` values each source admits. Spelled as
#: sets rather than as a comparison so a third evidence strength cannot be added
#: without deciding, per source, whether it acknowledges.
ACK_EVIDENCE_BY_ACK_SOURCE: Mapping[str, frozenset[str]] = MappingProxyType(
    {
        ACK_SOURCE_NATIVE_DELIVERY_ID: frozenset(
            {ACK_EVIDENCE_RECEIPT, ACK_EVIDENCE_DELIVERY_ONLY}
        ),
        ACK_SOURCE_PERSISTED_RECEIPT: frozenset({ACK_EVIDENCE_RECEIPT}),
    }
)

#: The platform-kind of a target naming a platform the registry does not know. A
#: deliver key is a free string and ``parse_session_key`` does not check it against
#: the registry, so this class is reachable and needs a name rather than an
#: accident.
LADDER_PLATFORM_KIND_UNREGISTERED = "unregistered"

#: THE policy: one row per (platform kind, scope type) a ladder target can be.
#: ``PLATFORM_REGISTRY``'s ``kind`` is the axis, not the platform id, so a new IM
#: transport inherits the IM answer instead of needing a row of its own — and a new
#: KIND (a transport that is neither, say a future cloud relay) does need one, and
#: ``test_every_ladder_target_class_declares_its_acknowledgement_source`` fails
#: until it gets one.
#:
#: THE TRUST BOUNDARY THAT MAKES THAT SAFE, stated because it is a premise this table
#: cannot check for itself: ``kind == "im"`` means the id a send RETURNS was minted by
#: a platform that reached a person. That is what entitles the two ``im`` conversation
#: rows below to acknowledge on a delivery id alone. A transport that mints its own id
#: locally does not qualify, however IM-shaped it looks — the workbench is exactly that
#: case (``AvibeBot.send_message`` returns a synthetic ``msg_<hex>`` unconditionally),
#: which is why it has a kind of its own rather than a platform-id exception here.
#: ``PlatformDescriptor.kind`` has no default, so a transport cannot enter the
#: registry without stating its kind and silently take the permissive rows; the table's
#: totality alone would not notice, because the kind axis would be unchanged.
LADDER_ACK_SOURCES: Mapping[tuple[str, str], str] = MappingProxyType(
    {
        # A real IM conversation: the send id came from Slack/Discord/Telegram/
        # Lark/WeChat, so it is evidence the user was told.
        ("im", "channel"): ACK_SOURCE_NATIVE_DELIVERY_ID,
        ("im", "user"): ACK_SOURCE_NATIVE_DELIVERY_ID,
        # An IM platform with a ``project`` scope is not a conversation — the id is
        # an internal scope row, not a native channel — so a returned id does not
        # locate a person. Reachable through a hand-written ``deliver_key`` or
        # creator scope, and receipt-gated rather than trusted.
        ("im", "project"): ACK_SOURCE_PERSISTED_RECEIPT,
        # The workbench, uniformly, for every scope type: the reason is the
        # TRANSPORT (a synthetic id minted whether or not anything landed), not the
        # scope shape, so ``avibe::user::…`` from a workbench creator's provenance
        # is exactly as unproven as ``avibe::project::…``.
        ("workbench", "channel"): ACK_SOURCE_PERSISTED_RECEIPT,
        ("workbench", "user"): ACK_SOURCE_PERSISTED_RECEIPT,
        ("workbench", "project"): ACK_SOURCE_PERSISTED_RECEIPT,
        # A platform the registry has never heard of: nothing is known about what
        # its send id means, so nothing is assumed.
        (LADDER_PLATFORM_KIND_UNREGISTERED, "channel"): ACK_SOURCE_PERSISTED_RECEIPT,
        (LADDER_PLATFORM_KIND_UNREGISTERED, "user"): ACK_SOURCE_PERSISTED_RECEIPT,
        (LADDER_PLATFORM_KIND_UNREGISTERED, "project"): ACK_SOURCE_PERSISTED_RECEIPT,
    }
)

#: The answer for a target class the table does not name. Deliberately the STRICT
#: source: an undeclared class that acked on a send id would lose the notice
#: permanently, while one that demands a receipt it cannot produce retries and then
#: dead-letters — visibly, with ``last_error``, the health badge and
#: ``vibe task show`` all still reporting the failure.
UNDECLARED_LADDER_ACK_SOURCE = ACK_SOURCE_PERSISTED_RECEIPT


def failure_notice_target_class(target: ParsedSessionKey) -> tuple[str, str]:
    """Which enumerated class this ladder target belongs to.

    Total by construction: an unregistered platform gets a named kind, and
    ``scope_type`` comes from a parser whose vocabulary is ``LADDER_SCOPE_TYPES``.
    """

    descriptor = _st_attr("PLATFORM_REGISTRY", PLATFORM_REGISTRY).get(target.platform)
    kind = descriptor.kind if descriptor is not None else LADDER_PLATFORM_KIND_UNREGISTERED
    return (kind, target.scope_type)


def failure_notice_ack_source(target: ParsedSessionKey) -> str:
    """The one evidence source that may acknowledge a notice sent to *target*."""

    return _st_attr("LADDER_ACK_SOURCES", LADDER_ACK_SOURCES).get(
        failure_notice_target_class(target),
        _st_attr("UNDECLARED_LADDER_ACK_SOURCE", UNDECLARED_LADDER_ACK_SOURCE),
    )


def session_anchor_for_target(target: ParsedSessionKey) -> str:
    if target.thread_id:
        return build_thread_session_anchor(target.platform, target.scope_id, target.thread_id)
    return f"{target.platform}_{target.scope_id}"


@dataclass(frozen=True)
class ResolvedSessionIdTarget:
    session_id: str
    session_key: ParsedSessionKey
    agent_backend: str
    agent_variant: str
    native_session_id: str
    scope_id: Optional[str] = None
    visibility: str = "foreground"
    agent_id: Optional[str] = None
    agent_name: Optional[str] = None
    model: Optional[str] = None
    reasoning_effort: Optional[str] = None
    workdir: Optional[str] = None
    session_anchor: Optional[str] = None
    metadata: Optional[dict[str, Any]] = None
    suppress_delivery: bool = False


@dataclass(frozen=True)
class TaskExecutionResult:
    error: Optional[str]
    session_key: str
    session_id: Optional[str]
    failure_code: Optional[str] = None
    complete_on_return: bool = True
    reconcile_delivery_on_return: bool = False
    #: Command-task outcome facts, all ``None`` for a message task. They ride the
    #: result rather than being written by the executor so the run row's terminal
    #: write stays a single guarded statement in ``complete()``.
    exit_code: Optional[int] = None
    stdout: Optional[str] = None
    stderr: Optional[str] = None
    timed_out: Optional[bool] = None
    #: The Agent turn a failed ``--on-failure agent`` command fire queued, already
    #: durable when this is set. It rides the run row's metadata so the settle that
    #: transitions the run also records that its failure has a REPORT, which is what
    #: suppresses the owed failure notice for the same failure.
    escalation_run_id: Optional[str] = None
    # Persistence failed after the command finished, not a command failure. The
    # terminal ledger keeps the outcome and reconciliation retries its projection.
    definition_projection_error: Optional[str] = None
    pending_definition_stamp: Optional[dict[str, Any]] = None


@dataclass(frozen=True)
class _PendingClaimedTerminal:
    request: TaskExecutionRequest
    outcome: dict[str, Any]
    project_definition: bool
    lock_key: Optional[str]
    projected_status: Optional[str] = None
    definition_stamp: Optional[dict[str, Any]] = None
    reconcile_delivery: bool = False
    recover_queue: bool = False


#: Allow late native acceptance to settle without holding a Run return forever.
_CALLBACK_INPUT_WAIT = timedelta(minutes=1)
# Readiness is advisory; recheck held notices without occupying the Session's scan partition.
_FAILURE_NOTICE_RECHECK_SECONDS = OUTAGE_RECHECK_SECONDS
_OUTAGE_SUMMARY_FAILURE_BACKOFF_SECONDS = 120


class TurnInputsPending(RuntimeError):
    """The Turn's accepted inputs cannot yet be classified for a Run return."""


class TurnResultPrivacy(Enum):
    SHAREABLE = "shareable"
    PERSON_INPUT = "person_input"
    UNKNOWN = "unknown"


def private_turn_result_message(status: str) -> str:
    outcome = status if status in {"failed", "canceled"} else "ended"
    return _st_attr("i18n_t", i18n_t)(f"harness.run.privateCallback.{outcome}", "en")


def classify_turn_result(
    request_store: TaskExecutionStore | SQLiteBackgroundTaskStore, run: dict[str, Any], *,
    recipient_session_id: str | None = None, require_settled: bool = True, wait_for_inputs: bool = True,
) -> TurnResultPrivacy:
    """Classify once at egress; snapshot CLI reads need not wait for future input."""
    run_metadata = run.get("metadata")
    terminal_turn_id = str(run_metadata.get("turn_id") or "").strip() if isinstance(run_metadata, dict) else ""
    run_session_id = str(run.get("session_id") or "").strip()
    delivery_id = str(run.get("delivery_id") or "").strip()
    if recipient_session_id == run_session_id or not (terminal_turn_id or delivery_id):
        return TurnResultPrivacy.SHAREABLE
    sqlite_store_cls = _st_attr("SQLiteBackgroundTaskStore", SQLiteBackgroundTaskStore)
    store = request_store if isinstance(request_store, sqlite_store_cls) else request_store.sqlite_backend
    if store is None:
        # Without the store, a referenced Delivery cannot be classified as queued or accepted.
        return TurnResultPrivacy.UNKNOWN
    from storage.message_deliveries import get_delivery, get_turn, turn_has_unresolved_steer

    with store.engine.connect() as conn:
        # Terminal output records its Turn explicitly. Older or resultless
        # Runs can instead be attributed by the Delivery that took them.
        turn = get_turn(conn, terminal_turn_id) if terminal_turn_id else None
        if turn is None or turn["session_id"] != run_session_id:
            delivery = get_delivery(conn, delivery_id) if delivery_id else None
            delivery_turn_id = delivery.get("turn_id") if delivery else None
            turn = get_turn(conn, delivery_turn_id) if delivery_turn_id else None
            if turn is None or turn["session_id"] != run_session_id:
                # Admission assigns a Delivery ID before any Turn takes it.
                # A queued failure still owes its original reason, not a claim that it replied.
                if terminal_turn_id or delivery_turn_id or (delivery and delivery["state"] == "accepted"):
                    return TurnResultPrivacy.UNKNOWN
                return TurnResultPrivacy.SHAREABLE
        turn_id = str(turn["id"])
        # Check unresolved steers before accepted inputs, so a late acceptance
        # cannot slip between those reads. A snapshot does not wait, but it
        # cannot quote text while a native steer might already have been written.
        if not require_settled or turn["state"] == "terminal":
            unresolved_steer = turn_has_unresolved_steer(conn, turn_id)
            if not require_settled or not unresolved_steer:
                took_person_input = _st_attr("turn_took_person_input", turn_took_person_input)
                if took_person_input(conn, turn_id):
                    return TurnResultPrivacy.PERSON_INPUT
                return TurnResultPrivacy.UNKNOWN if unresolved_steer else TurnResultPrivacy.SHAREABLE
        if wait_for_inputs and _st_attr("_within_turn_input_wait", _within_turn_input_wait)(run.get("completed_at")):
            raise TurnInputsPending(turn_id)
        took_person_input = _st_attr("turn_took_person_input", turn_took_person_input)
        return TurnResultPrivacy.PERSON_INPUT if took_person_input(conn, turn_id) else TurnResultPrivacy.UNKNOWN


def _within_turn_input_wait(completed_at: object) -> bool:
    # The durable completion time keeps the deadline across restarts. A legacy
    # or damaged timestamp cannot establish a wait.
    dt = _st_attr("datetime", datetime)
    try:
        completed = dt.fromisoformat(str(completed_at or ""))
    except ValueError:
        return False
    if completed.tzinfo is None:
        completed = completed.replace(tzinfo=timezone.utc)
    age = dt.now(timezone.utc) - completed
    return timedelta(0) <= age < _st_attr("_CALLBACK_INPUT_WAIT", _CALLBACK_INPUT_WAIT)


class _TerminalDefinitionProjectionError(RuntimeError):
    """The Run committed under this owner, but its definition projection did not."""

    def __init__(self, status: str):
        super().__init__(f"Definition projection failed after Run committed {status}")
        self.status = status


@dataclass(frozen=True)
class TaskDispatchResult:
    """Admission result for any Task/Watch/Hook input submission."""

    error: Optional[str]
    complete_on_return: bool = True


@dataclass(frozen=True)
class AgentRunExecutionResult:
    error: Optional[str]
    complete_on_return: bool
    failure_code: Optional[str] = None
    requeue_on_return: bool = False
    recover_queue_on_return: bool = False
    # The run's terminal row was already written by the executor itself (through a
    # guarded writer), so the caller must skip ``complete()`` but still run the
    # post-completion side effects: callback delivery and session-queue recovery.
    settled_out_of_band: bool = False
    delivery_outcome: Optional[dict[str, Any]] = None


#: Durable definition-metadata key recording the last binding recovery, so a
#: definition that keeps hitting the same dead session is reported once and not
#: once per cron minute.
BINDING_RECOVERY_METADATA_KEY = "binding_recovery"

#: Stable terminal code written only after the target resolver has proved that
#: a pinned Session cannot accept a turn. Human-readable error text is allowed
#: to evolve; the three-failure auto-pause policy must never parse it.
FAILURE_CODE_UNRESOLVABLE_TARGET = "unresolvable_target"
UNRESOLVABLE_TARGET_AUTO_PAUSE_FAILURES = 3

#: Durable definition-metadata flag: this definition deliberately pins NO Agent
#: of its own and follows whatever Agent its bound Session carries.
#:
#: A reset rebind clears ``agent_name`` because the Agent the definition pinned
#: is the one that was just found unusable. An absent ``agent_name`` alone cannot
#: say that: it is also what "the user never pinned one" looks like, and
#: ``vibe task update`` re-resolves an omitted Agent for every non-``existing``
#: policy and writes the result back -- so an unrelated ``--name`` edit silently
#: re-pinned an Agent the recovery had deliberately dropped, and the definition
#: went back to dispatching under it. The flag makes "follow the Session" an
#: explicit, durable state that ordinary edits preserve; an explicit ``--agent``
#: clears it (the user is pinning again).
BINDING_FOLLOWS_SESSION_METADATA_KEY = "binding_follows_session"

#: Durable definition-metadata list of reserved sessions this definition's own
#: recovery path handed out and then could NOT give back (HFR-276).
#:
#: ``_release_reserved_session`` is best-effort by design -- it runs on a path that
#: is already reporting a failure and must not raise a second one -- so a locked
#: database or an I/O fault leaves it returning ``False`` with the reservation still
#: live. HFR-270's promise (a refused rebind leaves nothing behind) then depends on
#: a cleanup that may not have happened, and NOTHING named the row: its id is random,
#: it is never written to the definition, and the next fire that loses the same race
#: reserves and leaks another one.
#:
#: Recording the id here converts an untracked leak into a tracked, retryable one.
#: The definition that reserved it is the only thing that ever knew the id, the row
#: is where the binding-recovery record already lives, and it survives a restart --
#: so the next fire of the same definition can retry the release
#: (``_retry_orphaned_reservations``) and drop the entries it resolves.
#: ``ScheduledTaskStore.list_orphaned_reservations`` is the read side.
#:
#: Each entry: ``{"session_id": str, "reason": str, "at": iso8601}``.
ORPHANED_RESERVATIONS_METADATA_KEY = "orphaned_reservations"

#: Wall-clock ceiling applied to a command task that stored no ``timeout_seconds``.
#: Six hours: long enough that an ordinary batch job is never cut short, short
#: enough that a wedged child cannot hold a run row ``running`` forever. A stored
#: ``0`` is NOT this default -- it flows through the runner as "no timeout".
COMMAND_TASK_DEFAULT_TIMEOUT_SECONDS = 21600.0
# Allow ordinary ticks and service restarts, but never replay arbitrarily stale work.
ONE_SHOT_MISFIRE_GRACE_SECONDS = 300

#: Retained bytes per output stream for one command run. The runner keeps draining
#: the child past the cap, so a chatty command is truncated in the run row rather
#: than deadlocked on a full pipe.
COMMAND_TASK_OUTPUT_CAP_BYTES = 64 * 1024

def command_snapshot(task: Any) -> Optional[dict[str, Any]]:
    """The command and cron cadence a definition would run.

    A run row carried an exit code and output but never the command, so every reader
    -- the failure notice, ``vibe runs show``, the Workbench run detail -- had to go
    back to the definition for the copy. The definition is mutable and deletable, and
    the notice drain is asynchronous, so by the time a reader asked, the answer could
    be a command that never ran (the user rewrote it after the fire) or no answer at
    all (the user deleted the task). A run is an immutable record of one execution;
    what it executed belongs ON it.

    The SQLite backend stamps the same key from the authoritative definition row
    inside its enqueue transaction; this is the file backend's copy of that write.
    ``None`` for a definition that has no command, so a caller can merge the result
    unconditionally without stamping an empty key onto every Agent run's metadata.
    """

    if not getattr(task, "has_command", False):
        return None
    shell_command = getattr(task, "shell_command", None)
    argv = getattr(task, "command", None)
    return {
        "shell": shell_command or None,
        "argv": [str(part) for part in (argv or [])],
        "cron": getattr(task, "cron", None) if getattr(task, "schedule_type", None) == "cron" else None,
    }


def command_snapshot_of_run(run: Any) -> Optional[SimpleNamespace]:
    """The snapshot a run carries, shaped like the definition readers already accept.

    Returns an object exposing ``has_command`` / ``shell_command`` / ``command`` so
    the preview helpers take it and a ``ScheduledTask`` through the same code path.
    ``None`` when the run predates the snapshot or is not a command run at all -- the
    callers fall back to the live definition there, which is the best (and, for those
    rows, the only) answer available.
    """

    if not isinstance(run, dict):
        return None
    metadata = run.get("metadata")
    if not isinstance(metadata, dict):
        return None
    snapshot = metadata.get(COMMAND_SNAPSHOT_METADATA_KEY)
    if not isinstance(snapshot, dict):
        return None
    shell_command = snapshot.get("shell")
    raw_argv = snapshot.get("argv")
    argv = [str(part) for part in raw_argv] if isinstance(raw_argv, (list, tuple)) else []
    shell_command = str(shell_command) if isinstance(shell_command, str) else None
    if not shell_command and not argv:
        return None
    return SimpleNamespace(
        has_command=True,
        shell_command=shell_command,
        command=argv,
    )

#: What a fire reports when its terminal stamp was REFUSED by the guarded
#: full-row write (HFR-261/HFR-264). Translated, not plain text: this is a sentence
#: THIS MODULE composes for a user, and it lands in the run ledger's ``error`` --
#: the same column ``harness.command.timedOut`` / ``exited`` and the settlement
#: reasons in ``core/run_settlement.py`` already fill through ``vibe/i18n``, rendered
#: verbatim in the Harness detail pane, the CLI and the failure notice. The values
#: that stay untranslated on this channel are the ones nobody here wrote -- ``str(exc)``
#: from an arbitrary exception, a worker's own stderr -- so "one convention per
#: channel" is the wrong reading: the line is between OUR copy and QUOTED text.
_TASK_RESULT_NOT_RECORDED_I18N_KEY = "harness.task.resultNotRecorded"

#: "No value was supplied", as distinct from "the supplied value is ``None``".
#: A reclaim snapshot records a session's ``model`` / ``reasoning_effort`` as
#: NULL when the session pinned neither, and D3 requires the rebind to write
#: that NULL through unchanged. Collapsing both meanings into ``None`` makes a
#: session silently acquire whatever model its Agent happens to carry at rebind
#: time, while the recovery is still recorded as settings-preserving. Mirrors
#: the ``_UNSET`` sentinel in ``core/vibe_agents.py``.
_UNSET: Any = object()


class UnresolvableSessionTarget(ValueError):
    """A pinned ``session_id`` that can never resolve until something rebinds it.

    A distinct type rather than a message match, because it selects the one error
    class a definition may be auto-paused or rebound for. Transient faults (a DB
    error, a refused turn) must NOT land here: pausing a user's task because
    SQLite was momentarily unavailable is a worse bug than the one this fixes.

    Subclasses ``ValueError`` so every existing ``except ValueError`` caller —
    the CLI, the API, watches — keeps its current behaviour.
    """

    def __init__(self, message: str, *, session_id: str, reason: str) -> None:
        super().__init__(message)
        self.session_id = session_id
        self.reason = reason


@dataclass
class SessionBindingChange:
    """What the scheduler did about a pinned session that no longer exists."""

    # "rebound"   -- a replacement session was reserved AND stored
    # "failing"   -- a user-pinned binding failed below the auto-pause threshold
    # "paused"    -- the definition was user-pinned, so it was disabled instead
    # "reclaimed" -- a replacement was reserved but the guarded write refused it, so
    #                nothing was stored and the fire did not run (HFR-268), AND the
    #                replacement was given back (HFR-270)
    # "orphaned"  -- the same refusal, but giving the replacement back FAILED, so the
    #                session is still live and is recorded for a later attempt
    #                (HFR-276). Distinct from "reclaimed" because the cleanup is the
    #                only difference between them and the user is told which happened.
    action: str
    task_id: str
    reason: str
    previous_session_id: Optional[str]
    detail: str
    new_session_id: Optional[str] = None
    settings_preserved: bool = False
    #: The reserved session that could not be released, on the "orphaned" action.
    orphaned_session_id: Optional[str] = None
    #: Whether that id was durably recorded on the definition for a later attempt.
    orphan_tracked: bool = False

    @property
    def signature(self) -> str:
        """One broken binding, one notification — not one per fire."""

        return f"{self.action}:{self.reason}:{self.previous_session_id or ''}"


def resolve_session_id_target(
    session_id: str,
    *,
    db_path: Optional[Path] = None,
    read_only: bool = False,
    _serving_conn=None,
) -> ResolvedSessionIdTarget:
    """Resolve a stored Session target without changing its routing semantics.

    CLI read paths may opt into an existing-state-only connection after shared
    readiness. The default remains writer-compatible for service and mutation
    callers that historically used this resolver.
    """
    raw = (session_id or "").strip()
    if not raw:
        raise ValueError("session id is required")

    from contextlib import nullcontext
    engine = None if _serving_conn is not None else _st_attr("create_sqlite_engine", create_sqlite_engine)(
        db_path or _st_attr("paths", paths).get_sqlite_state_path(),
        read_only=read_only,
    )
    try:
        with (nullcontext(_serving_conn) if engine is None else engine.connect()) as conn:
            row = conn.execute(
                select(
                    agent_sessions.c.id,
                    agent_sessions.c.scope_id,
                    agent_sessions.c.status,
                    agent_sessions.c.visibility,
                    agent_sessions.c.agent_id,
                    agent_sessions.c.agent_name,
                    agent_sessions.c.agent_backend,
                    agent_sessions.c.agent_variant,
                    agent_sessions.c.model,
                    agent_sessions.c.reasoning_effort,
                    agent_sessions.c.session_anchor,
                    agent_sessions.c.workdir,
                    agent_sessions.c.native_session_id,
                    scopes.c.platform,
                    scopes.c.scope_type,
                    scopes.c.native_id,
                    agent_sessions.c.metadata_json.label("session_metadata_json"),
                )
                .join(scopes, scopes.c.id == agent_sessions.c.scope_id, isouter=True)
                .where(agent_sessions.c.id == raw)
                .limit(1)
            ).mappings().first()
    except SQLAlchemyError as exc:
        raise ValueError(f"agent session id not found: {raw}") from exc
    finally:
        if engine is not None:
            engine.dispose()

    if row is None:
        raise UnresolvableSessionTarget(
            f"agent session id not found: {raw}", session_id=raw, reason="missing"
        )
    # A RUNTIME-OWNED session accepts no turn from anybody, so it is not a target.
    #
    # THE ROUTE-LOCAL GUARD WAS NOT ENOUGH (review thread 3678900318). Refusing the
    # send in ``POST /api/sessions/<id>/messages`` closed the composer, which is the
    # door a human finds; it left every OTHER turn entry point open, because they all
    # come through HERE instead. ``vibe agent run --session-id ses-workspace-notices``
    # (``cmd_agent_run`` resolves the pin at ``vibe/cli.py``'s ``session_policy in
    # {"existing", "fork"}`` branch), a task or watch pinned with ``--session-id``, and
    # ``enqueue_session_callback`` all resolve first and enqueue a real turn second. So
    # the ownership check belongs in the SHARED resolver: one line, and every present
    # and future backend entry point inherits the no-turn contract instead of having to
    # remember it. Same reasoning as ``archive_session`` / ``update_session`` owning the
    # write refusals rather than each caller.
    #
    # BEFORE the archived check, deliberately, even though the two barely overlap. The
    # reserved row may not be archived at all (``archive_session`` refuses its id) and
    # ``resolve_workspace_notice_session`` heals a corrupted ``archived`` status on the
    # next notice, so the ordering only decides which refusal a CORRUPTED row reports
    # in that window — and "reserved for the runtime" is both the more specific fact
    # and the one that stays true after the heal. Existence still wins over both: a
    # missing row is ``missing``, whatever its id claimed to be.
    #
    # ``reason="reserved"`` IS A NEW VALUE, not a reuse of the two above, and it is
    # deliberately left OUT of the ``delivery_target_missing`` classification in
    # ``_execute_claimed_request`` (which keys on ``missing`` alone). This row exists
    # and is healthy; nothing about the DESTINATION is dead. Pointing a definition at
    # it is a CONFIGURATION error, and labelling it as a vanished delivery target would
    # send the reader looking for a session that is sitting right there in their inbox.
    # The run still settles ``failed`` naming the reserved session, which is the
    # visible outcome that matters.
    if session_is_runtime_owned(session_id=raw, visibility=row["visibility"]):
        raise UnresolvableSessionTarget(
            f"agent session is reserved for the runtime and accepts no turn: {raw}",
            session_id=raw,
            reason="reserved",
        )
    # Archived sessions are terminal + inert. A task/watch/run that still targets
    # one by id must NOT fire into it — treat it as an unresolvable target so the
    # run is skipped (archive also reclaims bound definitions, so this is defense
    # in depth for manual ``--session-id`` runs and any stragglers).
    if str(row["status"] or "") == "archived":
        raise UnresolvableSessionTarget(
            f"agent session is archived: {raw}", session_id=raw, reason="archived"
        )
    persisted_scope_id = str(row["scope_id"] or "").strip() or None
    platform = str(row["platform"] or "")
    scope_type = str(row["scope_type"] or "")
    native_scope_id = str(row["native_id"] or "")
    # ``project`` is the avibe workbench's scope type (sessions live under
    # ``avibe::project::proj_<hex>``). A session-id target carries the concrete
    # ``session_id`` (the row PK) regardless of scope type, and the dispatch binds
    # the reply to that reserved session via ``agent_session_target`` — so a
    # project-scoped row IS a valid task target. (``--session-key`` targeting stays
    # channel/user-only: a bare project key wouldn't identify a single session.)
    scoped_thread_id: Optional[str] = None
    if persisted_scope_id is None:
        platform = "avibe"
        scope_type = "project"
        native_scope_id = raw
    else:
        if not platform or not native_scope_id:
            raise UnresolvableSessionTarget(
                f"agent session id cannot be used as a task target: {raw}",
                session_id=raw,
                reason="unusable",
            )
        if scope_type == "thread":
            try:
                native_scope_id, scoped_thread_id = split_thread_native_id(native_scope_id)
            except ValueError as exc:
                raise UnresolvableSessionTarget(
                    f"agent session id cannot be used as a task target: {raw}",
                    session_id=raw,
                    reason="unusable",
                ) from exc
            scope_type = "channel"
        elif scope_type not in {"channel", "user", "project"}:
            raise UnresolvableSessionTarget(
                f"agent session id cannot be used as a task target: {raw}",
                session_id=raw,
                reason="unusable",
            )

    anchor = str(row["session_anchor"] or "")
    thread_id = scoped_thread_id
    if thread_id is None and persisted_scope_id is not None and anchor != raw:
        thread_id = _thread_id_from_session_anchor(anchor, platform=platform, scope_id=native_scope_id)
    session_metadata = _json_loads(row["session_metadata_json"], {})
    visibility = str(row["visibility"] or "foreground")
    return ResolvedSessionIdTarget(
        session_id=raw,
        scope_id=persisted_scope_id,
        visibility=visibility,
        session_key=ParsedSessionKey(
            platform=platform,
            scope_type=scope_type,
            scope_id=native_scope_id,
            thread_id=thread_id,
        ),
        agent_backend=str(row["agent_backend"] or ""),
        agent_variant=str(row["agent_variant"] or ""),
        agent_id=row["agent_id"],
        agent_name=row["agent_name"],
        model=row["model"],
        reasoning_effort=row["reasoning_effort"],
        native_session_id=str(row["native_session_id"] or ""),
        workdir=row["workdir"],
        session_anchor=str(row["session_anchor"] or ""),
        metadata=session_metadata if isinstance(session_metadata, dict) else {},
        suppress_delivery=visibility == "background",
    )


def enqueue_session_callback(
    request_store: "TaskExecutionStore",
    *,
    session_id: str,
    message: str,
    source_actor: str,
    source_session_id: Optional[str] = None,
    parent_run_id: Optional[str] = None,
    metadata: Optional[dict[str, Any]] = None,
    run_id: Optional[str] = None,
    serving_conn=None,
) -> Optional["TaskExecutionRequest"]:
    """Enqueue a callback turn into an existing agent session — the shared entry used by Agent
    Run / watch / scheduled-task callbacks and vault-request auto-resume. Resolves the session's
    agent/backend/model target and enqueues an ``agent_run`` with ``source_kind="callback"`` so
    the running scheduler dispatches it. Returns ``None`` when there is nothing to send;
    ``resolve_session_id_target`` raises for an unresolvable/archived session (caller handles).
    A caller that recorded ``run_id`` durably before calling gets that Run back on a repeat.
    """
    session_id = (session_id or "").strip()
    if not session_id or not (message or "").strip():
        return None
    resolve_target = _st_attr("resolve_session_id_target", resolve_session_id_target)
    target = (
        resolve_target(session_id, _serving_conn=serving_conn)
        if serving_conn is not None
        else resolve_target(session_id)
    )
    from core.message_priority import delivery_intent_for_trigger

    callback_metadata = dict(metadata or {})
    if source_session_id:
        callback_metadata["source_session_id"] = str(source_session_id)

    return request_store.enqueue_agent_run(
        session_id=session_id,
        session_key=target.session_key.to_key(),
        message=message,
        agent_name=target.agent_name,
        agent_id=target.agent_id,
        agent_backend=target.agent_backend,
        model=target.model,
        reasoning_effort=target.reasoning_effort,
        session_policy="existing",
        source_kind="callback",
        source_actor=source_actor,
        parent_run_id=parent_run_id,
        delivery_intent=delivery_intent_for_trigger("callback"),
        metadata={
            **callback_metadata,
            **({"callback_parent_run_id": parent_run_id} if parent_run_id else {}),
        },
        callback_parent_to_arm=parent_run_id,
        run_id=run_id,
        **({'serving_conn': serving_conn} if serving_conn is not None else {}),
    )


def _thread_id_from_session_anchor(anchor: str, *, platform: str, scope_id: str) -> Optional[str]:
    return thread_id_from_session_anchor(anchor, platform=platform, channel_id=scope_id)


def build_session_key_for_context(
    context: MessageContext,
    *,
    include_thread: bool = False,
    fallback_platform: Optional[str] = None,
) -> ParsedSessionKey:
    payload = context.platform_specific or {}
    platform = resolve_context_platform(context, fallback_platform=fallback_platform)
    is_dm = bool(payload.get("is_dm", False))
    scope_type = "user" if is_dm else "channel"
    scope_id = context.user_id if is_dm else context.channel_id
    return ParsedSessionKey(
        platform=platform,
        scope_type=scope_type,
        scope_id=scope_id,
        thread_id=(resolve_context_thread_id(context) or context.thread_id) if include_thread else None,
    )


def _created_by_caller(task: Any, run_metadata: Any) -> Optional[dict[str, Any]]:
    """The ``created_by.caller`` provenance a definition was created with, or ``None``.

    Read from the DEFINITION's metadata when the definition row still exists and from
    the run's own copy otherwise, so a deleted definition keeps whatever the run
    recorded. Shared by the failure ladder (rungs 3 and 4, which ADDRESS the origin) and
    the notice body (which NAMES it): the two must never disagree about who created a
    definition, and before this they read the same nested shape from two places.
    """

    source = (getattr(task, "metadata", None) if task is not None else run_metadata) or {}
    created_by = source.get("created_by") if isinstance(source, dict) else None
    caller = created_by.get("caller") if isinstance(created_by, dict) else None
    return caller if isinstance(caller, dict) else None


def _coerce_command_argv(value: Any) -> Optional[list[str]]:
    """An argv list of strings, or ``None`` for absent/empty/malformed input.

    ``[]`` collapses to ``None`` on purpose: an empty argv is not a command, and the
    storage layer must keep the column NULL so ``has_command`` stays False.
    """

    if not isinstance(value, list) or not value:
        return None
    if not all(isinstance(item, str) for item in value):
        return None
    return [str(item) for item in value]


def _coerce_optional_float(value: Any) -> Optional[float]:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _coerce_optional_int(value: Any) -> Optional[int]:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


@dataclass
class ScheduledTask:
    id: str
    name: Optional[str]
    session_key: str
    prompt: str
    schedule_type: str
    agent_name: Optional[str] = None
    session_policy: Optional[str] = None
    session_id: Optional[str] = None
    post_to: Optional[str] = None
    deliver_key: Optional[str] = None
    cwd: Optional[str] = None
    cron: Optional[str] = None
    run_at: Optional[str] = None
    timezone: str = "UTC"
    enabled: bool = True
    created_at: str = field(default_factory=_current_utc_now_iso)
    updated_at: str = field(default_factory=_current_utc_now_iso)
    last_run_at: Optional[str] = None
    last_run_id: Optional[str] = None
    retired_at: Optional[str] = None
    retirement_reason: Optional[str] = None
    last_error: Optional[str] = None
    metadata: dict[str, Any] = field(default_factory=dict)
    # Command tasks run a subprocess instead of messaging an Agent. All four stay
    # ``None`` for a message task, which is what keeps its stored columns NULL.
    shell_command: Optional[str] = None
    command: Optional[list[str]] = None
    timeout_seconds: Optional[float] = None
    last_exit_code: Optional[int] = None

    @property
    def has_command(self) -> bool:
        """Whether this definition runs a command rather than prompting an Agent."""

        return bool(self.shell_command or self.command)

    @property
    def on_failure(self) -> str:
        """What a failed command run should do; ``"none"`` when unset.

        Kept in ``metadata`` rather than a column: it is a command-task-only policy,
        and the CLI owns validating which values are accepted.
        """

        value = str((self.metadata or {}).get("on_failure") or "none").strip().lower()
        return value or "none"

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, payload: Dict[str, Any]) -> "ScheduledTask":
        return cls(
            id=str(payload.get("id") or uuid4().hex[:12]),
            name=(str(payload["name"]).strip() if payload.get("name") is not None else None) or None,
            session_key=str(payload.get("session_key") or ""),
            prompt=str(payload.get("prompt") or ""),
            schedule_type=str(payload.get("schedule_type") or ""),
            agent_name=(str(payload["agent_name"]).strip() if payload.get("agent_name") else None),
            session_policy=(str(payload["session_policy"]).strip() if payload.get("session_policy") else None),
            session_id=(str(payload["session_id"]).strip() if payload.get("session_id") else None),
            post_to=payload.get("post_to"),
            deliver_key=payload.get("deliver_key"),
            cwd=(str(payload["cwd"]).strip() if payload.get("cwd") else None) or None,
            cron=payload.get("cron"),
            run_at=payload.get("run_at"),
            timezone=str(payload.get("timezone") or "UTC"),
            enabled=bool(payload.get("enabled", True)),
            created_at=str(payload.get("created_at") or _current_utc_now_iso()),
            updated_at=str(payload.get("updated_at") or _current_utc_now_iso()),
            last_run_at=payload.get("last_run_at"),
            last_run_id=payload.get("last_run_id"),
            retired_at=payload.get("retired_at"),
            retirement_reason=payload.get("retirement_reason"),
            last_error=payload.get("last_error"),
            metadata=payload.get("metadata") if isinstance(payload.get("metadata"), dict) else {},
            shell_command=(str(payload["shell_command"]) if payload.get("shell_command") else None),
            command=_coerce_command_argv(payload.get("command")),
            timeout_seconds=_coerce_optional_float(payload.get("timeout_seconds")),
            last_exit_code=_coerce_optional_int(payload.get("last_exit_code")),
        )


@dataclass
class TaskExecutionRequest:
    id: str
    request_type: str
    created_at: str = field(default_factory=_current_utc_now_iso)
    task_id: Optional[str] = None
    session_key: Optional[str] = None
    session_id: Optional[str] = None
    post_to: Optional[str] = None
    deliver_key: Optional[str] = None
    prompt: Optional[str] = None
    message: Optional[str] = None
    message_payload: Any = None
    source_kind: Optional[str] = None
    source_actor: Optional[str] = None
    parent_run_id: Optional[str] = None
    agent_name: Optional[str] = None
    agent_id: Optional[str] = None
    agent_backend: Optional[str] = None
    model: Optional[str] = None
    reasoning_effort: Optional[str] = None
    session_policy: Optional[str] = None
    callback_session_id: Optional[str] = None
    callback_status: Optional[str] = None
    delivery_id: Optional[str] = None
    metadata: dict[str, Any] = field(default_factory=dict)
    observed_activation_identity: RuntimeActivationIdentity | None = field(
        default=None,
        repr=False,
        compare=False,
    )

    def to_dict(self) -> Dict[str, Any]:
        payload = asdict(replace(self, observed_activation_identity=None))
        payload.pop("observed_activation_identity", None)
        return payload

    @property
    def is_failure_report(self) -> bool:
        return self.request_type == "task_escalation" or is_watch_failure_report(self.request_type, self.metadata)

    def for_failure_owner(self) -> TaskExecutionRequest:
        """A failure report never inherits the success hook's new Session or IM route.

        Apply both at creation and when loading an outbox written before this rule,
        so scheduling (including its per-Session lock) sees the same route as dispatch.
        """
        if self.delivery_id or not self.is_failure_report:
            return self
        return replace(
            self, session_policy="existing", session_key="",
            session_id=failure_owner_session_id(self.session_id, self.session_policy, self.metadata),
            deliver_key=None, post_to=None,
            metadata={key: value for key, value in self.metadata.items()
                      if key not in (AGENT_RUN_CLOSE_AFTER_METADATA_KEY, "session_fork")},
        )

    @classmethod
    def from_dict(cls, payload: Dict[str, Any]) -> "TaskExecutionRequest":
        return cls(
            id=str(payload.get("id") or uuid4().hex[:12]),
            request_type=str(payload.get("request_type") or ""),
            created_at=str(payload.get("created_at") or _current_utc_now_iso()),
            task_id=payload.get("task_id"),
            session_key=payload.get("session_key"),
            session_id=payload.get("session_id"),
            post_to=payload.get("post_to"),
            deliver_key=payload.get("deliver_key"),
            prompt=payload.get("prompt"),
            message=payload.get("message") or payload.get("prompt"),
            message_payload=payload.get("message_payload"),
            source_kind=payload.get("source_kind"),
            source_actor=payload.get("source_actor"),
            parent_run_id=payload.get("parent_run_id"),
            agent_name=payload.get("agent_name"),
            agent_id=payload.get("agent_id"),
            agent_backend=payload.get("agent_backend"),
            model=payload.get("model"),
            reasoning_effort=payload.get("reasoning_effort"),
            session_policy=payload.get("session_policy"),
            callback_session_id=payload.get("callback_session_id"),
            callback_status=payload.get("callback_status"),
            delivery_id=payload.get("delivery_id"),
            metadata=payload.get("metadata") if isinstance(payload.get("metadata"), dict) else {},
        ).for_failure_owner()


def _agent_run_message_for_request(request: TaskExecutionRequest) -> str:
    return str(request.message or "")


def _retire_stale_agent_run_queue_rows(
    *,
    session_id: Optional[str],
    execution_ids: list[str],
    resubmit_execution_id: Optional[str] = None,
) -> int:
    """Retire old queued Workbench rows for recovered direct Agent Runs.

    A crash can happen after the run rows are claimed but before flush_queue
    deletes the queued harness rows. On restart the primary run is recovered and
    submitted here; leaving the old queued rows in place makes their native ids
    look like delivered duplicates even though they are only stale queue state.
    Child rows still need their native ids preserved as dedupe markers because
    only the primary prompt is re-mirrored as a visible harness row.
    """
    normalized_ids: list[str] = []
    seen: set[str] = set()
    for raw_execution_id in execution_ids:
        execution_id = str(raw_execution_id or "").strip()
        if not execution_id or execution_id in seen:
            continue
        seen.add(execution_id)
        normalized_ids.append(execution_id)
    if not session_id or not normalized_ids:
        return 0

    from sqlalchemy import select
    from storage import message_deliveries
    from storage.models import agent_runs

    engine = _st_attr("create_sqlite_engine", create_sqlite_engine)()
    with engine.begin() as conn:
        reserve_write_lock(conn)
        bindings = {
            str(row["id"]): str(row["delivery_id"])
            for row in
            conn.execute(
                select(agent_runs.c.id, agent_runs.c.delivery_id)
                .where(agent_runs.c.id.in_(normalized_ids))
                .where(agent_runs.c.session_id == session_id)
                .where(agent_runs.c.delivery_id.is_not(None))
            ).mappings()
        }
        retired = 0
        for run_id, delivery_id in bindings.items():
            delivery = message_deliveries.get_delivery(conn, str(delivery_id))
            if delivery is None or delivery["state"] != "queued":
                continue
            if run_id == resubmit_execution_id:
                retired += int(
                    message_deliveries.retire_queued_for_resubmission(
                        conn,
                        session_id,
                        str(delivery_id),
                        expected_dedupe_key=f"avibe:agent_run:{resubmit_execution_id}",
                    )
                )
            else:
                retired += int(
                    message_deliveries.retire_queued(conn, session_id, str(delivery_id))
                )
        return retired

