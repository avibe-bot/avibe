"""OpenCode session bookkeeping.

This module owns per-thread locks and mapping from Slack thread (base_session_id)
to OpenCode session IDs.
"""

from __future__ import annotations

import asyncio
import logging
import os
from config.workdirs import ensure_workdir
import re
import time
from typing import Any, Dict, Optional, Tuple

from core.services.session_fork import fork_source_state, pending_native_fork
from modules.agents.native_sessions.opencode import OpenCodeNativeSessionProvider
from modules.agents.base import AgentRequest, BaseAgent
from vibe.message_identity import is_input_turn

from .server import OpenCodeServerClient, list_session_messages, writes_stable_v1_message_id
from .v2_client import (
    PROTOCOL_V1,
    PROTOCOL_V2,
    OpenCodeForkBoundaryUnavailableError,
    OpenCodeHistoryContinuityError,
)

OPENCODE_CONTINUITY_MARKER = "opencode_continuity"


class OpenCodeResumeUnavailableError(RuntimeError):
    """The OpenCode session associated with this conversation can no longer be
    validated on the server. Raised instead of silently creating a fresh session,
    so the user is told the context is gone (product decision: no silent
    fallbacks)."""

    def __init__(self, session_id: str) -> None:
        self.session_id = session_id
        super().__init__(
            f"Could not resume the previous OpenCode session ({session_id}); it may have expired. "
            "Not creating a new one to avoid silently losing context — start a new session to continue."
        )


logger = logging.getLogger(__name__)


_OPENCODE_MESSAGE_ID_RE = re.compile(r"^msg_([0-9a-fA-F]{12})")
_OPENCODE_ID_CLOCK_BITS = 48
_OPENCODE_ID_COUNTER_BITS = 12
_OPENCODE_ID_CLOCK_MODULUS = 1 << _OPENCODE_ID_CLOCK_BITS
_OPENCODE_ID_CLOCK_PERIOD_MS = 1 << (
    _OPENCODE_ID_CLOCK_BITS - _OPENCODE_ID_COUNTER_BITS
)
_OPENCODE_TIME_ORDERED_MESSAGES_VERSION = (1, 18, 15)


RequestSessionTuple = Tuple[str, str, str]


def _message_id_clock_value(message_id: object) -> Optional[int]:
    match = _OPENCODE_MESSAGE_ID_RE.match(str(message_id or ""))
    return int(match.group(1), 16) if match else None


def _message_created_at(message: Dict[str, Any]) -> Optional[float]:
    info = message.get("info") or {}
    time_info = info.get("time") or {}
    created = time_info.get("created")
    if not isinstance(created, (int, float)):
        return None
    return float(created)


def _uses_legacy_message_ordering(version: Optional[str]) -> bool:
    match = re.match(r"^v?(\d+)\.(\d+)\.(\d+)", str(version or "").strip())
    if not match:
        return False
    parsed = tuple(int(part) for part in match.groups())
    return parsed < _OPENCODE_TIME_ORDERED_MESSAGES_VERSION


def requires_message_order_repair(
    messages: list[Dict[str, Any]],
    *,
    now_ms: Optional[int] = None,
) -> bool:
    """Detect histories that legacy OpenCode would order by the wrong message.

    OpenCode <= 1.18.14 encoded a millisecond clock plus counter into only
    48 bits, then selected the latest user/assistant message by lexicographic
    ID. The clock wrapped in August 2026. A full native fork reassigns IDs in
    creation order, preserving context while making those releases usable.
    """

    candidates: list[tuple[str, str, float, int]] = []
    for message in messages:
        info = message.get("info") or {}
        role = str(info.get("role") or "")
        if role not in {"user", "assistant"}:
            continue
        message_id = str(info.get("id") or "")
        clock_value = _message_id_clock_value(message_id)
        created_at = _message_created_at(message)
        if clock_value is None or created_at is None:
            continue
        candidates.append((role, message_id, created_at, clock_value))

    for role in ("user", "assistant"):
        role_messages = [candidate for candidate in candidates if candidate[0] == role]
        if len(role_messages) < 2:
            continue
        latest_by_time = max(role_messages, key=lambda candidate: (candidate[2], candidate[1]))
        latest_by_id = max(role_messages, key=lambda candidate: candidate[1])
        if latest_by_time[1] != latest_by_id[1]:
            return True

    if not candidates:
        return False

    current_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
    current_clock = (current_ms << _OPENCODE_ID_COUNTER_BITS) % _OPENCODE_ID_CLOCK_MODULUS
    current_cycle = current_ms // _OPENCODE_ID_CLOCK_PERIOD_MS
    return any(
        int(created_at) // _OPENCODE_ID_CLOCK_PERIOD_MS < current_cycle
        and clock_value > current_clock
        for _role, _message_id, created_at, clock_value in candidates
    )


class OpenCodeSessionManager:
    """Manage OpenCode session ids and concurrency guards."""

    def __init__(self, settings_manager, agent_name: str):
        self._settings_manager = settings_manager
        self._agent_name = agent_name

        self._request_sessions: Dict[str, RequestSessionTuple] = {}
        self._agent_session_ids: Dict[str, str] = {}
        self._session_locks: Dict[str, asyncio.Lock] = {}

    def get_request_session(self, base_session_id: str) -> Optional[RequestSessionTuple]:
        return self._request_sessions.get(base_session_id)

    def set_request_session(
        self,
        base_session_id: str,
        opencode_session_id: str,
        working_path: str,
        session_key: str,
    ) -> None:
        self._request_sessions[base_session_id] = (
            opencode_session_id,
            working_path,
            session_key,
        )

    def pop_request_session(self, base_session_id: str) -> Optional[RequestSessionTuple]:
        self._agent_session_ids.pop(base_session_id, None)
        return self._request_sessions.pop(base_session_id, None)

    def retire_request_session(self, base_session_id: str) -> None:
        """Release disposable Session state after its native turn has settled."""

        self.pop_request_session(base_session_id)
        self._session_locks.pop(base_session_id, None)

    def set_agent_session_id(
        self,
        base_session_id: str,
        agent_session_id: Optional[str],
    ) -> None:
        normalized = str(agent_session_id or "").strip()
        if normalized:
            self._agent_session_ids[base_session_id] = normalized
        else:
            self._agent_session_ids.pop(base_session_id, None)

    def get_agent_session_id(self, base_session_id: str) -> Optional[str]:
        return self._agent_session_ids.get(base_session_id)

    def pop_all_for_session_key(self, session_key: str) -> Dict[str, RequestSessionTuple]:
        matches: Dict[str, RequestSessionTuple] = {}
        for base_id, info in list(self._request_sessions.items()):
            if len(info) >= 3 and info[2] == session_key:
                matches[base_id] = info
        return matches

    def list_for_session_key(self, session_key: str) -> Dict[str, RequestSessionTuple]:
        return {
            base_id: info
            for base_id, info in self._request_sessions.items()
            if len(info) >= 3 and info[2] == session_key
        }

    def list_all(self) -> Dict[str, RequestSessionTuple]:
        return dict(self._request_sessions)

    def _set_request_agent_session_id(self, request: AgentRequest, agent_session_id: Optional[str]) -> None:
        if not agent_session_id:
            return
        payload = dict(request.context.platform_specific or {})
        payload["agent_session_id"] = agent_session_id
        request.context.platform_specific = payload

    def _set_request_native_session_id(self, request: AgentRequest, native_session_id: str) -> None:
        payload = dict(request.context.platform_specific or {})
        target = payload.get("agent_session_target")
        if isinstance(target, dict):
            payload["agent_session_target"] = {
                **target,
                "native_session_id": native_session_id,
            }
        request.context.platform_specific = payload

    def _reserved_agent_session_id(self, request: AgentRequest) -> Optional[str]:
        return BaseAgent._reserved_agent_session_id(request.context)

    async def _resolve_running_fork_point(
        self,
        server: OpenCodeServerClient,
        source_session_id: str,
        directory: str,
        fork: dict,
    ) -> tuple[bool, Optional[str]]:
        if not bool(fork.get("trim_latest_running_turn")):
            return True, None
        if bool(fork.get("opencode_fork_empty_history")):
            return False, None
        idle_id = str(fork.get("opencode_fork_after_idle_id") or "").strip()
        if idle_id:
            if getattr(server, "protocol", PROTOCOL_V1) != PROTOCOL_V2:
                raise OpenCodeForkBoundaryUnavailableError(source_session_id)
            point = await asyncio.to_thread(
                OpenCodeNativeSessionProvider().fork_point_after_idle, source_session_id, idle_id
            )
            if not point.available:
                raise OpenCodeForkBoundaryUnavailableError(source_session_id)
            return True, point.message_id
        message_id = str(fork.get("opencode_fork_message_id") or "").strip()
        if message_id:
            if bool(fork.get("opencode_boundary_from_active_run")):
                return True, message_id
            source_state = fork_source_state(fork)
            anchor_is_running_input = is_input_turn(
                getattr(source_state, "anchor_author", None),
                getattr(source_state, "anchor_type", None),
            )
            if source_state.anchor_is_terminal_agent_output:
                logger.info(
                    "OpenCode running fork for %s kept full history because the source completed before first use",
                    source_session_id,
                )
                return True, None
            if source_state.has_terminal_agent_output_after_anchor and not anchor_is_running_input:
                logger.info(
                    "OpenCode running fork for %s kept full history because the source completed before first use",
                    source_session_id,
                )
                return True, None
            if getattr(source_state, "has_messages_after_anchor", False) and not anchor_is_running_input:
                point = await asyncio.to_thread(
                    self._current_running_fork_point,
                    source_session_id,
                    protocol=getattr(server, "protocol", None),
                )
                if point.available:
                    return (False, None) if point.empty_history else (True, point.message_id)
            return True, message_id
        point = await asyncio.to_thread(
            self._current_running_fork_point,
            source_session_id,
            protocol=getattr(server, "protocol", None),
            start_attempt_id=fork.get("opencode_fork_start_attempt_id"),
        )
        if point.available:
            return (False, None) if point.empty_history else (True, point.message_id)
        if getattr(server, "protocol", PROTOCOL_V1) == PROTOCOL_V2:
            source_state = fork_source_state(fork)
            if source_state.anchor_is_terminal_agent_output or (
                source_state.has_terminal_agent_output_after_anchor
                and not is_input_turn(
                    getattr(source_state, "anchor_author", None),
                    getattr(source_state, "anchor_type", None),
                )
            ):
                return True, None
            raise OpenCodeForkBoundaryUnavailableError(source_session_id)
        logger.warning(
            "OpenCode running fork for %s has no persisted fork point; preserving source history",
            source_session_id,
        )
        return True, None

    def _current_running_fork_point(
        self,
        source_session_id: str,
        *,
        protocol: Optional[str] = None,
        start_attempt_id: Optional[str] = None,
    ):
        sessions = getattr(self._settings_manager, "sessions", self._settings_manager)
        get_poll = getattr(sessions, "get_active_poll", None)
        poll = get_poll(source_session_id) if protocol != PROTOCOL_V2 and callable(get_poll) else None
        return OpenCodeNativeSessionProvider().running_fork_point_before_latest_user(
            source_session_id,
            include_completed_assistant_tail=False,
            protocol=protocol,
            start_attempt_id=start_attempt_id,
            poll=poll,
        )

    def ensure_agent_session_id(self, request: AgentRequest, session_anchor: str) -> Optional[str]:
        reserved_target_id = self._reserved_agent_session_id(request)
        use_backend_anchor = BaseAgent._uses_namespaced_backend_session(request.context)
        if reserved_target_id and not use_backend_anchor:
            self._set_request_agent_session_id(request, reserved_target_id)
            return reserved_target_id
        sessions = getattr(self._settings_manager, "sessions", self._settings_manager)
        ensure = getattr(sessions, "ensure_agent_session_id", None)
        if callable(ensure):
            agent_session_id = ensure(request.session_key, self._agent_name, session_anchor)
        else:
            getter = getattr(sessions, "get_agent_session_row_id", None)
            agent_session_id = (
                getter(request.session_key, session_anchor, self._agent_name)
                if callable(getter)
                else None
            )
        self._set_request_agent_session_id(
            request,
            reserved_target_id if use_backend_anchor and reserved_target_id else agent_session_id,
        )
        return agent_session_id

    def bind_agent_session_id(
        self,
        request: AgentRequest,
        session_anchor: str,
        opencode_session_id: str,
    ) -> Optional[str]:
        sessions = getattr(self._settings_manager, "sessions", self._settings_manager)
        reserved_id = self._reserved_agent_session_id(request)
        use_backend_anchor = BaseAgent._uses_namespaced_backend_session(request.context)
        if reserved_id and not use_backend_anchor:
            bind_by_id = getattr(sessions, "bind_agent_session_by_id", None)
            if callable(bind_by_id):
                agent_session_id = bind_by_id(
                    reserved_id,
                    opencode_session_id,
                    workdir=request.working_path,
                    vibe_agent_id=request.vibe_agent_id,
                    vibe_agent_name=request.vibe_agent_name,
                    vibe_agent_backend=request.vibe_agent_backend,
                )
                if agent_session_id:
                    self._set_request_agent_session_id(request, agent_session_id)
                    return agent_session_id
            self._set_request_agent_session_id(request, reserved_id)
            return reserved_id
        binder = getattr(sessions, "bind_agent_session", None)
        if callable(binder):
            agent_session_id = binder(
                request.session_key,
                self._agent_name,
                session_anchor,
                opencode_session_id,
                workdir=request.working_path,
            )
        else:
            sessions.set_agent_session_mapping(
                request.session_key,
                self._agent_name,
                session_anchor,
                opencode_session_id,
            )
            agent_session_id = None
        if not agent_session_id:
            agent_session_id = self.ensure_agent_session_id(request, session_anchor)
        else:
            self._set_request_agent_session_id(
                request,
                reserved_id if use_backend_anchor and reserved_id else agent_session_id,
            )
        return agent_session_id

    async def repair_message_order(
        self,
        request: AgentRequest,
        server: OpenCodeServerClient,
        session_id: str,
        messages: list[Dict[str, Any]],
    ) -> str:
        """Reindex a wrapped OpenCode history without dropping context."""

        if getattr(server, "protocol", PROTOCOL_V1) != PROTOCOL_V1 or writes_stable_v1_message_id(server):
            return session_id
        if not requires_message_order_repair(messages):
            return session_id

        runtime_version = await server.get_version()
        if not runtime_version and getattr(server, "protocol", PROTOCOL_V1) == PROTOCOL_V1:
            runtime_version = getattr(server, "binary_version", None)
        if not _uses_legacy_message_ordering(runtime_version):
            logger.info(
                "No legacy message ordering confirmed for OpenCode %s; leaving session %s unchanged",
                runtime_version,
                session_id,
            )
            return session_id

        session_data = await server.fork_session(
            session_id,
            directory=request.working_path,
            message_id=None,
        )
        repaired_session_id = str(session_data.get("id") or "").strip()
        if not repaired_session_id:
            raise RuntimeError(f"OpenCode returned no session ID while repairing wrapped history {session_id}")

        payload = request.context.platform_specific or {}
        target = payload.get("agent_session_target") if isinstance(payload, dict) else None
        agent_session_id = (
            str(target.get("id") or "").strip()
            if isinstance(target, dict)
            else ""
        ) or str(payload.get("agent_session_id") or "").strip()
        sessions = getattr(self._settings_manager, "sessions", self._settings_manager)
        replace_native = getattr(sessions, "replace_agent_session_native", None)
        if not agent_session_id or not callable(replace_native):
            raise RuntimeError(
                f"Cannot persist repaired OpenCode session {repaired_session_id}: "
                "the Avibe session replacement API is unavailable"
            )
        replaced_id = replace_native(
            agent_session_id,
            expected_native_session_id=session_id,
            replacement_native_session_id=repaired_session_id,
        )
        if not replaced_id:
            raise RuntimeError(
                f"Cannot persist repaired OpenCode session {repaired_session_id}: "
                f"Avibe session {agent_session_id} no longer points to {session_id}"
            )
        self._set_request_agent_session_id(request, replaced_id)
        self._set_request_native_session_id(request, repaired_session_id)
        logger.warning(
            "Reindexed OpenCode session %s as %s for Avibe session %s after detecting non-monotonic message IDs",
            session_id,
            repaired_session_id,
            replaced_id,
        )
        return repaired_session_id

    def get_session_lock(self, base_session_id: str) -> asyncio.Lock:
        if base_session_id not in self._session_locks:
            self._session_locks[base_session_id] = asyncio.Lock()
        return self._session_locks[base_session_id]

    async def wait_for_session_idle(
        self,
        server: OpenCodeServerClient,
        session_id: str,
        directory: str,
        timeout_seconds: float = 15.0,
    ) -> None:
        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            try:
                messages = await list_session_messages(server, session_id, directory, tail_only=True)
            except Exception as err:
                logger.debug(f"Failed to poll OpenCode session {session_id} for idle: {err}")
                await asyncio.sleep(1.0)
                continue

            in_progress = False
            for message in messages:
                info = message.get("info", {})
                if info.get("role") != "assistant":
                    continue
                time_info = info.get("time") or {}
                if not time_info.get("completed"):
                    in_progress = True
                    break

            if not in_progress:
                return

            await asyncio.sleep(1.0)

        logger.warning(
            "OpenCode session %s did not reach idle state within %.1fs",
            session_id,
            timeout_seconds,
        )

    async def ensure_working_dir(self, working_path: str) -> None:
        if not os.path.exists(working_path):
            ensure_workdir(working_path)

    async def get_or_create_session_id(self, request: AgentRequest, server: OpenCodeServerClient) -> Optional[str]:
        """Get a cached OpenCode session id, or create a new session.

        The session anchor is the bare base (the thread's identity), independent
        of the working directory: OpenCode takes the directory as a PER-REQUEST
        param (``x-opencode-directory``), so ONE session per ``(scope, anchor)`` is
        reused across cwds. (New session model: one thread → one session → one
        backend; the cwd is metadata on the ``workdir`` column, never part of the
        key.)
        """

        sessions = getattr(self._settings_manager, "sessions", self._settings_manager)

        anchor = request.base_session_id
        self.ensure_agent_session_id(request, anchor)

        # Prefer the native bound to the RESERVED workbench row (by PK): the by-PK
        # bind WRITE and this resume READ must agree, else avibe forks a fresh
        # session after a restart (context loss). IM/CLI turns (no reserved target)
        # fall back to the (scope, anchor) projection. The server-validation below
        # still handles a reserved native the server no longer knows.
        use_backend_anchor = BaseAgent._uses_namespaced_backend_session(request.context)
        session_id = (
            None if use_backend_anchor else BaseAgent._reserved_native_session_id(request.context, self._agent_name)
        ) or await asyncio.to_thread(
            sessions.get_agent_session_id,
            request.session_key,
            anchor,
            self._agent_name,
        )

        if not session_id:
            fork = pending_native_fork(request.context, self._agent_name)
            try:
                if fork:
                    wait_mig = getattr(server, "wait_for_migration", None)
                    if callable(wait_mig):
                        await wait_mig()
                    fork_source = str(fork.get("source_native_session_id") or "").strip()
                    source_session_id = str(fork.get("source_session_id") or "").strip() or None
                    await verify_session_checkpoint_history(
                        sessions,
                        source_session_id,
                        fork_source,
                        server,
                        request.working_path,
                        backend=self._agent_name,
                    )
                    should_fork, message_id = await self._resolve_running_fork_point(
                        server,
                        fork_source,
                        request.working_path,
                        fork,
                    )
                    if should_fork:
                        session_data = await server.fork_session(
                            fork_source,
                            directory=request.working_path,
                            message_id=message_id,
                        )
                    else:
                        session_data = await server.create_session(
                            directory=request.working_path,
                        )
                else:
                    session_data = await server.create_session(
                        directory=request.working_path,
                    )
                session_id = session_data.get("id")
                if session_id:
                    self.bind_agent_session_id(request, anchor, session_id)
                    if fork:
                        logger.info(
                            "Forked OpenCode session %s from %s for %s",
                            session_id,
                            str(fork.get("source_native_session_id") or "").strip(),
                            request.base_session_id,
                        )
                    else:
                        logger.info(f"Created OpenCode session {session_id} for {request.base_session_id}")
            except (OpenCodeForkBoundaryUnavailableError, OpenCodeHistoryContinuityError):
                raise
            except Exception as e:
                logger.error(f"Failed to create OpenCode session: {e}", exc_info=True)
                return None
            return session_id

        wait_mig = getattr(server, "wait_for_migration", None)
        if callable(wait_mig):
            await wait_mig()
        # raise_on_error=True so a transport/connection failure propagates as a
        # transient server error (handled by the normal error path) rather than
        # being mislabeled as expiry — only a genuine "not found" (None) is
        # treated as context loss below.
        existing = await server.get_session(session_id, request.working_path, raise_on_error=True)
        if existing:
            self.bind_agent_session_id(request, anchor, session_id)
            return session_id

        # FAIL LOUD: an existing mapped session the server says is gone is context
        # loss — surface it rather than silently creating a fresh session (product
        # decision: no silent fallbacks). A fresh session is only created when
        # there was NO prior mapping (handled above).
        raise OpenCodeResumeUnavailableError(session_id)


def read_continuity_checkpoint(
    sessions: Any,
    agent_session_id: Optional[str],
    native_session_id: str,
    *,
    backend: str = "opencode",
) -> Optional[Dict[str, Any]]:
    if not agent_session_id or not native_session_id:
        return None
    getter = getattr(sessions, "get_agent_session_runtime_marker", None)
    if not callable(getter):
        return None
    marker = getter(
        agent_session_id,
        backend=backend,
        native_session_id=native_session_id,
        key=OPENCODE_CONTINUITY_MARKER,
    )
    if not isinstance(marker, dict):
        return None
    if str(marker.get("native_session_id") or "") != native_session_id:
        return None
    return marker


def is_native_opencode_message_id(message_id: object) -> bool:
    """Whether *message_id* is a real native OpenCode message ID rather than an Avibe-fabricated marker."""
    value = str(message_id or "").strip()
    return bool(value) and not value.startswith("avibe-")


def newest_native_message_id(
    messages: list[Dict[str, Any]],
    baseline_message_ids: Optional[set[str]] = None,
) -> Optional[str]:
    """Return the newest real native post-baseline message ID from *messages*, if any."""
    baseline = baseline_message_ids or set()
    for message in reversed(messages):
        if not isinstance(message, dict):
            continue
        msg_id = str((message.get("info") or {}).get("id") or "").strip()
        if msg_id and msg_id not in baseline and is_native_opencode_message_id(msg_id):
            return msg_id
    return None


def write_continuity_checkpoint(
    sessions: Any,
    agent_session_id: Optional[str],
    native_session_id: str,
    *,
    protocol: str,
    last_completed_message_id: str,
    backend: str = "opencode",
) -> None:
    if not agent_session_id or not native_session_id or not is_native_opencode_message_id(last_completed_message_id):
        return
    setter = getattr(sessions, "set_agent_session_runtime_marker", None)
    if not callable(setter):
        return
    existing = read_continuity_checkpoint(sessions, agent_session_id, native_session_id, backend=backend)
    if isinstance(existing, dict):
        # Never allow a late V1 settlement to downgrade a newer V2 checkpoint.
        if existing.get("protocol") == PROTOCOL_V2 and protocol == PROTOCOL_V1:
            return
        turn_seq = int(existing.get("turn_seq") or 0) + 1
    else:
        turn_seq = 1
    setter(
        agent_session_id,
        backend=backend,
        native_session_id=native_session_id,
        key=OPENCODE_CONTINUITY_MARKER,
        value={
            "native_session_id": native_session_id,
            "protocol": protocol,
            "last_completed_message_id": last_completed_message_id,
            "turn_seq": turn_seq,
        },
    )


def verify_session_continuity(
    sessions: Any,
    agent_session_id: Optional[str],
    native_session_id: str,
    server: Any,
    messages: list[Dict[str, Any]],
    *,
    backend: str = "opencode",
    checkpoint: Optional[Dict[str, Any]] = None,
) -> None:
    resolved_checkpoint = (
        checkpoint
        if checkpoint is not None
        else read_continuity_checkpoint(sessions, agent_session_id, native_session_id, backend=backend)
    )
    if not resolved_checkpoint:
        return
    expected_id = str(resolved_checkpoint.get("last_completed_message_id") or "").strip()
    if not expected_id:
        return
    present_ids = {
        str((msg.get("info") or {}).get("id") or "")
        for msg in messages
        if isinstance(msg, dict)
    }
    if expected_id in present_ids:
        return
    saved_protocol = str(resolved_checkpoint.get("protocol") or PROTOCOL_V1)
    current_protocol = getattr(server, "protocol", PROTOCOL_V1)
    if saved_protocol == PROTOCOL_V2 and current_protocol == PROTOCOL_V1:
        raise OpenCodeHistoryContinuityError(
            "downgrade",
            f"Session {native_session_id} has OpenCode 2.x history ({expected_id}) not visible in OpenCode 1.x.",
        )
    raise OpenCodeHistoryContinuityError(
        "missing_history",
        f"Expected saved message {expected_id} is missing from OpenCode session {native_session_id}.",
    )


async def verify_session_checkpoint_history(
    sessions: Any,
    agent_session_id: Optional[str],
    native_session_id: str,
    server: Any,
    directory: str,
    *,
    already_read_messages: Optional[list[Dict[str, Any]]] = None,
    already_read_is_bounded: bool = True,
    backend: str = "opencode",
) -> Optional[list[Dict[str, Any]]]:
    """Verify saved continuity evidence without disturbing a caller's active-turn read boundary.

    When *already_read_messages* already covers the saved checkpoint (or came from an
    unbounded read / V1 server), verifies in place with zero extra HTTP calls.
    Otherwise performs a bounded ``stop_at_ids={expected_id}`` lookup and verifies it.
    """
    checkpoint = await asyncio.to_thread(
        read_continuity_checkpoint,
        sessions,
        agent_session_id,
        native_session_id,
        backend=backend,
    )
    if not checkpoint:
        return already_read_messages
    expected_id = str(checkpoint.get("last_completed_message_id") or "").strip()
    if not expected_id:
        return already_read_messages
    messages = already_read_messages
    need_lookup = messages is None or (
        already_read_is_bounded
        and getattr(server, "protocol", PROTOCOL_V1) == PROTOCOL_V2
        and not any(
            str((msg.get("info") or {}).get("id") or "").strip() == expected_id
            for msg in messages
            if isinstance(msg, dict)
        )
    )
    if need_lookup:
        try:
            messages = await list_session_messages(
                server,
                native_session_id,
                directory,
                stop_at_ids={expected_id},
            )
        except Exception as err:
            raise OpenCodeHistoryContinuityError(
                "read_failed",
                f"Could not verify saved OpenCode session history before continuing: {err}",
            ) from err
    verify_session_continuity(
        sessions,
        agent_session_id,
        native_session_id,
        server,
        messages or [],
        backend=backend,
        checkpoint=checkpoint,
    )
    return messages
