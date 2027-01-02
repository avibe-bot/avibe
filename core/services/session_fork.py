"""Fork Avibe Agent Sessions.

This module owns the Avibe-level fork contract: validate the source Session,
copy its row into a new pending Session, and carry enough metadata for backend
adapters to call their native fork API on the first turn.
"""

from __future__ import annotations

import json
import secrets
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Mapping, Optional

from config import paths
from modules.agents.catalog import AGENT_BACKENDS
from vibe.authorization import (
    AuthorizationContext,
    require_instance_role,
)
from vibe.i18n import t
from vibe.message_identity import INPUT_TURN_AUTHOR_TYPES, is_input_turn
from vibe.message_types import activity_role_for, spec_for, types_with

if TYPE_CHECKING:
    from config.v2_sessions import ActivePollInfo
    from modules.agents.native_sessions.opencode import OpenCodeForkPoint

TRIM_LATEST_RUNNING_TURN_BACKENDS = {"codex", "opencode"}
# Turn settlement is read from ``session_turns`` below, so a reply-less completion
# cannot be mistaken for a still-running input.
TERMINAL_AGENT_OUTPUT_TYPES = {
    message_type
    for message_type in types_with("activityRole")
    if spec_for(message_type)["activityRole"] == "terminal"
}
# Agent rows that show a Turn completed: a terminal row always, and a reply when its
# Turn is no longer running, since a Turn may reply more than once
# (docs/plans/reply-and-turn-end.md).
_COMPLETION_ACTIVITY_ROLES = frozenset({"reply", "terminal"})
SOURCE_PROGRESS_AGENT_OUTPUT_TYPES = {
    message_type
    for message_type in set(types_with("activityRole")) | set(types_with("transcript"))
    if spec_for(message_type)["activityRole"] in {"activity", "terminal"}
    or spec_for(message_type)["render"] == "agent"
}
ACTIVE_SOURCE_RUN_STATUSES = ("pending", "queued", "processing", "running")
INPUT_TURN_MESSAGE_TYPES = tuple(message_type for _, message_type in INPUT_TURN_AUTHOR_TYPES)
_CONDITIONAL_TERMINAL_TYPES = types_with("terminalWhenEvents")
_DETACHED_COMPLETION_TYPES = types_with("detachedCompletion")
# Muted ``interim`` narration is a copy of process log, not a Turn boundary, so
# it never becomes the anchor a fork resumes from.
_FORK_ANCHOR_TYPES = tuple(
    dict.fromkeys(
        (
            *(
                message_type
                for message_type in types_with("transcript")
                if spec_for(message_type)["render"] != "muted"
            ),
            *(
                message_type
                for message_type in types_with("activityRole")
                if message_type in TERMINAL_AGENT_OUTPUT_TYPES
            ),
        )
    )
)

SESSION_AGENT_UNAVAILABLE_CODE = "session_agent_unavailable"
SESSION_AGENT_UNAVAILABLE_I18N_KEY = "error.sessionFork.agentUnavailable"
FORK_HANDOFF_MODE_NATIVE = "native"
FORK_HANDOFF_MODE_SUMMARY = "summary_handoff"


class SessionForkError(ValueError):
    """Raised when a Session cannot be forked."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "session_fork_failed",
        details: Optional[dict[str, Any]] = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.details = details or {}


@dataclass(frozen=True)
class SessionForkSpec:
    source_session_id: str
    source_native_session_id: str
    source_backend: str
    source_message_id: Optional[str] = None
    trim_latest_running_turn: bool = False
    native_turn_started: bool = False
    antigravity_message_id: Optional[str] = None
    opencode_fork_message_id: Optional[str] = None
    opencode_fork_empty_history: bool = False
    opencode_boundary_from_active_run: bool = False
    opencode_fork_after_idle_id: Optional[str] = None
    opencode_fork_start_attempt_id: Optional[str] = None

    def to_metadata(self) -> dict[str, Any]:
        metadata = {
            "source_session_id": self.source_session_id,
            "source_native_session_id": self.source_native_session_id,
            "source_backend": self.source_backend,
        }
        if self.source_message_id:
            metadata["source_message_id"] = self.source_message_id
        if self.trim_latest_running_turn:
            metadata["trim_latest_running_turn"] = True
        if self.native_turn_started:
            metadata["native_turn_started"] = True
        if self.antigravity_message_id:
            metadata["antigravity_message_id"] = self.antigravity_message_id
        if self.opencode_fork_message_id:
            metadata["opencode_fork_message_id"] = self.opencode_fork_message_id
        if self.opencode_fork_after_idle_id:
            metadata["opencode_fork_after_idle_id"] = self.opencode_fork_after_idle_id
        if self.opencode_fork_start_attempt_id:
            metadata["opencode_fork_start_attempt_id"] = self.opencode_fork_start_attempt_id
        if self.opencode_fork_empty_history:
            metadata["opencode_fork_empty_history"] = True
        if self.opencode_boundary_from_active_run:
            metadata["opencode_boundary_from_active_run"] = True
        return metadata


@dataclass(frozen=True)
class SessionForkResult:
    session_id: str
    agent_name: Optional[str]
    agent_id: Optional[str]
    agent_backend: str
    model: Optional[str]
    reasoning_effort: Optional[str]
    fork: SessionForkSpec
    source_model: Optional[str]


@dataclass(frozen=True)
class ForkSourceState:
    anchor_author: Optional[str] = None
    anchor_type: Optional[str] = None
    latest_after_anchor_author: Optional[str] = None
    latest_after_anchor_type: Optional[str] = None
    has_messages_after_anchor: bool = False
    has_terminal_agent_output_after_anchor: bool = False
    has_input_turn_after_anchor: bool = False
    anchor_activity_role: str = "none"

    @property
    def anchor_is_terminal_agent_output(self) -> bool:
        # A reservation anchors on a running Turn's input, so an agent anchor is a
        # finished Turn's reply or terminal row.
        return self.anchor_author == "agent" and self.anchor_activity_role in _COMPLETION_ACTIVITY_ROLES


@dataclass(frozen=True)
class SourceMessageAnchor:
    message_id: Optional[str] = None
    author: Optional[str] = None
    message_type: Optional[str] = None
    running_turn: bool = False
    start_attempt_id: Optional[str] = None

    @property
    def is_running_input_turn(self) -> bool:
        return self.running_turn or is_input_turn(self.author, self.message_type)


def _require_agent_selection(
    conn: Any,
    context: Any,
    *,
    agent_id: Optional[str] = None,
    agent_name: Optional[str] = None,
) -> None:
    """Hold the Agent the fork will run as to the caller's selection authority."""

    from core.vibe_agents import VibeAgentAccessError, ensure_agent_selection_access

    try:
        ensure_agent_selection_access(
            conn, agent_id=agent_id, agent_name=agent_name, user_context=context
        )
    except VibeAgentAccessError as exc:
        raise SessionForkError(
            "agent access is not permitted",
            code="session_fork_agent_forbidden",
        ) from exc


def reserve_forked_session(
    *,
    source_session_id: str,
    agent_name: Optional[str] = None,
    model: Optional[str] = None,
    reasoning_effort: Optional[str] = None,
    scope_id: Optional[str] = None,
    visibility: str = "foreground",
    trim_latest_running_turn: bool = False,
    native_turn_started: bool = False,
    db_path: Optional[Path] = None,
    title_lang: str = "en",
    agent_title: Optional[str] = None,
    authorization_context: AuthorizationContext | Mapping[str, Any] | None = None,
    self_fork: bool = False,
    as_of: Optional[int] = None,
    after_message_id: Optional[str] = None,
) -> SessionForkResult:
    """Copy an existing Agent Session row into a new pending fork target.

    ``agent_name`` may switch to another enabled Avibe Agent only when that
    Agent uses the same backend as the source. ``model`` and
    ``reasoning_effort`` are simple per-session overrides. The new row's native
    id stays empty until the backend adapter successfully forks the native
    session.

    A Vibey source's fork point (C-10 fork.md section 2) is resolved here. A
    user's fork cuts before its earliest unfinished Turn, so the child never
    inherits a partial Turn. ``self_fork`` is the Agent's own fork from inside
    its live Turn, set only by ``vibe agent run --fork-self``; it cuts at the
    largest settled point, keeping that Turn's input and finished steps.
    ``as_of`` is internal, for system mechanisms: a settled Vibey point. No
    product surface passes it. Native backends fork by their own existing
    logic and ignore ``self_fork``; they refuse ``as_of``. Antigravity accepts
    ``after_message_id`` for a specific result in the authorized source.
    """

    context = require_instance_role(authorization_context, "member")

    from sqlalchemy import select

    from core.vibe_agents import VibeAgentStore
    from storage.agent_session_rows import create_agent_session_row, is_bot_session, reserve_write_lock, utc_now_iso
    from storage.db import get_cached_sqlite_engine
    from storage.importer import ensure_sqlite_state, resolve_primary_platform_from_config
    from storage.models import agent_sessions
    from storage.session_reclaim import reconcile_explicit_overrides
    from storage.workbench_sessions_service import require_enabled_agent_identity

    from storage.agent_session_rows import TOPIC_NOT_RUNNABLE, is_partner_topic

    if is_partner_topic(source_session_id):
        raise SessionForkError(TOPIC_NOT_RUNNABLE, code=TOPIC_NOT_RUNNABLE)
    path = db_path or paths.get_sqlite_state_path()
    if db_path is None:
        ensure_sqlite_state(primary_platform=resolve_primary_platform_from_config(paths.get_state_dir()))
    engine = get_cached_sqlite_engine(path)
    agent_store = VibeAgentStore(path)
    try:
        with engine.begin() as conn:
            reserve_write_lock(conn)
            if not context.can_manage_instance:
                from storage import project_access_service

                if is_bot_session(conn, source_session_id) or not project_access_service.role_allows(
                    project_access_service.get_effective_session_role(
                        conn,
                        context,
                        source_session_id,
                    ),
                    "editor",
                ):
                    raise SessionForkError("source_not_found")
                # A permitted source does not authorize an arbitrary
                # destination: without this, a fork can place a copy of the
                # transcript into a Project the caller cannot chat in. Same
                # rule and same tier as an ordinary re-placement in
                # ``workbench_sessions_service.update_workbench_session``, and
                # it runs before any reserved row or native-fork metadata.
                destination_scope_id = _clean_optional(scope_id) if scope_id is not None else None
                if destination_scope_id:
                    destination_project_id = project_access_service.project_id_from_scope_id(
                        destination_scope_id
                    )
                    if destination_project_id is None or not project_access_service.can_chat_project(
                        conn, context, destination_project_id
                    ):
                        raise SessionForkError("destination_not_permitted")
            row = conn.execute(
                select(agent_sessions).where(agent_sessions.c.id == str(source_session_id)).limit(1)
            ).mappings().first()
            if row is None:
                raise SessionForkError(f"agent session id not found: {source_session_id}")
            if str(row["status"] or "") == "archived":
                raise SessionForkError(f"agent session is archived: {source_session_id}")

            source_backend = str(row["agent_backend"] or "").strip()
            if source_backend not in AGENT_BACKENDS:
                raise SessionForkError(f"session backend cannot be forked: {source_backend or 'unknown'}")
            from storage.archive_writes import rehydrate
            rehydrate(conn, source_session_id, ancestry=True)
            source_native = str(row["native_session_id"] or "").strip()
            if not source_native:
                raise SessionForkError(
                    f"agent session has no native session id to fork: {source_session_id}"
                )
            if as_of is not None and source_backend != "vibey":
                raise SessionForkError(
                    "an explicit fork point needs a vibey source session",
                    code="session_fork_point_unsupported",
                )
            source_anchor = _latest_source_message_anchor(conn, str(row["id"]))
            source_has_active_run = _source_has_active_agent_run(conn, str(row["id"]))
            inferred_running_turn = source_anchor.is_running_input_turn or (
                source_backend == "opencode"
                and source_has_active_run
            )
            effective_trim_latest_running_turn = bool(
                source_backend in TRIM_LATEST_RUNNING_TURN_BACKENDS
                and (trim_latest_running_turn or inferred_running_turn)
            )
            effective_native_turn_started = bool(
                effective_trim_latest_running_turn and native_turn_started
            )
            opencode_fork_message_id: Optional[str] = None
            opencode_fork_after_idle_id = None
            opencode_fork_start_attempt_id = None
            opencode_fork_empty_history = False
            opencode_boundary_from_active_run = False
            if effective_trim_latest_running_turn and source_backend == "opencode":
                source_metadata = _load_metadata(row["metadata_json"])
                v2_touched = (
                    source_metadata.get("opencode_v2_touched")
                    if isinstance(source_metadata, dict)
                    else None
                )
                continuity = (
                    source_metadata.get("opencode_continuity")
                    if isinstance(source_metadata, dict)
                    else None
                )
                is_v2_touched = (
                    v2_touched is True
                    or (
                        isinstance(v2_touched, dict)
                        and str(v2_touched.get("native_session_id") or "").strip() == source_native
                    )
                    or (
                        isinstance(continuity, dict)
                        and str(continuity.get("native_session_id") or "").strip() == source_native
                        and str(continuity.get("protocol") or "").strip().lower() == "v2"
                    )
                )
                source_opencode_protocol = "v2" if is_v2_touched else None
                poll = _opencode_active_poll(conn, source_native) if source_opencode_protocol != "v2" else None
                if poll and poll.processing_indicator.get("opencode_protocol") == "v2":
                    source_opencode_protocol = "v2"
                fork_point = _opencode_running_fork_point(
                    source_native,
                    poll=poll,
                    protocol=source_opencode_protocol,
                    start_attempt_id=source_anchor.start_attempt_id,
                )
                if fork_point.after_idle_id:
                    opencode_fork_after_idle_id = fork_point.after_idle_id
                elif fork_point.available:
                    opencode_fork_message_id = fork_point.message_id
                    opencode_fork_empty_history = fork_point.empty_history
                    opencode_boundary_from_active_run = bool(
                        source_anchor.running_turn
                        or poll is not None
                        or (source_has_active_run and not source_anchor.is_running_input_turn)
                    )
                    effective_native_turn_started = True
                elif source_opencode_protocol != "v2":
                    # A claimed start may not have reached OpenCode yet. Its
                    # part can arrive and the poll can end before first use.
                    opencode_fork_start_attempt_id = source_anchor.start_attempt_id
            source_message_id = source_anchor.message_id
            antigravity_message_id = None
            if after_message_id is not None:
                if source_backend != "antigravity":
                    raise SessionForkError("--fork-after-message requires an Antigravity source Session")
                source_message_id = after_message_id.strip()
            if source_backend == "antigravity":
                antigravity_message_id = _antigravity_fork_step(
                    conn, source_session_id, source_native, source_message_id, explicit=after_message_id is not None,
                )
            if agent_name:
                # The fork will RUN AS this Agent, so selecting it needs use
                # access to that exact resource — being enabled is not the same
                # as being one this caller may select. Ordered after the source
                # checks so an unreachable source still answers first.
                _require_agent_selection(conn, context, agent_name=agent_name)
            override_agent = agent_store.require_enabled(agent_name) if agent_name else None
            if override_agent is not None and override_agent.backend != source_backend:
                raise SessionForkError(
                    "agent backend does not match the source session backend"
                )

            inherited_agent = None
            if override_agent is None and (row["agent_id"] or row["agent_name"]):
                try:
                    inherited_agent = require_enabled_agent_identity(
                        conn,
                        agent_id=row["agent_id"],
                        agent_name=row["agent_name"],
                    )
                except LookupError as exc:
                    raise SessionForkError(
                        "source session Agent is unavailable; choose an enabled Agent override",
                        code=SESSION_AGENT_UNAVAILABLE_CODE,
                        details={"source_session_id": source_session_id},
                    ) from exc
                if inherited_agent["backend"] != source_backend:
                    raise SessionForkError(
                        "source session Agent backend does not match the session backend"
                    )
                # Without an override the fork still runs as the source's Agent,
                # so that inherited identity is selected authority too. Ordered
                # after the unavailable and backend answers so their existing
                # meaning is unchanged.
                _require_agent_selection(
                    conn,
                    context,
                    agent_id=inherited_agent["id"],
                    agent_name=inherited_agent["name"],
                )

            if override_agent is not None:
                target_agent_id = override_agent.id
                target_agent_name = override_agent.name
                target_backend = override_agent.backend
            elif inherited_agent is not None:
                target_agent_id = inherited_agent["id"]
                target_agent_name = inherited_agent["name"]
                target_backend = inherited_agent["backend"]
            else:
                target_agent_id = None
                target_agent_name = None
                target_backend = source_backend
            target_variant = target_backend if override_agent else str(row["agent_variant"] or target_backend)
            now = utc_now_iso()
            target_model = _clean_optional(model) if model is not None else row["model"]
            target_effort = (
                _clean_optional(reasoning_effort)
                if reasoning_effort is not None
                else row["reasoning_effort"]
            )
            explicit_scope_id = _clean_optional(scope_id) if scope_id is not None else None
            target_scope_id = explicit_scope_id or row["scope_id"]
            if explicit_scope_id or target_scope_id != row["scope_id"]:
                target_anchor = _fork_session_anchor(
                    _anchor_for_scope_id(target_scope_id),
                    source_session_id=str(row["id"]),
                    now=now,
                )
            else:
                target_anchor = _fork_session_anchor(row["session_anchor"], source_session_id=str(row["id"]), now=now)
            source_title = str(row["title"] or "").strip()
            target_title = _forked_session_title(source_title, title_lang)

            metadata = _load_metadata(row["metadata_json"])
            metadata.pop("fork_antigravity_message_id", None)
            if antigravity_message_id:
                metadata["fork_antigravity_message_id"] = antigravity_message_id
            metadata.pop("fork_opencode_message_id", None)
            metadata.pop("fork_opencode_after_idle_id", None)
            metadata.pop("fork_opencode_start_attempt_id", None)
            metadata.pop("fork_opencode_fork_empty_history", None)
            metadata.pop("fork_opencode_boundary_from_active_run", None)
            metadata.pop("opencode_continuity", None)
            metadata.pop("opencode_v2_touched", None)
            # A source that is itself a fork carries its own point; the child's is resolved below.
            metadata.pop("fork_source_context_seq", None)
            metadata.pop("fork_handoff_mode", None)
            metadata.pop("fork_handoff_pending", None)
            metadata.pop("slip_news", None)  # What it was told may lie behind the point where the child begins.
            metadata.update(
                {
                    "created_via": "session_fork",
                    "fork_source_session_id": str(row["id"]),
                    "fork_source_session_title": source_title,
                    "fork_source_message_id": source_message_id,
                    "fork_source_native_session_id": source_native,
                    "fork_source_backend": source_backend,
                    "fork_trim_latest_running_turn": effective_trim_latest_running_turn,
                    "fork_native_turn_started": effective_native_turn_started,
                    "fork_created_at": now,
                }
            )
            if source_backend == "vibey":
                # Vibey's context is the source's rows up to the fork point, resolved once
                # now so later rows never enter the prefix. A user's fork cuts before the
                # earliest unfinished Turn, so a live Turn's input, calls, and replies never
                # reach the child (C-10 fork.md section 2).
                from core.agent_core.harness.fork import ForkPointError
                from storage.agent_transcript import resolve_fork_point
                from storage.carry_projection import fork_mask

                try:
                    metadata["fork_source_context_seq"] = resolve_fork_point(
                        conn, str(row["id"]), as_of=as_of, self_fork=self_fork
                    )
                    metadata["fork_source_carry_mask"] = fork_mask(conn, str(row["id"]), metadata["fork_source_context_seq"])
                except ForkPointError as exc:
                    raise SessionForkError(str(exc), code=f"session_fork_point_{exc.code}") from exc
            if opencode_fork_message_id:
                metadata["fork_opencode_message_id"] = opencode_fork_message_id
            if opencode_fork_after_idle_id:
                metadata["fork_opencode_after_idle_id"] = opencode_fork_after_idle_id
            if opencode_fork_start_attempt_id:
                metadata["fork_opencode_start_attempt_id"] = opencode_fork_start_attempt_id
            if opencode_fork_empty_history:
                metadata["fork_opencode_fork_empty_history"] = True
            if opencode_boundary_from_active_run:
                metadata["fork_opencode_boundary_from_active_run"] = True
            if target_scope_id != row["scope_id"]:
                metadata["fork_target_scope_id"] = target_scope_id
                metadata["legacy_scope_key"] = target_scope_id
            # The copied metadata carries the SOURCE session's explicit-override
            # marker. Whether that claim is still TRUE depends on whether this fork
            # copied the column or replaced it, and the two cases are opposites:
            #
            # - OMITTED (``model is None``): ``target_model`` above is
            #   ``row["model"]`` -- the column is copied verbatim, so the source's
            #   marker is a true claim about the value the fork now holds and must
            #   be PRESERVED. Dropping it converts a fork of an explicit-null
            #   session into an ordinary inherited-null one, and the next Agent
            #   default change silently hands the fork settings the source had
            #   deliberately pinned away.
            # - SUPPLIED: the fork owns the setting. It is an explicit pin only
            #   when the resolved value is empty (pin nothing); a concrete value
            #   needs no marker, because dispatch reads a non-null column anyway.
            #
            # Only the supplied fields are reconciled. This is the inverse of the
            # first version of this guard, which cleared exactly the copied fields.
            resolved_forked_settings = {"model": target_model, "reasoning_effort": target_effort}
            supplied_settings = [
                name
                for name, value in (("model", model), ("reasoning_effort", reasoning_effort))
                if value is not None
            ]
            metadata = reconcile_explicit_overrides(
                metadata,
                cleared=[
                    name for name in supplied_settings if resolved_forked_settings[name] is not None
                ],
                explicit=[
                    name for name in supplied_settings if resolved_forked_settings[name] is None
                ],
            )
            session_id = create_agent_session_row(
                conn,
                scope_id=target_scope_id,
                # Keep IM delivery stable while satisfying the per-scope anchor
                # uniqueness invariant. resolve_session_id_target strips the
                # suffix after ":" when deriving the IM thread id.
                session_anchor=target_anchor,
                agent_id=target_agent_id,
                agent_name=target_agent_name,
                agent_backend=target_backend,
                agent_variant=target_variant,
                model=target_model,
                reasoning_effort=target_effort,
                workdir=row["workdir"],
                native_session_id="",
                title=target_title,
                agent_title=agent_title,
                visibility=visibility,
                metadata=metadata,
                now=now,
                require_workdir=False,
            )
            if source_backend == "vibey":
                from storage.restore_points import pin_fork

                pin_fork(conn, session_id, str(row["id"]))

        if source_backend == "vibey":
            from modules.agents.vibey.prompt_snapshot import SnapshotStore

            # This service already runs on its callers' worker paths. Copy now: a
            # source may refresh again before the child's first Turn begins.
            SnapshotStore(paths.get_state_dir() / "agent_core").inherit(str(source_session_id), session_id)

        fork = SessionForkSpec(
            source_session_id=str(source_session_id),
            source_native_session_id=source_native,
            source_backend=source_backend,
            source_message_id=source_message_id,
            trim_latest_running_turn=effective_trim_latest_running_turn,
            native_turn_started=effective_native_turn_started,
            antigravity_message_id=antigravity_message_id,
            opencode_fork_message_id=opencode_fork_message_id,
            opencode_fork_after_idle_id=opencode_fork_after_idle_id,
            opencode_fork_start_attempt_id=opencode_fork_start_attempt_id,
            opencode_fork_empty_history=opencode_fork_empty_history,
            opencode_boundary_from_active_run=opencode_boundary_from_active_run,
        )
        return SessionForkResult(
            session_id=session_id,
            agent_name=str(target_agent_name).strip() if target_agent_name else None,
            agent_id=str(target_agent_id).strip() if target_agent_id else None,
            agent_backend=target_backend,
            model=target_model,
            reasoning_effort=target_effort,
            fork=fork,
            source_model=row["model"],
        )
    finally:
        agent_store.close()


def fork_metadata_from_request(metadata: dict[str, Any] | None) -> dict[str, Any] | None:
    """Return normalized pending fork metadata from an Agent Run record."""

    if not isinstance(metadata, dict):
        return None
    fork = metadata.get("session_fork")
    if not isinstance(fork, dict):
        return None
    source_backend = _clean_optional(fork.get("source_backend"))
    source_native = _clean_optional(fork.get("source_native_session_id"))
    source_session = _clean_optional(fork.get("source_session_id"))
    if not (source_backend and source_native and source_session):
        return None
    result = {
        "source_session_id": source_session,
        "source_native_session_id": source_native,
        "source_backend": source_backend,
    }
    if bool(fork.get("trim_latest_running_turn")):
        result["trim_latest_running_turn"] = True
    if bool(fork.get("native_turn_started")):
        result["native_turn_started"] = True
    if step := _clean_optional(fork.get("antigravity_message_id")):
        result["antigravity_message_id"] = step
    opencode_message = _clean_optional(fork.get("opencode_fork_message_id"))
    if opencode_message:
        result["opencode_fork_message_id"] = opencode_message
    if idle_id := _clean_optional(fork.get("opencode_fork_after_idle_id")):
        result["opencode_fork_after_idle_id"] = idle_id
    if attempt := _clean_optional(fork.get("opencode_fork_start_attempt_id")):
        result["opencode_fork_start_attempt_id"] = attempt
    if bool(fork.get("opencode_fork_empty_history")):
        result["opencode_fork_empty_history"] = True
    if bool(fork.get("opencode_boundary_from_active_run")):
        result["opencode_boundary_from_active_run"] = True
    source_message = _clean_optional(fork.get("source_message_id"))
    if source_message:
        result["source_message_id"] = source_message
    return result


def fork_metadata_from_session_metadata(metadata: dict[str, Any] | None) -> dict[str, Any] | None:
    """Return pending fork metadata persisted on a fork target Session row."""

    if not isinstance(metadata, dict):
        return None
    source_backend = _clean_optional(metadata.get("fork_source_backend"))
    source_native = _clean_optional(metadata.get("fork_source_native_session_id"))
    source_session = _clean_optional(metadata.get("fork_source_session_id"))
    if not (source_backend and source_native and source_session):
        return None
    result = {
        "source_session_id": source_session,
        "source_native_session_id": source_native,
        "source_backend": source_backend,
    }
    if bool(metadata.get("fork_trim_latest_running_turn")):
        result["trim_latest_running_turn"] = True
    if bool(metadata.get("fork_native_turn_started")):
        result["native_turn_started"] = True
    if step := _clean_optional(metadata.get("fork_antigravity_message_id")):
        result["antigravity_message_id"] = step
    opencode_message = _clean_optional(metadata.get("fork_opencode_message_id"))
    if opencode_message:
        result["opencode_fork_message_id"] = opencode_message
    if idle_id := _clean_optional(metadata.get("fork_opencode_after_idle_id")):
        result["opencode_fork_after_idle_id"] = idle_id
    if attempt := _clean_optional(metadata.get("fork_opencode_start_attempt_id")):
        result["opencode_fork_start_attempt_id"] = attempt
    if bool(metadata.get("fork_opencode_fork_empty_history")):
        result["opencode_fork_empty_history"] = True
    if bool(metadata.get("fork_opencode_boundary_from_active_run")):
        result["opencode_boundary_from_active_run"] = True
    source_message = _clean_optional(metadata.get("fork_source_message_id"))
    if source_message:
        result["source_message_id"] = source_message
    return result


def pending_native_fork(context: Any, backend: str) -> Optional[dict[str, Any]]:
    """Native fork spec if this turn should fork instead of start fresh."""

    payload = getattr(context, "platform_specific", None) or {}
    target = payload.get("agent_session_target")
    if not isinstance(target, dict):
        return None
    target_backend = str(target.get("agent_backend") or "").strip()
    if target_backend and target_backend != backend:
        return None
    if str(target.get("native_session_id") or "").strip():
        return None
    fork = target.get("native_session_fork")
    if not isinstance(fork, dict):
        fork = fork_metadata_from_session_metadata(target.get("metadata"))
    if not isinstance(fork, dict):
        return None
    if str(fork.get("source_backend") or "").strip() != backend:
        return None
    source_native = str(fork.get("source_native_session_id") or "").strip()
    if not source_native:
        return None
    return {**fork, "source_native_session_id": source_native}


def pending_native_fork_source(context: Any, backend: str) -> Optional[str]:
    """Native source id if this turn should fork instead of start fresh."""

    fork = pending_native_fork(context, backend)
    if not fork:
        return None
    return str(fork.get("source_native_session_id") or "").strip() or None


def _fork_source_state_on_conn(
    conn: Any,
    source_session_id: str,
    source_message_id: str,
) -> Optional[ForkSourceState]:
    """Inspect source transcript state relative to ``source_message_id`` on an open connection."""

    from sqlalchemy import and_, func, or_, select

    from storage.messages_service import transcript_order_value
    from storage.models import messages, session_turns

    anchor = conn.execute(
        select(
            transcript_order_value().label("transcript_order_at"),
            messages.c.id,
            messages.c.author,
            messages.c.type,
            messages.c.metadata_json,
        )
        .where(messages.c.session_id == source_session_id, messages.c.id == source_message_id)
        .limit(1)
    ).mappings().first()
    if anchor is None:
        return None
    anchor_order_at = anchor["transcript_order_at"]
    anchor_id = anchor["id"]
    after_anchor = (
        (transcript_order_value() > anchor_order_at)
        | ((transcript_order_value() == anchor_order_at) & (messages.c.id > anchor_id))
    )
    latest_after_anchor = conn.execute(
        select(messages.c.author, messages.c.type, messages.c.metadata_json)
        .where(
            messages.c.session_id == source_session_id,
            or_(
                messages.c.type.in_(
                    [*INPUT_TURN_MESSAGE_TYPES, *list(SOURCE_PROGRESS_AGENT_OUTPUT_TYPES)]
                ),
                *(
                    and_(
                        messages.c.type == message_type,
                        func.json_extract(messages.c.metadata_json, "$.event").in_(
                            spec_for(message_type)["terminalWhenEvents"]
                        ),
                    )
                    for message_type in _CONDITIONAL_TERMINAL_TYPES
                ),
            ),
            after_anchor,
            ~and_(
                messages.c.type.in_(_DETACHED_COMPLETION_TYPES),
                func.coalesce(
                    func.json_extract(messages.c.metadata_json, "$.detached"),
                    0,
                )
                == 1,
            ),
            ~and_(
                messages.c.type == "notify",
                func.coalesce(
                    func.json_extract(messages.c.metadata_json, "$.event"), ""
                ) == "backend_failure",
                func.coalesce(
                    func.json_extract(messages.c.metadata_json, "$.replayed"), 0
                ) == 1,
            ),
        )
        .order_by(transcript_order_value().desc(), messages.c.id.desc())
        .limit(1)
    ).mappings().first()
    latest_after_anchor_author = (
        str(latest_after_anchor["author"] or "").strip() if latest_after_anchor else ""
    )
    latest_after_anchor_type = (
        str(latest_after_anchor["type"] or "").strip() if latest_after_anchor else ""
    )
    latest_after_anchor_metadata = _load_metadata(
        latest_after_anchor["metadata_json"] if latest_after_anchor else None
    )
    latest_after_anchor_role = activity_role_for(
        latest_after_anchor_type,
        latest_after_anchor_metadata,
    )
    has_terminal_agent_output_after_anchor = latest_after_anchor_author == "agent" and (
        latest_after_anchor_role == "terminal"
        or (
            latest_after_anchor_role == "reply"
            # A reply ends nothing while its Turn still runs: input steered
            # into it is being answered. IM Turns have no durable row, so
            # their reply stays the latest evidence.
            and conn.execute(
                select(session_turns.c.id)
                .where(
                    session_turns.c.session_id == source_session_id,
                    session_turns.c.state.in_(("starting", "active")),
                )
                .limit(1)
            ).first()
            is None
        )
    )
    has_input_turn_after_anchor = (
        conn.execute(
            select(messages.c.id)
            .where(
                messages.c.session_id == source_session_id,
                or_(
                    *(
                        and_(messages.c.author == author, messages.c.type == message_type)
                        for author, message_type in INPUT_TURN_AUTHOR_TYPES
                    )
                ),
                after_anchor,
            )
            .limit(1)
        ).first()
        is not None
    )
    return ForkSourceState(
        anchor_author=str(anchor["author"] or "").strip() or None,
        anchor_type=str(anchor["type"] or "").strip() or None,
        latest_after_anchor_author=latest_after_anchor_author or None,
        latest_after_anchor_type=latest_after_anchor_type or None,
        has_messages_after_anchor=latest_after_anchor is not None,
        has_terminal_agent_output_after_anchor=has_terminal_agent_output_after_anchor,
        has_input_turn_after_anchor=has_input_turn_after_anchor,
        anchor_activity_role=activity_role_for(
            str(anchor["type"] or "").strip(),
            _load_metadata(anchor["metadata_json"]),
        ),
    )


def fork_source_state(fork: dict[str, Any] | None) -> ForkSourceState:
    """Return source transcript state relative to the fork reservation anchor."""

    if not isinstance(fork, dict):
        return ForkSourceState()
    source_session_id = _clean_optional(fork.get("source_session_id"))
    source_message_id = _clean_optional(fork.get("source_message_id"))
    if not source_session_id or not source_message_id:
        return ForkSourceState()

    from storage.db import get_cached_sqlite_engine
    from storage.importer import ensure_sqlite_state, resolve_primary_platform_from_config

    ensure_sqlite_state(primary_platform=resolve_primary_platform_from_config(paths.get_state_dir()))
    engine = get_cached_sqlite_engine(paths.get_sqlite_state_path())
    try:
        with engine.connect() as conn:
            state = _fork_source_state_on_conn(conn, source_session_id, source_message_id)
            return state if state is not None else ForkSourceState()
    except Exception as exc:
        import logging

        logging.getLogger(__name__).warning(
            "Failed to inspect fork source state for %s after %s: %s",
            source_session_id,
            source_message_id,
            exc,
        )
        return ForkSourceState()


def can_use_native_tip_fork(
    fork: Mapping[str, Any] | None,
    *,
    db_path: Optional[Path] = None,
) -> bool:
    """Whether a tip-only native fork (such as ACP ``session/fork``) matches the reserved boundary.

    Returns ``False`` when the reservation requires trimming a running turn or when
    the source session has advanced past ``source_message_id`` (new messages/turns
    or an active turn/run), so the backend adapter falls back to a fresh session
    with a bounded summary handoff instead of inheriting post-reservation turns.
    Degrades safely to ``True`` when no persisted DB boundary exists.
    """

    if not isinstance(fork, Mapping):
        return False
    if bool(fork.get("trim_latest_running_turn")):
        return False

    source_session_id = _clean_optional(
        fork.get("source_session_id") or fork.get("fork_source_session_id")
    )
    if not source_session_id:
        return True

    source_message_id = _clean_optional(
        fork.get("source_message_id") or fork.get("fork_source_message_id")
    )
    path = db_path or paths.get_sqlite_state_path()
    if not path.is_file():
        return True

    from sqlalchemy import select
    from sqlalchemy.exc import OperationalError

    from storage.db import get_cached_sqlite_engine
    from storage.models import agent_runs, agent_sessions, messages, session_turns

    engine = get_cached_sqlite_engine(path, read_only=True)
    try:
        with engine.connect() as conn:
            source_exists = (
                conn.execute(
                    select(agent_sessions.c.id)
                    .where(agent_sessions.c.id == source_session_id)
                    .limit(1)
                ).first()
                is not None
            )
            if not source_exists:
                return True

            has_active_turn = (
                conn.execute(
                    select(session_turns.c.id)
                    .where(
                        session_turns.c.session_id == source_session_id,
                        session_turns.c.state.in_(("starting", "active")),
                    )
                    .limit(1)
                ).first()
                is not None
            )
            if has_active_turn:
                return False

            has_active_run = (
                conn.execute(
                    select(agent_runs.c.id)
                    .where(
                        agent_runs.c.session_id == source_session_id,
                        agent_runs.c.status.in_(ACTIVE_SOURCE_RUN_STATUSES),
                    )
                    .limit(1)
                ).first()
                is not None
            )
            if has_active_run:
                return False

            if not source_message_id:
                has_any_anchor_msg = (
                    conn.execute(
                        select(messages.c.id)
                        .where(
                            messages.c.session_id == source_session_id,
                            messages.c.type.in_(_FORK_ANCHOR_TYPES),
                        )
                        .limit(1)
                    ).first()
                    is not None
                )
                return not has_any_anchor_msg

            state = _fork_source_state_on_conn(conn, source_session_id, source_message_id)
            if state is None:
                return False
            if (
                state.has_messages_after_anchor
                or state.has_input_turn_after_anchor
                or state.has_terminal_agent_output_after_anchor
            ):
                return False
            return True
    except OperationalError as exc:
        if "no such table" in str(exc).lower():
            return True
        import logging

        logging.getLogger(__name__).warning(
            "Failed to verify native fork boundary for %s after %s: %s",
            source_session_id,
            source_message_id,
            exc,
        )
        return False
    except Exception as exc:
        import logging

        logging.getLogger(__name__).warning(
            "Failed to verify native fork boundary for %s after %s: %s",
            source_session_id,
            source_message_id,
            exc,
        )
        return False


def fork_source_has_agent_output_after_anchor(fork: dict[str, Any] | None) -> bool:
    """Whether the source produced terminal agent output after the fork anchor."""

    return fork_source_state(fork).has_terminal_agent_output_after_anchor


def fork_anchor_is_terminal_agent_output(fork: dict[str, Any] | None) -> bool:
    """Whether the reservation anchor already points at a completed agent row."""

    return fork_source_state(fork).anchor_is_terminal_agent_output


def build_fork_summary_handoff_text(
    pending_fork: Mapping[str, Any],
    *,
    backend: str,
    db_path: Optional[Path] = None,
    budget: Optional[int] = None,
    source_message_id: Optional[str] = None,
) -> str:
    """Build a bounded summary handoff when native session fork is unavailable."""

    from core.session_handoff import (
        HANDOFF_BUDGET_CHARS,
        build_fork_summary_handoff,
        render_fork_summary_handoff,
    )

    source_session_id = str(
        pending_fork.get("source_session_id") or pending_fork.get("fork_source_session_id") or ""
    ).strip()
    effective_source_message_id = (
        _clean_optional(source_message_id)
        or _clean_optional(pending_fork.get("source_message_id"))
        or _clean_optional(pending_fork.get("fork_source_message_id"))
    )
    effective_budget = HANDOFF_BUDGET_CHARS if budget is None else budget
    path = db_path or paths.get_sqlite_state_path()
    if source_session_id and path.is_file():
        from storage.db import get_cached_sqlite_engine

        engine = get_cached_sqlite_engine(path, read_only=True)
        with engine.connect() as conn:
            return build_fork_summary_handoff(
                conn,
                source_session_id,
                backend=backend,
                source_message_id=effective_source_message_id,
                budget=effective_budget,
            )

    return render_fork_summary_handoff(
        source_session_id,
        backend=backend,
        messages=(),
        has_older=False,
        budget=effective_budget,
    )


def record_fork_handoff_mode(
    session_id: str,
    *,
    mode: str,
    pending: bool | None = None,
    db_path: Optional[Path] = None,
) -> bool:
    """Persist how a forked session was materialized (``native`` or ``summary_handoff``)."""

    cleaned_id = _clean_optional(session_id)
    cleaned_mode = _clean_optional(mode)
    if not cleaned_id or not cleaned_mode:
        return False

    path = db_path or paths.get_sqlite_state_path()
    if not path.is_file():
        return False

    from sqlalchemy import select, update
    from sqlalchemy.exc import OperationalError

    from storage.agent_session_rows import reserve_write_lock
    from storage.db import get_cached_sqlite_engine
    from storage.models import agent_sessions

    engine = get_cached_sqlite_engine(path)
    try:
        with engine.begin() as conn:
            reserve_write_lock(conn)
            row = conn.execute(
                select(agent_sessions.c.metadata_json)
                .where(agent_sessions.c.id == cleaned_id)
                .limit(1)
            ).mappings().first()
            if row is None:
                return False
            metadata = _load_metadata(row["metadata_json"])
            changed = False
            if metadata.get("fork_handoff_mode") != cleaned_mode:
                metadata["fork_handoff_mode"] = cleaned_mode
                changed = True
            if pending is True:
                if metadata.get("fork_handoff_pending") is not True:
                    metadata["fork_handoff_pending"] = True
                    changed = True
            elif pending is False:
                if "fork_handoff_pending" in metadata:
                    metadata.pop("fork_handoff_pending", None)
                    changed = True
            if not changed:
                return True
            conn.execute(
                update(agent_sessions)
                .where(agent_sessions.c.id == cleaned_id)
                .values(metadata_json=json.dumps(metadata, ensure_ascii=False))
            )
            return True
    except OperationalError as exc:
        if "no such table" in str(exc).lower():
            return False
        raise


def clear_pending_fork_handoff(
    session_id: str,
    *,
    db_path: Optional[Path] = None,
) -> bool:
    """Clear the pending summary-fork handoff flag once the first prompt is accepted."""

    cleaned_id = _clean_optional(session_id)
    if not cleaned_id:
        return False

    path = db_path or paths.get_sqlite_state_path()
    if not path.is_file():
        return False

    from sqlalchemy import select, update
    from sqlalchemy.exc import OperationalError

    from storage.agent_session_rows import reserve_write_lock
    from storage.db import get_cached_sqlite_engine
    from storage.models import agent_sessions

    engine = get_cached_sqlite_engine(path)
    try:
        with engine.begin() as conn:
            reserve_write_lock(conn)
            row = conn.execute(
                select(agent_sessions.c.metadata_json)
                .where(agent_sessions.c.id == cleaned_id)
                .limit(1)
            ).mappings().first()
            if row is None:
                return False
            metadata = _load_metadata(row["metadata_json"])
            if "fork_handoff_pending" not in metadata:
                return False
            metadata.pop("fork_handoff_pending", None)
            conn.execute(
                update(agent_sessions)
                .where(agent_sessions.c.id == cleaned_id)
                .values(metadata_json=json.dumps(metadata, ensure_ascii=False))
            )
            return True
    except OperationalError as exc:
        if "no such table" in str(exc).lower():
            return False
        raise


def pending_summary_fork_handoff_for_session(
    session_id: str,
    *,
    db_path: Optional[Path] = None,
) -> dict[str, Any] | None:
    """Return fork metadata if the session still owes its first summary-fork handoff."""

    cleaned_id = _clean_optional(session_id)
    if not cleaned_id:
        return None

    path = db_path or paths.get_sqlite_state_path()
    if not path.is_file():
        return None

    from sqlalchemy import select
    from sqlalchemy.exc import OperationalError

    from storage.db import get_cached_sqlite_engine
    from storage.models import agent_sessions

    engine = get_cached_sqlite_engine(path, read_only=True)
    try:
        with engine.connect() as conn:
            row = conn.execute(
                select(agent_sessions.c.metadata_json)
                .where(agent_sessions.c.id == cleaned_id)
                .limit(1)
            ).mappings().first()
            if row is None:
                return None
            metadata = _load_metadata(row["metadata_json"])
            if (
                metadata.get("fork_handoff_mode") != FORK_HANDOFF_MODE_SUMMARY
                or not bool(metadata.get("fork_handoff_pending"))
            ):
                return None
            return fork_metadata_from_session_metadata(metadata)
    except OperationalError as exc:
        if "no such table" in str(exc).lower():
            return None
        raise


def _load_metadata(value: Any) -> dict[str, Any]:
    try:
        loaded = json.loads(value or "{}")
    except (TypeError, ValueError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _clean_optional(value: Any) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _parse_utc_timestamp(value: Any) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _emitted_micros(row_id: Any, timestamp: datetime) -> int:
    identity = str(row_id or "")
    if len(identity) >= 19 and identity[3] == "_":
        try:
            return int(identity[4:19], 16)
        except ValueError:
            pass
    return int(timestamp.timestamp() * 1_000_000)


def _forked_session_title(source_title: str, lang: str = "en") -> str:
    return t("fork.title", lang, title=source_title) if source_title else t("fork.titleUntitled", lang)


def _antigravity_fork_step(
    conn: Any, session_id: str, native_session_id: str, message_id: Optional[str], *, explicit: bool,
) -> Optional[str]:
    """Step ids are local to one native conversation. Older replies only have a transcript boundary."""
    from sqlalchemy import select

    from storage.models import messages

    row = conn.execute(
        select(messages.c.metadata_json).where(
            messages.c.session_id == session_id, messages.c.id == message_id,
            messages.c.author == "agent", messages.c.type == "result",
        )
    ).first()
    metadata = _load_metadata(row[0]) if row else {}
    if not row or metadata.get("detached"):
        if explicit:
            raise SessionForkError("--fork-after-message needs an agent result ID from the source Session")
        return None
    step = metadata.get("antigravity_step")
    if isinstance(step, dict) and step.get("session") == native_session_id:
        return _clean_optional(step.get("message"))
    return None


def _latest_source_message_anchor(conn: Any, source_session_id: str) -> SourceMessageAnchor:
    from sqlalchemy import select

    from storage.messages_service import transcript_order_value
    from storage.models import agent_events, message_deliveries, messages, session_turns

    active_initial = conn.execute(
        select(
            messages.c.id,
            messages.c.author,
            messages.c.type,
            message_deliveries.c.state.label("delivery_state"),
            session_turns.c.start_attempt_id,
        )
        .select_from(
            session_turns.join(
                message_deliveries,
                message_deliveries.c.id == session_turns.c.initial_delivery_id,
            ).outerjoin(
                messages,
                messages.c.id == message_deliveries.c.message_id,
            )
        )
        .where(
            session_turns.c.session_id == source_session_id,
            session_turns.c.state.in_(("starting", "active")),
        )
        .order_by(session_turns.c.created_at.desc(), session_turns.c.id.desc())
        .limit(1)
    ).mappings().first()
    if active_initial is not None and active_initial["id"] is not None:
        return SourceMessageAnchor(
            message_id=str(active_initial["id"]),
            author=str(active_initial["author"] or "").strip() or None,
            message_type=str(active_initial["type"] or "").strip() or None,
            start_attempt_id=active_initial["start_attempt_id"],
        )
    pre_materialized_start = bool(
        active_initial is not None
        and active_initial["delivery_state"] == "claimed"
    )

    start_attempt_id = active_initial["start_attempt_id"] if pre_materialized_start else None
    row = conn.execute(
        select(messages.c.id, messages.c.author, messages.c.type, messages.c.created_at)
        .where(
            messages.c.session_id == source_session_id,
            messages.c.type.in_(_FORK_ANCHOR_TYPES),
        )
        .order_by(transcript_order_value().desc(), messages.c.id.desc())
        .limit(1)
    ).mappings().first()
    if row is None:
        return SourceMessageAnchor(running_turn=pre_materialized_start, start_attempt_id=start_attempt_id)
    latest_turn = conn.execute(
        select(
            session_turns.c.state,
            session_turns.c.terminal_outcome,
            session_turns.c.terminal_at,
        )
        .where(session_turns.c.session_id == source_session_id)
        .where(
            session_turns.c.terminal_outcome.is_(None)
            | (session_turns.c.terminal_outcome != "not_written")
        )
        .order_by(session_turns.c.created_at.desc(), session_turns.c.id.desc())
        .limit(1)
    ).mappings().first()
    silent_terminal = conn.execute(
        select(
            agent_events.c.id,
            agent_events.c.created_at,
            agent_events.c.metadata_json,
        )
        .where(
            agent_events.c.session_id == source_session_id,
            agent_events.c.event_type == "silent_terminal",
        )
        .order_by(agent_events.c.created_at.desc(), agent_events.c.id.desc())
        .limit(1)
    ).mappings().first()
    terminal_candidates: list[tuple[int, str]] = []
    if latest_turn is not None and latest_turn["state"] == "terminal":
        terminal_at = _parse_utc_timestamp(latest_turn["terminal_at"])
        if terminal_at is not None:
            terminal_candidates.append(
                (
                    int(terminal_at.timestamp() * 1_000_000),
                    str(latest_turn["terminal_outcome"] or "completed"),
                )
            )
    if silent_terminal is not None:
        terminal_at = _parse_utc_timestamp(silent_terminal["created_at"])
        if terminal_at is not None:
            metadata = _load_metadata(silent_terminal["metadata_json"])
            event_id = metadata.get("legacy_message_id") or silent_terminal["id"]
            terminal_candidates.append(
                (
                    _emitted_micros(event_id, terminal_at),
                    str(metadata.get("terminal_outcome") or "completed"),
                )
            )
    message_at = _parse_utc_timestamp(row["created_at"])
    latest_terminal = max(terminal_candidates, default=None)
    if (
        message_at is not None
        and latest_terminal is not None
        and latest_terminal[0] >= _emitted_micros(row["id"], message_at)
    ):
        return SourceMessageAnchor(
            message_id=str(row["id"]) if row["id"] else None,
            author="agent",
            message_type=(
                "error" if latest_terminal[1] == "failed" else "result"
            ),
            running_turn=pre_materialized_start,
            start_attempt_id=start_attempt_id,
        )
    return SourceMessageAnchor(
        message_id=str(row["id"]) if row["id"] else None,
        author=str(row["author"] or "").strip() or None,
        message_type=str(row["type"] or "").strip() or None,
        running_turn=pre_materialized_start,
        start_attempt_id=start_attempt_id,
    )


def _source_has_active_agent_run(conn: Any, source_session_id: str) -> bool:
    from sqlalchemy import select

    from storage.models import agent_runs

    return (
        conn.execute(
            select(agent_runs.c.id)
            .where(
                agent_runs.c.session_id == source_session_id,
                agent_runs.c.status.in_(ACTIVE_SOURCE_RUN_STATUSES),
            )
            .order_by(agent_runs.c.created_at.desc(), agent_runs.c.id.desc())
            .limit(1)
        ).scalar_one_or_none()
        is not None
    )


def _opencode_active_poll(conn: Any, native_session_id: str) -> ActivePollInfo | None:
    from sqlalchemy import select

    from config.v2_sessions import ActivePollInfo
    from storage.models import runtime_records

    payload = conn.execute(
        select(runtime_records.c.payload_json).where(
            runtime_records.c.record_type == "active_poll",
            runtime_records.c.record_key == native_session_id,
        )
    ).scalar_one_or_none()
    poll = _load_metadata(payload)
    return ActivePollInfo.from_dict(poll) if poll else None


def _opencode_running_fork_point(
    source_native_session_id: str,
    *,
    protocol: Optional[str] = None,
    start_attempt_id: Optional[str] = None,
    poll: ActivePollInfo | None = None,
) -> OpenCodeForkPoint:
    from modules.agents.native_sessions.opencode import (
        OpenCodeNativeSessionProvider,
        OpenCodeNativeStoreBusyError,
    )

    try:
        return OpenCodeNativeSessionProvider().running_fork_point_before_latest_user(
            source_native_session_id,
            protocol=protocol,
            start_attempt_id=start_attempt_id,
            poll=poll,
            busy_timeout_ms=0,
            raise_on_busy=True,
        )
    except OpenCodeNativeStoreBusyError as exc:
        raise SessionForkError(
            "OpenCode session history is temporarily busy; retry fork in a moment",
            code="session_fork_native_busy",
        ) from exc


def _fork_session_anchor(value: Any, *, source_session_id: str, now: str) -> Optional[str]:
    anchor = _clean_optional(value)
    if not anchor or anchor == source_session_id:
        return None
    suffix = "".join(ch for ch in f"{source_session_id}_{now}" if ch.isalnum())
    return f"{anchor}:fork_{suffix}_{secrets.token_hex(3)}"


def _anchor_for_scope_id(scope_id: Any) -> Optional[str]:
    value = _clean_optional(scope_id)
    if not value:
        return None
    try:
        platform, scope_type, native_id = value.split("::", 2)
    except ValueError:
        return None
    if not (platform and scope_type and native_id):
        return None
    return f"{platform}_{native_id}"
