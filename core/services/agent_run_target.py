"""Resolve the concrete execution target for an agent turn.

This module is the shared boundary between product surfaces (IM, Workbench,
scheduled follow-ups) and backend agents.  The key rule is that an existing
``agent_sessions`` row owns its execution cwd; scope settings only seed new
sessions.
"""

from __future__ import annotations

import logging
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Optional

from sqlalchemy import Connection, Engine, select, update

from core.message_context import (
    implicit_scheduled_agent,
    build_context_session_key,
    build_thread_session_anchor,
    build_thread_session_anchor_candidates,
    resolve_context_settings_key,
    resolve_context_thread_id,
)
from core.services.session_show_workdir import relocated_show_workdir
from config.workdirs import ensure_workdir
from config.v2_settings import BotRoute, make_thread_native_id
from modules.im import MessageContext
from modules.agents.catalog import AGENT_BACKENDS
from storage.agent_session_rows import (
    require_runnable_session,
    SESSION_PROJECT_BASE_METADATA_KEY,
    create_agent_session_row,
    get_or_create_agent_session_row,
    utc_now_iso,
)
from storage.configured_assistants import configured_id
from storage.models import agent_sessions, configured_assistants, scope_settings, scopes
from storage.settings_service import room_handles

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class AgentRunTarget:
    platform: str
    settings_key: str
    session_key: str
    session_anchor: str
    workdir: str
    source: str
    project_base: Optional[str] = None
    scope_id: Optional[str] = None
    scope_type: Optional[str] = None
    agent_session_id: Optional[str] = None
    agent_id: Optional[str] = None
    agent_name: Optional[str] = None
    agent_backend: Optional[str] = None
    agent_variant: Optional[str] = None
    model: Optional[str] = None
    reasoning_effort: Optional[str] = None
    native_session_id: Optional[str] = None
    visibility: str = "foreground"

    def to_payload(self) -> dict[str, Any]:
        return {
            "platform": self.platform,
            "settings_key": self.settings_key,
            "session_key": self.session_key,
            "session_anchor": self.session_anchor,
            "workdir": self.workdir,
            "source": self.source,
            "project_base": self.project_base,
            "scope_id": self.scope_id,
            "scope_type": self.scope_type,
            "agent_session_id": self.agent_session_id,
            "agent_id": self.agent_id,
            "agent_name": self.agent_name,
            "agent_backend": self.agent_backend,
            "agent_variant": self.agent_variant,
            "model": self.model,
            "reasoning_effort": self.reasoning_effort,
            "native_session_id": self.native_session_id,
            "visibility": self.visibility,
        }


@dataclass(frozen=True)
class ResolvedAgentTarget:
    agent_id: Optional[str]
    agent_name: Optional[str]
    agent_backend: str
    agent_variant: str
    model: Optional[str] = None
    reasoning_effort: Optional[str] = None


def resolve_agent_run_target(
    context: MessageContext,
    *,
    controller: Any,
    base_session_id: Optional[str] = None,
    source: str = "human",
    create_session: bool = True,
    defer_workdir: bool = False,
) -> AgentRunTarget:
    """Resolve cwd/session/scope metadata for one agent turn.

    Resolution order:
    1. Reserved/explicit ``agent_sessions`` row carried by the context.
    2. Existing IM-style row for ``(scope, anchor)``.
    3. Current scope defaults.
    4. Global/process cwd fallback with a warning.
    """

    require_runnable_session(base_session_id)
    require_runnable_session(_target_id(context, _target_payload(context)))
    cached = _cached_target(
        context,
        base_session_id=base_session_id,
        source=source,
        create_session=create_session,
    )
    if cached is not None:
        return cached

    platform = _platform_for(context, controller)
    settings_key = _settings_key_for(context)
    session_key = build_context_session_key(context, platform=platform, settings_key=settings_key)
    anchor = str(base_session_id or _fallback_anchor(context, platform))
    engine = _engine_for(controller)

    with engine.begin() as conn:
        target_payload = _target_payload(context)
        target_id = _target_id(context, target_payload)
        if target_id:
            row = conn.execute(
                select(
                    agent_sessions,
                    scopes.c.scope_type.label("_scope_type"),
                    scope_settings.c.workdir.label("_scope_workdir"),
                )
                .select_from(
                    agent_sessions
                    .outerjoin(scopes, scopes.c.id == agent_sessions.c.scope_id)
                    .outerjoin(scope_settings, scope_settings.c.scope_id == agent_sessions.c.scope_id)
                )
                .where(agent_sessions.c.id == target_id)
            ).mappings().first()
            # An archived target is terminal — treat it as gone so no turn resumes it.
            if row is not None and row["status"] != "archived":
                return _cache_target(
                    context,
                    _target_from_session_row(
                        row,
                        platform=platform,
                        settings_key=settings_key,
                        session_key=session_key,
                        fallback_anchor=anchor,
                        workdir=_authoritative_session_workdir(
                            conn, row,
                            platform=platform,
                            settings_key=settings_key,
                            session_key=session_key,
                            source="agent_session", defer=defer_workdir,
                        ),
                        source=source,
                    ),
                )
            raise LookupError(f"agent session target does not exist: {target_id}")

        scope_row = _scope_for_context(conn, context, platform, settings_key)
        # A Bot route is terminal even when the Bot has since disappeared.
        # Never resume an older Agent anchor or create a default Agent Session.
        scope_id = scope_row.get("scope_id") if scope_row else None
        if room_handles(scope_id or "", {"routing": _scope_routing_payload(scope_row)}):
            if source == "human" or implicit_scheduled_agent(context):
                raise BotRoute(BotRoute.agent_required)

        existing, matched_anchor = _find_existing_session_row(
            conn,
            context,
            platform=platform,
            anchor=anchor,
            preferred_scope_id=_optional_str(scope_id),
        )
        if existing is not None:
            if matched_anchor != anchor:
                conn.execute(
                    update(agent_sessions)
                    .where(agent_sessions.c.id == existing["id"])
                    .values(session_anchor=anchor, updated_at=utc_now_iso())
                )
                existing["session_anchor"] = anchor
            return _cache_target(
                context,
                _target_from_session_row(
                    existing,
                    platform=platform,
                    settings_key=settings_key,
                    session_key=session_key,
                    fallback_anchor=anchor,
                    workdir=_authoritative_session_workdir(
                        conn, existing,
                        platform=platform,
                        settings_key=settings_key,
                        session_key=session_key,
                        source="existing_session", defer=defer_workdir,
                    ),
                    source=source,
                ),
            )

        if not scope_id:
            agent_target = _resolve_agent_target(
                context,
                conn=conn,
                controller=controller,
                scope_row=None,
                platform=platform,
                settings_key=settings_key,
            )
            return _cache_target(
                context,
                _unpersisted_target(
                    None,
                    controller=controller,
                    platform=platform,
                    settings_key=settings_key,
                    session_key=session_key,
                    anchor=anchor,
                    source=source,
                    workdir_source="no_scope",
                    agent_target=agent_target,
                ),
            )

        agent_target = _resolve_agent_target(
            context,
            conn=conn,
            controller=controller,
            scope_row=scope_row,
            platform=platform,
            settings_key=settings_key,
        )
        resolved_new_workdir = _resolve_workdir(
            _normalize_workdir(scope_row.get("workdir")) if scope_row else None,
            controller=controller,
            platform=platform,
            settings_key=settings_key,
            session_key=session_key,
            source="new_session",
        )
        if not create_session:
            return _cache_target(
                context,
                _unpersisted_target(
                    scope_row,
                    controller=controller,
                    platform=platform,
                    settings_key=settings_key,
                    session_key=session_key,
                    anchor=anchor,
                    source=source,
                    workdir=resolved_new_workdir,
                    workdir_source="scope_read",
                    agent_target=agent_target,
                ),
            )

        # Keyed get-or-create: the SELECT above took no write lock, so a concurrent
        # inbound message on the same thread can win this (scope_id, session_anchor)
        # slot between then and now. Losing that race must re-read the winner's row,
        # not surface the UNIQUE violation to the user.
        new_session_id, _created = get_or_create_agent_session_row(
            conn,
            scope_id=str(scope_id),
            session_anchor=anchor,
            agent_id=agent_target.agent_id,
            agent_backend=agent_target.agent_backend,
            agent_variant=agent_target.agent_variant,
            agent_name=agent_target.agent_name,
            model=agent_target.model,
            reasoning_effort=agent_target.reasoning_effort,
            workdir=resolved_new_workdir,
            metadata={"created_via": "agent_run_target", "source": source, "legacy_scope_key": session_key},
        )
        if new_session_id is None:
            # NO usable session: the keyed get-or-create resolved onto an existing row
            # for this anchor, tried to claim it for this turn's backend, and lost that
            # race to a writer that ARCHIVED the row. An archive is terminal and
            # vacates the anchor, so there is nothing to resolve onto -- and minting a
            # replacement row here would be a second write decided from the same stale
            # snapshot the claim was just refused for.
            #
            # Degrade to the UNPERSISTED target, the same answer this function already
            # gives when there is no scope to persist against: the turn runs with a
            # resolved workdir and Agent route but no ``agent_session_id``, which every
            # consumer already tolerates. Without this the row read below -- a
            # ``.one()`` on ``id IS NULL`` -- would raise ``NoResultFound`` out of
            # inbound message handling.
            return _cache_target(
                context,
                _unpersisted_target(
                    scope_row,
                    controller=controller,
                    platform=platform,
                    settings_key=settings_key,
                    session_key=session_key,
                    anchor=anchor,
                    source=source,
                    workdir=resolved_new_workdir,
                    workdir_source="scope_read",
                    agent_target=agent_target,
                ),
            )
        created = conn.execute(
            select(
                agent_sessions,
                scopes.c.scope_type.label("_scope_type"),
                scope_settings.c.workdir.label("_scope_workdir"),
            )
            .select_from(
                agent_sessions
                .outerjoin(scopes, scopes.c.id == agent_sessions.c.scope_id)
                .outerjoin(scope_settings, scope_settings.c.scope_id == agent_sessions.c.scope_id)
            )
            .where(agent_sessions.c.id == new_session_id)
        ).mappings().one()
        return _cache_target(
            context,
            _target_from_session_row(
                created,
                platform=platform,
                settings_key=settings_key,
                session_key=session_key,
                fallback_anchor=anchor,
                workdir=resolved_new_workdir,
                source=source,
            ),
        )


def _cached_target(
    context: MessageContext,
    *,
    base_session_id: Optional[str],
    source: str,
    create_session: bool,
) -> Optional[AgentRunTarget]:
    payload = context.platform_specific or {}
    cached = payload.get("agent_run_target")
    if not isinstance(cached, dict):
        return None
    require_runnable_session(cached.get("agent_session_id"))
    if base_session_id and cached.get("session_anchor") != base_session_id:
        return None
    if cached.get("source") != source:
        return None
    if create_session and cached.get("scope_id") and not cached.get("agent_session_id"):
        return None
    workdir = _normalize_workdir(cached.get("workdir"))
    if not workdir:
        return None
    return AgentRunTarget(
        platform=str(cached.get("platform") or ""),
        settings_key=str(cached.get("settings_key") or ""),
        session_key=str(cached.get("session_key") or ""),
        session_anchor=str(cached.get("session_anchor") or base_session_id or ""),
        workdir=workdir,
        source=str(cached.get("source") or source),
        project_base=_project_base_for_workdir(workdir, cached.get("project_base")),
        scope_id=_optional_str(cached.get("scope_id")),
        scope_type=_optional_str(cached.get("scope_type")),
        agent_session_id=_optional_str(cached.get("agent_session_id")),
        agent_id=_optional_str(cached.get("agent_id")),
        agent_name=_optional_str(cached.get("agent_name")),
        agent_backend=_optional_str(cached.get("agent_backend")),
        agent_variant=_optional_str(cached.get("agent_variant")),
        model=_optional_str(cached.get("model")),
        reasoning_effort=_optional_str(cached.get("reasoning_effort")),
        native_session_id=_optional_str(cached.get("native_session_id")),
        visibility=str(cached.get("visibility") or "foreground"),
    )


def _cache_target(context: MessageContext, target: AgentRunTarget) -> AgentRunTarget:
    payload = dict(context.platform_specific or {})
    payload["agent_run_target"] = target.to_payload()
    context.platform_specific = payload
    return target


def _engine_for(controller: Any) -> Engine:
    engine = getattr(controller, "sqlite_engine", None)
    if engine is not None:
        return engine
    from storage.db import get_cached_sqlite_engine

    engine = get_cached_sqlite_engine()
    try:
        setattr(controller, "sqlite_engine", engine)
    except Exception:
        pass
    return engine


def _platform_for(context: MessageContext, controller: Any) -> str:
    return (
        context.platform
        or (context.platform_specific or {}).get("platform")
        or getattr(controller, "primary_platform", None)
        or getattr(getattr(controller, "config", None), "platform", None)
        or "slack"
    )


def _settings_key_for(context: MessageContext) -> str:
    return resolve_context_settings_key(context)


def _fallback_anchor(context: MessageContext, platform: str) -> str:
    payload = context.platform_specific or {}
    target = payload.get("agent_session_target")
    if isinstance(target, dict) and target.get("session_anchor"):
        return str(target["session_anchor"])
    thread_id = resolve_context_thread_id(context) or context.thread_id
    if platform == "telegram" and thread_id:
        return build_thread_session_anchor(platform, context.channel_id, thread_id)
    return f"{platform}_{thread_id or context.message_id or context.channel_id or context.user_id}"


def _target_payload(context: MessageContext) -> dict[str, Any]:
    payload = context.platform_specific or {}
    target = payload.get("agent_session_target")
    return target if isinstance(target, dict) else {}


def _target_id(context: MessageContext, target_payload: dict[str, Any]) -> Optional[str]:
    payload = context.platform_specific or {}
    value = target_payload.get("id") or payload.get("agent_session_id") or payload.get("workbench_session_id")
    return _optional_str(value)


def _resolve_agent_target(
    context: MessageContext,
    *,
    conn: Connection,
    controller: Any,
    scope_row: Optional[dict[str, Any]],
    platform: str,
    settings_key: str,
) -> ResolvedAgentTarget:
    """Resolve the concrete Vibe Agent/backend before a Session row exists."""

    scope_agent_name = _optional_str(scope_row.get("agent_name")) if scope_row else None
    resolver = getattr(controller, "resolve_vibe_agent_for_context", None)
    if configured_id(scope_agent_name):
        # An explicit Settings-owned reference must not become a legacy fallback
        # when unavailable. Resolve it strictly, before considering any default.
        from core.vibe_agents import AgentUnavailableError

        agent = resolver(context, override_agent_name=scope_agent_name, required=True) if callable(resolver) else None
        if getattr(agent, "id", None) != scope_agent_name or getattr(agent, "backend", None) != scope_agent_name:
            raise AgentUnavailableError("assistant_not_found", agent_name=scope_agent_name, reason="missing")
        return _agent_target_from_vibe_agent(conn, agent, scope_row=scope_row)
    if scope_agent_name and callable(resolver):
        try:
            agent = resolver(context, override_agent_name=scope_agent_name, required=False)
        except TypeError:
            agent = resolver(context, required=False)
        except Exception:
            logger.debug("Failed to resolve scoped Vibe Agent for new session", exc_info=True)
            agent = None
        if agent is not None:
            target = _agent_target_from_vibe_agent(conn, agent, scope_row=scope_row)
            if target is not None:
                return target

    if callable(resolver):
        try:
            agent = resolver(context, required=False)
        except BotRoute:
            raise
        except Exception as exc:
            if configured_id(getattr(exc, "agent_name", None)):
                raise
            logger.debug("Failed to resolve Vibe Agent for new session", exc_info=True)
            agent = None
        if agent is not None:
            target = _agent_target_from_vibe_agent(conn, agent, scope_row=scope_row)
            if target is not None:
                return target

    backend = _fallback_registered_backend(controller)
    if backend is None:
        from modules.agents.catalog import DEFAULT_AGENT_BACKEND

        backend = DEFAULT_AGENT_BACKEND
    return ResolvedAgentTarget(
        agent_id=None,
        agent_name=None,
        agent_backend=backend,
        agent_variant=backend,
        model=_optional_str(scope_row.get("model")) if scope_row else None,
        reasoning_effort=_optional_str(scope_row.get("reasoning_effort")) if scope_row else None,
    )


def _fallback_registered_backend(controller: Any) -> Optional[str]:
    agent_service = getattr(controller, "agent_service", None)
    registered = getattr(agent_service, "agents", {}) if agent_service is not None else {}
    default_agent = _supported_backend(getattr(agent_service, "default_agent", None))
    if default_agent and default_agent in registered:
        return default_agent
    for backend in registered:
        supported = _supported_backend(backend)
        if supported:
            return supported
    return None


def _agent_target_from_vibe_agent(conn: Connection, agent: Any, *, scope_row: Optional[dict[str, Any]]) -> Optional[ResolvedAgentTarget]:
    backend = _optional_str(getattr(agent, "backend", None))
    if configured_id(backend):
        # Same transaction as Session creation. Do not read commands or use live
        # adapter registration as authority; disabled/deleted is not a fallback.
        from core.vibe_agents import AgentUnavailableError

        enabled = conn.scalar(select(configured_assistants.c.enabled).where(configured_assistants.c.id == backend))
        if not enabled:
            reason = "missing" if enabled is None else "disabled"
            raise AgentUnavailableError(reason, agent_name=backend, reason=reason)
    elif not _supported_backend(backend):
        return None
    scope_model = _optional_str(scope_row.get("model")) if scope_row else None
    scope_effort = _optional_str(scope_row.get("reasoning_effort")) if scope_row else None
    return ResolvedAgentTarget(
        agent_id=_optional_str(getattr(agent, "id", None)),
        agent_name=_optional_str(getattr(agent, "name", None)),
        agent_backend=backend,
        agent_variant=_agent_variant_for_backend(backend, scope_row),
        model=scope_model or _optional_str(getattr(agent, "model", None)),
        reasoning_effort=scope_effort or _optional_str(getattr(agent, "reasoning_effort", None)),
    )


def _supported_backend(value: Any) -> Optional[str]:
    backend = _optional_str(value)
    if backend in AGENT_BACKENDS:
        return backend
    return None


def _agent_variant_for_backend(backend: str, scope_row: Optional[dict[str, Any]]) -> str:
    routing_payload = _scope_routing_payload(scope_row)
    if routing_payload:
        variant = _optional_str(routing_payload.get(f"{backend}_agent"))
        if variant:
            return variant
    stored_variant = _optional_str(scope_row.get("agent_variant")) if _scope_variant_applies(backend, scope_row) else None
    if stored_variant:
        return stored_variant
    return backend


def _scope_variant_applies(backend: str, scope_row: Optional[dict[str, Any]]) -> bool:
    if not scope_row:
        return False
    if _optional_str(scope_row.get("agent_name")):
        return True
    return _optional_str(scope_row.get("agent_backend")) == backend


def _scope_routing_payload(scope_row: Optional[dict[str, Any]]) -> dict[str, Any]:
    if not scope_row:
        return {}
    raw = scope_row.get("settings_json")
    if not raw:
        return {}
    try:
        payload = json.loads(str(raw))
    except (TypeError, ValueError):
        return {}
    routing = payload.get("routing") if isinstance(payload, dict) else None
    return routing if isinstance(routing, dict) else {}


def _scope_for_context(conn, context: MessageContext, platform: str, settings_key: str) -> Optional[dict[str, Any]]:
    payload = context.platform_specific or {}
    target = payload.get("agent_session_target")
    if isinstance(target, dict) and target.get("scope_id"):
        row = _scope_row(conn, str(target["scope_id"]))
        if row is not None:
            return row

    project_id = payload.get("project_id")
    if platform == "avibe" and project_id:
        row = _scope_row(conn, f"avibe::project::{project_id}")
        if row is not None:
            return row

    candidates: list[tuple[str, str, str]] = []
    if (payload.get("is_dm", False)):
        candidates.append((platform, "user", str(context.user_id)))
    else:
        thread_id = resolve_context_thread_id(context)
        if thread_id:
            candidates.append(
                (platform, "thread", make_thread_native_id(str(context.channel_id), thread_id))
            )
        candidates.append((platform, "channel", str(settings_key)))
        candidates.append((platform, "user", str(settings_key)))
    if platform == "avibe":
        candidates.append(("avibe", "project", str(settings_key)))

    for candidate_platform, scope_type, native_id in candidates:
        scope_id = f"{candidate_platform}::{scope_type}::{native_id}"
        row = _scope_row(conn, scope_id)
        if row is not None and scope_type == "thread" and not row.get("settings_scope_id"):
            continue
        if row is not None:
            return row
    return None


def _find_existing_session_row(
    conn: Connection,
    context: MessageContext,
    *,
    platform: str,
    anchor: str,
    preferred_scope_id: Optional[str],
) -> tuple[Optional[dict[str, Any]], Optional[str]]:
    """Read-only search for the latest non-archived Session matching ``context``.

    Lifted from ``resolve_agent_run_target`` so Stop and ordinary messages search
    the exact same scopes and anchor candidates (newest first, never archived)
    without creating a Session, rewriting a legacy anchor, or resolving an Agent.
    """

    anchor_candidates = (anchor,)
    thread_id = resolve_context_thread_id(context) or context.thread_id
    if platform == "telegram" and thread_id:
        canonical_anchor = build_thread_session_anchor(platform, context.channel_id, thread_id)
        if anchor == canonical_anchor:
            anchor_candidates = build_thread_session_anchor_candidates(
                platform,
                context.channel_id,
                thread_id,
            )

    for candidate_scope_id in _session_scope_ids_for_context(
        context,
        platform=platform,
        preferred_scope_id=preferred_scope_id,
    ):
        for candidate_anchor in anchor_candidates:
            existing = conn.execute(
                select(
                    agent_sessions,
                    scopes.c.scope_type.label("_scope_type"),
                    scope_settings.c.workdir.label("_scope_workdir"),
                )
                .select_from(
                    agent_sessions
                    .outerjoin(scopes, scopes.c.id == agent_sessions.c.scope_id)
                    .outerjoin(scope_settings, scope_settings.c.scope_id == agent_sessions.c.scope_id)
                )
                .where(agent_sessions.c.scope_id == candidate_scope_id)
                .where(agent_sessions.c.session_anchor == candidate_anchor)
                # Never resolve a turn onto an archived row. The archived row's
                # anchor is vacated on archive (so it won't match a live thread
                # anyway); this is the explicit guard, matching the bind path.
                .where(agent_sessions.c.status != "archived")
                .order_by(agent_sessions.c.last_active_at.desc(), agent_sessions.c.id.desc())
                .limit(1)
            ).mappings().first()
            if existing is not None:
                return dict(existing), candidate_anchor
    return None, None


def find_existing_session_for_context(
    context: MessageContext,
    *,
    controller: Any,
    base_session_id: Optional[str] = None,
    engine: Optional[Engine] = None,
) -> Optional[dict[str, Any]]:
    """Read-only lookup of the existing non-archived Session for ``context``.

    Uses the exact same preferred scope and scope/anchor search as
    ``resolve_agent_run_target`` without creating a Session, rewriting a legacy
    anchor, raising ``BotRoute``, or resolving an Agent.
    """

    platform = _platform_for(context, controller)
    settings_key = _settings_key_for(context)
    anchor = str(base_session_id or _fallback_anchor(context, platform))
    db_engine = engine if engine is not None else _engine_for(controller)
    with db_engine.connect() as conn:
        scope_row = _scope_for_context(conn, context, platform, settings_key)
        scope_id = scope_row.get("scope_id") if scope_row else None
        existing, _ = _find_existing_session_row(
            conn,
            context,
            platform=platform,
            anchor=anchor,
            preferred_scope_id=_optional_str(scope_id),
        )
        return existing


def _session_scope_ids_for_context(
    context: MessageContext,
    *,
    platform: str,
    preferred_scope_id: Optional[str],
) -> list[str]:
    """Return stable session lookup scopes for a context.

    Telegram topic settings can be added or removed independently of the
    topic's conversation. Search both the currently preferred settings scope
    and its parent/child counterpart so that changing the override does not
    fork the existing Agent Session.
    """

    scope_ids = [preferred_scope_id] if preferred_scope_id else []
    thread_id = resolve_context_thread_id(context)
    if not thread_id:
        return scope_ids

    for scope_id in (
        f"{platform}::thread::{make_thread_native_id(str(context.channel_id), thread_id)}",
        f"{platform}::channel::{context.channel_id}",
    ):
        if scope_id not in scope_ids:
            scope_ids.append(scope_id)
    return scope_ids


def _scope_row(conn, scope_id: str) -> Optional[dict[str, Any]]:
    row = conn.execute(
        select(
            scopes.c.id.label("scope_id"),
            scopes.c.scope_type,
            scopes.c.platform,
            scopes.c.native_id,
            scope_settings.c.workdir,
            scope_settings.c.agent_name,
            scope_settings.c.agent_variant,
            scope_settings.c.model,
            scope_settings.c.reasoning_effort,
            scope_settings.c.settings_json,
            scope_settings.c.scope_id.label("settings_scope_id"),
        )
        .select_from(scopes.outerjoin(scope_settings, scope_settings.c.scope_id == scopes.c.id))
        .where(scopes.c.id == scope_id)
    ).mappings().first()
    return dict(row) if row is not None else None


def _authoritative_session_workdir(
    conn: Connection,
    row: Mapping[str, Any],
    *,
    platform: str,
    settings_key: str,
    session_key: str,
    source: str,
    defer: bool,
) -> str:
    """Return the existing Session's stored workdir, without fallback."""

    session_id = _optional_str(row.get("id")) or "<unknown>"
    relocated = relocated_show_workdir(conn, row["id"], row.get("workdir"))
    if relocated is not None:
        return relocated
    try:
        stored = _normalize_workdir(row.get("workdir"))
    except OSError as exc:
        raise RuntimeError(f"agent session {session_id} has invalid workdir") from exc
    if not stored:
        raise RuntimeError(f"agent session {session_id} is missing workdir")
    # A lookup (including Stop and recovery) must not even stat a person's
    # folder. The backend prepares this exact directory at launch.
    from config.home_record import rebase_into_home
    usable = rebase_into_home(stored) is None if defer else _ensure_workdir(
        stored, platform=platform, settings_key=settings_key, session_key=session_key, source=source,
    )
    if not usable:
        raise RuntimeError(f"agent session {session_id} workdir is not usable: {stored}")
    return stored


def _target_from_session_row(
    row: dict[str, Any],
    *,
    platform: str,
    settings_key: str,
    session_key: str,
    fallback_anchor: str,
    workdir: str,
    source: str,
) -> AgentRunTarget:
    return AgentRunTarget(
        platform=platform,
        settings_key=settings_key,
        session_key=session_key,
        session_anchor=str(row.get("session_anchor") or fallback_anchor),
        workdir=workdir,
        source=source,
        project_base=session_project_base_from_row(row, workdir),
        scope_id=_optional_str(row.get("scope_id")),
        scope_type=_optional_str(row.get("_scope_type")),
        agent_session_id=_optional_str(row.get("id")),
        agent_id=_optional_str(row.get("agent_id")),
        agent_name=_optional_str(row.get("agent_name")),
        agent_backend=_optional_str(row.get("agent_backend")),
        agent_variant=_optional_str(row.get("agent_variant")),
        model=_optional_str(row.get("model")),
        reasoning_effort=_optional_str(row.get("reasoning_effort")),
        native_session_id=_optional_str(row.get("native_session_id")),
        visibility=str(row.get("visibility") or "foreground"),
    )


def _unpersisted_target(
    scope_row: Optional[dict[str, Any]],
    *,
    controller: Any,
    platform: str,
    settings_key: str,
    session_key: str,
    anchor: str,
    source: str,
    workdir_source: str,
    workdir: Optional[str] = None,
    agent_target: Optional[ResolvedAgentTarget] = None,
) -> AgentRunTarget:
    resolved_workdir = workdir or _resolve_workdir(
        _normalize_workdir(scope_row.get("workdir")) if scope_row else None,
        controller=controller,
        platform=platform,
        settings_key=settings_key,
        session_key=session_key,
        source=workdir_source,
    )
    return AgentRunTarget(
        platform=platform,
        settings_key=settings_key,
        session_key=session_key,
        session_anchor=anchor,
        workdir=resolved_workdir,
        source=source,
        project_base=_project_base_for_workdir(
            resolved_workdir,
            scope_row.get("workdir") if scope_row else None,
        ),
        scope_id=_optional_str(scope_row.get("scope_id")) if scope_row else None,
        scope_type=_optional_str(scope_row.get("scope_type")) if scope_row else None,
        agent_id=agent_target.agent_id if agent_target else None,
        agent_name=agent_target.agent_name if agent_target else None,
        agent_backend=agent_target.agent_backend if agent_target else None,
        agent_variant=agent_target.agent_variant if agent_target else None,
        model=agent_target.model if agent_target else None,
        reasoning_effort=agent_target.reasoning_effort if agent_target else None,
    )


def _normalize_workdir(value: Any) -> Optional[str]:
    text = _optional_str(value)
    if not text:
        return None
    return os.path.abspath(os.path.expanduser(text))


def _project_base_for_workdir(workdir: str, candidate: Any) -> Optional[str]:
    # The stored base may be physical while cwd is a symlink. Preserve the
    # candidate here; the bounded Skill/MCP reader checks physical containment.
    return _normalize_workdir(candidate)


def session_project_base_from_row(row: Mapping[str, Any], workdir: str) -> Optional[str]:
    """Read a Session's durable project boundary without resolving or creating its workdir."""
    try:
        metadata = json.loads(str(row.get("metadata_json") or "{}"))
    except (TypeError, ValueError):
        metadata = {}
    if isinstance(metadata, dict) and metadata.get(SESSION_PROJECT_BASE_METADATA_KEY, ...) is None:
        return None  # Explicitly unscoped before moving; not a legacy missing snapshot.
    stored = metadata.get(SESSION_PROJECT_BASE_METADATA_KEY) if isinstance(metadata, dict) else None
    bases = [base for base in (_normalize_workdir(stored), _normalize_workdir(row.get("_scope_workdir"))) if base]
    # A stale snapshot must not hide the scope. If neither contains the
    # lexical path, let the bounded reader check physical containment.
    return next((base for base in bases if Path(workdir).is_relative_to(base)), bases[0] if bases else None)


def _resolve_workdir(
    candidate: Optional[str],
    *,
    controller: Any,
    platform: str,
    settings_key: str,
    session_key: str,
    source: str,
) -> str:
    if candidate:
        ensured_candidate = _ensure_workdir(
            candidate,
            platform=platform,
            settings_key=settings_key,
            session_key=session_key,
            source=source,
        )
        if ensured_candidate:
            return ensured_candidate
    return resolve_default_agent_workdir(
        controller,
        platform=platform,
        settings_key=settings_key,
        session_key=session_key,
        source=source,
    )


def resolve_default_agent_workdir(
    controller: Any,
    *,
    platform: str,
    settings_key: str,
    session_key: str,
    source: str = "config_default",
) -> str:
    """Resolve the cwd that seeds an Agent Session when no scope overrides it."""

    config = getattr(controller, "config", None)
    default_cwd = getattr(getattr(config, "claude", None), "cwd", None)
    if default_cwd:
        resolved_default = os.path.abspath(os.path.expanduser(str(default_cwd)))
        ensured_default = _ensure_workdir(
            resolved_default,
            platform=platform,
            settings_key=settings_key,
            session_key=session_key,
            source="config_default",
        )
        if ensured_default:
            return ensured_default
    fallback = str(Path.cwd())
    logger.warning(
        "Agent run target missing workdir; falling back to process cwd=%s platform=%s settings_key=%s session_key=%s source=%s",
        fallback,
        platform,
        settings_key,
        session_key,
        source,
    )
    # This directory is already the process cwd, not a stored placement.
    return fallback


def _ensure_workdir(
    path: str,
    *,
    platform: str,
    settings_key: str,
    session_key: str,
    source: str,
) -> Optional[str]:
    try:
        ensure_workdir(path, refuse_former=True)
    except OSError as exc:
        logger.warning(
            "Failed to create agent run target workdir=%s platform=%s settings_key=%s session_key=%s source=%s error=%s",
            path,
            platform,
            settings_key,
            session_key,
            source,
            exc,
        )
        return None
    return path


def _optional_str(value: Any) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip()
    return text or None
