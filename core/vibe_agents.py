"""Vibe-owned Agent catalog and import helpers."""

from __future__ import annotations

import json
import logging
import re
from contextlib import nullcontext
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional
from uuid import uuid4

import yaml
from sqlalchemy import func, or_, select
from sqlalchemy.engine import Connection
from sqlalchemy.exc import IntegrityError

from config import paths
from config.json_time import (
    json_dumps as _json_dumps,
    json_loads as _json_loads,
    utc_now_iso as _utc_now_iso,
)
from modules.agents.catalog import (
    AGENT_BACKENDS,
    BUILTIN_AGENT_BACKENDS,
    display_name_for_backend,
    implicit_default_rank,
    is_builtin_backend,
)
from storage.agent_session_rows import SYSTEM_BOT_HANDLES, reserve_write_lock, visible_bot_session_agent_id
from storage.db import (
    SqliteInvalidationProbe,
    create_sqlite_engine,
    get_cached_sqlite_engine,
    is_migration_lock_held_by_current_thread,
)
from storage.importer import ensure_sqlite_state, resolve_primary_platform_from_config
from storage.migrations import guard_source_checkout_default_state_migration, run_migrations
from storage.models import (
    agent_runs,
    agent_sessions,
    agents,
    messages,
    run_definitions,
    scope_settings,
    scopes,
    state_meta,
)
from storage.session_reclaim import DEFINITION_AGENT_BINDING_REVISION_KEY
from storage.settings_revision import (
    RUNTIME_SETTINGS_SCOPE_TYPES,
    mark_runtime_settings_changed,
)
from vibe.authorization import (
    instance_owner_context,
)

logger = logging.getLogger(__name__)

DEFAULT_AGENT_NAME = "default"
DEFAULT_AGENT_META_KEY = "default_agent_name"
BUILTIN_DEFAULT_AGENT_METADATA = {"builtin": True, "builtin_default": True, "lock_delete": True}
BUILTIN_BACKEND_ENABLED_META_KEY = "backend_enabled"
# Catalog-owned: only the store writes them, and only on rows it created (``source == "builtin"``).
BUILTIN_AGENT_MARKER_KEYS = frozenset((*BUILTIN_DEFAULT_AGENT_METADATA, BUILTIN_BACKEND_ENABLED_META_KEY))
#: An Agent's Bot fields (``docs/plans/bots.md`` D1): handle, display name, avatar, position, and ``removed_at``
#: once the Bot role is removed. Written only by the Bot operations (``core/bots.py``), never by ordinary create/update.
BOT_METADATA_KEY = "bot"
#: Marks the store-made Agent of a built-in Bot (its handle, ``"main"``); written only by the store.
BUILTIN_BOT_METADATA_KEY = "builtin_bot"
MAIN_BOT_HANDLE = "main"
#: The main Bot's Agent: its name (taking the next free one when a user Agent holds it) and its role.
MAIN_BOT_AGENT_NAME = "main"
MAIN_BOT_DESCRIPTION = "The user's main Bot and first point of contact."
#: Metadata no public create or update can set, change, or clear.
STORE_OWNED_METADATA_KEYS = frozenset((*BUILTIN_AGENT_MARKER_KEYS, BOT_METADATA_KEY, BUILTIN_BOT_METADATA_KEY))
# The description a built-in Agent is created with. The built-in backend's Agent is Vibey, as its system prompt
# says (``modules/agents/vibey/prompt.py``); the prompt's Agents roster (``core/prompts/harness-agents.md``)
# lists this description beside that identity.
_BUILTIN_AGENT_DESCRIPTIONS = {"vibey": "Vibey, the official agent of Avibe."}
AGENT_ARCHIVE_METADATA_KEY = "_avibe_archive"
ARCHIVED_AGENT_NAME_PREFIX = "_"
LEGACY_ARCHIVED_AGENT_NAME_PREFIX = "_archived_"
ARCHIVED_AGENT_SLUG_LENGTH = 12
ARCHIVED_AGENT_TOKEN_LENGTH = 4
RECOMMENDED_AGENT_MODELS = {
    "claude": "claude-opus-5-5",
    "codex": "gpt-5.6-sol",
    "opencode": "openai/gpt-5.6-sol",
    "antigravity": "gemini-4-neon",
}
_UNSET = object()


class AgentUnavailableError(ValueError):
    """The named Agent cannot be used: it does not exist, or it is disabled.

    A TYPED contract for the one condition a caller may legitimately degrade for.
    Resolution can fail two ways that look identical as strings but must not be
    treated identically: the Agent is GONE (the user deleted or disabled it — a
    settled fact, so falling back to scope/default settings is the recovery), or
    the CATALOG could not be read (SQLite contention, a migration failure, a
    filesystem error — transient, and falling back would convert an infrastructure
    fault into a permanent settings change on the definition that retried).

    ``core/scheduled_tasks.py``'s preserved ``create_once`` rebind is the caller
    that made the distinction load-bearing: it catches this type NARROWLY, so an
    operational fault propagates with the definition's route and lifecycle
    untouched instead of being recorded as "settings could not be recovered".

    Subclasses ``ValueError`` so every existing ``except ValueError`` caller — the
    CLI, the UI server, the controller's route resolution — keeps its current
    behaviour and its current message.
    """

    def __init__(self, message: str, *, agent_name: str, reason: str) -> None:
        super().__init__(message)
        #: The name as requested, which for ``missing`` is all there is.
        self.agent_name = str(agent_name)
        #: ``"missing"``, ``"disabled"``, or ``"no_default"``.
        self.reason = str(reason)


class AgentArchiveError(ValueError):
    """A catalog rule refused an otherwise valid archive request."""

    def __init__(self, *, code: str, agent_name: str) -> None:
        super().__init__(code)
        self.code = code
        self.agent_name = str(agent_name)


class AssistantSettingsRequired(AgentArchiveError):
    """The configured assistant's identity and enabled state belong to Settings."""

    def __init__(self, *, agent_name: str) -> None:
        super().__init__(code="assistant_settings_required", agent_name=agent_name)


class AgentArchivedEditError(ValueError):
    """An archived Agent is read-only on public mutation surfaces."""

    code = "agent_archived_read_only"

    def __init__(self, *, agent_name: str) -> None:
        super().__init__(self.code)
        self.agent_name = str(agent_name)


class AgentAlwaysEnabledError(ValueError):
    """The built-in Agent of a built-in backend is part of the platform and stays enabled."""

    code = "agent_always_enabled"

    def __init__(self, *, agent_name: str) -> None:
        super().__init__(self.code)
        self.agent_name = str(agent_name)


class BotChatNotReady(ValueError):
    """A Bot with no conversation yet has nowhere to save its speed."""


class AgentBotLockedError(ValueError):
    """While an Agent is a Bot it stays enabled and keeps its name, backend, and row (``bots.md`` D1)."""

    code = "agent_is_bot"

    def __init__(self, *, agent_name: str) -> None:
        super().__init__(self.code)
        self.agent_name = str(agent_name)


class AgentIsBotError(ValueError):
    """A new route names a Bot's Agent, which only its Bot uses (``is_selectable_agent``)."""

    code = AgentBotLockedError.code

    def __init__(self, *, agent_name: str) -> None:
        super().__init__(self.code)
        self.agent_name = str(agent_name)


class AgentReferenceRewriteError(ValueError):
    """A durable Agent reference cannot be rewritten without losing data."""

    code = "agent_reference_metadata_invalid"

    def __init__(self) -> None:
        super().__init__(self.code)


class AgentNameValidationError(ValueError):
    """A public Agent name violates a catalog namespace rule."""

    def __init__(self, *, code: str, agent_name: str) -> None:
        super().__init__(code)
        self.code = code
        self.agent_name = str(agent_name)


class VibeAgentAccessError(PermissionError):
    """Raised when the caller is not allowed to use a Vibe Agent."""


def get_agent_resource_metadata(
    connection: Connection,
    resource_id: str,
) -> dict[str, str] | None:
    """Return the safe Agent fields allowed in the hosted resource index."""

    row = connection.execute(
        select(agents.c.name, agents.c.updated_at)
        .where(agents.c.id == resource_id)
        .limit(1)
    ).mappings().first()
    if row is None:
        return None
    return {
        "display_name": str(row["name"]),
        "updated_at": str(row["updated_at"]),
    }


def normalize_agent_name(name: str) -> str:
    normalized = re.sub(r"[^a-z0-9_-]+", "-", str(name or "").strip().lower()).strip("-_")
    if not normalized:
        raise ValueError("agent name is required")
    return normalized


def _normalized_agent_reference_names(reference_names: Iterable[str]) -> frozenset[str]:
    return frozenset(normalize_agent_name(name) for name in reference_names)


def _matches_agent_reference(value: Any, reference_names: frozenset[str]) -> bool:
    try:
        return normalize_agent_name(value) in reference_names
    except ValueError:
        return False


def _owns_agent_reference(
    reference_id: Any,
    reference_name: Any,
    *,
    agent_id: str,
    reference_names: frozenset[str],
) -> bool:
    stable_id = str(reference_id or "").strip()
    if stable_id:
        return stable_id == agent_id
    return _matches_agent_reference(reference_name, reference_names)


def _validated_public_agent_name(name: str) -> tuple[str, str]:
    raw_name = str(name or "").strip()
    if raw_name.startswith("_"):
        raise AgentNameValidationError(
            code="agent_name_reserved",
            agent_name=raw_name,
        )
    if "/" in raw_name or "\\" in raw_name:
        raise AgentNameValidationError(
            code="agent_name_path_separator",
            agent_name=raw_name,
        )
    return raw_name, normalize_agent_name(raw_name)


def validate_agent_backend(backend: str) -> str:
    value = str(backend or "").strip().lower()
    if value not in AGENT_BACKENDS:
        supported = ", ".join(sorted(AGENT_BACKENDS))
        raise ValueError(f"unsupported agent backend: {backend}. Supported backends: {supported}")
    return value


def recommended_agent_model(backend: str) -> Optional[str]:
    # In-process backends select only a configured Model Hub route. An empty
    # catalog has no recommendation; do not invent an upstream model.
    return RECOMMENDED_AGENT_MODELS.get(validate_agent_backend(backend))


def resolve_resource_access_context(user_context: Any = None):
    """Resolve request ACL context while preserving local service behavior."""

    from storage import resource_access_service

    return resource_access_service.resolve_resource_access_context(user_context)


def ensure_agent_selection_access(
    connection: Connection,
    *,
    agent_name: str | None = None,
    agent_id: str | None = None,
    user_context: Any = None,
    missing_is_error: bool = False,
) -> "VibeAgent | None":
    """Resolve an Agent and require use access to that exact resource."""

    from storage import resource_access_service

    selected_name = str(agent_name or "").strip()
    selected_id = str(agent_id or "").strip()
    if not selected_name and not selected_id:
        return None

    context = resolve_resource_access_context(user_context)
    statement = select(agents)
    if selected_id:
        statement = statement.where(agents.c.id == selected_id)
    if selected_name:
        statement = statement.where(
            agents.c.normalized_name == normalize_agent_name(selected_name)
        )
    row = connection.execute(statement.limit(1)).mappings().first()
    if row is None:
        if missing_is_error:
            raise LookupError("Agent not found")
        # Members keep the pre-catalog fallback for historical backend names:
        # selecting a backend is part of Agent entitlement, not Owner identity.
        # Editors and Viewers must still resolve a real Agent row.
        if context.has_role("member"):
            return None
        raise VibeAgentAccessError("Agent access is not permitted.")

    agent = VibeAgentStore._from_row(row)
    if not resource_access_service.can_use_resource(
        context,
        "agent",
        agent.id,
        connection=connection,
    ):
        raise VibeAgentAccessError("Agent access is not permitted.")
    return agent


def ensure_agent_name_access(
    agent_name: str | None,
    *,
    user_context: Any = None,
) -> None:
    """Reject a remote task/watch binding to an inaccessible named Agent."""

    if not str(agent_name or "").strip():
        return
    context = resolve_resource_access_context(user_context)
    store = VibeAgentStore()
    try:
        try:
            store.require_accessible(str(agent_name), user_context=context)
        except ValueError:
            # Existing local/Owner definitions may predate the Agent catalog.
            # A Member binding is new data and must resolve a real Agent row,
            # matching the execution-time catalog requirement.
            if context.is_instance_owner:
                return
            raise
    finally:
        store.close()


def _require_agent_create_access(user_context: Any) -> None:
    context = resolve_resource_access_context(user_context)
    if context.can_manage_agents:
        return
    raise VibeAgentAccessError("Agent access is not permitted.")


def _require_agent_onboarding_access(user_context: Any):
    """Require Instance Owner identity for Organization Agent onboarding.

    Onboarding is a one-way bulk migration over *every* Agent row in the
    instance, not a per-resource action: the inventory discloses Agents the
    caller cannot otherwise see, and the write claims every policy-less Agent --
    built-ins and legacy/local rows nobody owns -- under the caller's private
    ACL, which hides them from everyone else and can fence an existing default
    route.

    It is deliberately NOT gated on ``can_manage_access_members``: this is a
    migration tool, not member management, so it does not belong to that
    capability even though both happen to be Owner-only today. Owner identity is
    the gate because the migration's blast radius is the whole instance.
    """

    context = resolve_resource_access_context(user_context)
    if context.is_instance_owner:
        return context
    raise VibeAgentAccessError("Agent access is not permitted.")


def _agent_onboarding_counts(inventory: list[dict[str, Any]]) -> dict[str, int]:
    return {
        "total": len(inventory),
        "system": sum(item.get("source") in {"builtin", "system"} for item in inventory),
        "custom": sum(item.get("source") not in {"builtin", "system"} for item in inventory),
        "not_onboarded": sum(item.get("status") == "not_onboarded" for item in inventory),
        "private": sum(item.get("status") == "private" for item in inventory),
        "published": sum(item.get("status") == "published" for item in inventory),
        "conflicts": sum(item.get("status") == "managed_elsewhere" for item in inventory),
    }


def _rewrite_scope_agent_name(
    raw: str | None,
    reference_names: frozenset[str],
    new_name: str,
) -> tuple[str, bool]:
    payload = _json_loads(raw, {})
    if not isinstance(payload, dict):
        return raw or "{}", False
    routing = payload.get("routing")
    if not isinstance(routing, dict):
        return raw or "{}", False
    changed = False
    for key in ("agent_name", "agent"):
        if _matches_agent_reference(routing.get(key), reference_names):
            routing[key] = new_name
            changed = True
    return (_json_dumps(payload), True) if changed else (raw or "{}", False)


def _rewrite_definition_agent_name(
    raw: str | None,
    reference_names: frozenset[str],
    new_name: str,
    *,
    direct_binding_changed: bool,
    revision: str,
) -> tuple[str, bool]:
    try:
        payload = json.loads("{}" if raw is None else raw)
    except (TypeError, ValueError) as exc:
        if direct_binding_changed:
            raise AgentReferenceRewriteError() from exc
        return raw or "{}", False
    if not isinstance(payload, dict):
        if direct_binding_changed:
            raise AgentReferenceRewriteError()
        return raw or "{}", False
    changed = direct_binding_changed
    snapshot = payload.get("session_settings_snapshot")
    if isinstance(snapshot, dict) and _matches_agent_reference(
        snapshot.get("agent_name"), reference_names
    ):
        snapshot["agent_name"] = new_name
        changed = True
    if not changed:
        return raw or "{}", False
    payload[DEFINITION_AGENT_BINDING_REVISION_KEY] = revision
    return _json_dumps(payload), True


def _rewrite_scheduled_agent_provenance(
    raw: str | None,
    reference_names: frozenset[str],
    new_name: str,
    *,
    agent_id: str,
) -> tuple[str, bool]:
    """Move routing names captured in scheduled submission metadata."""

    try:
        payload = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return raw or "{}", False
    if not isinstance(payload, dict):
        return raw or "{}", False
    provenance = payload.get("scheduled_provenance")
    if not isinstance(provenance, dict):
        return raw or "{}", False
    spec = provenance.get("platform_specific")
    if not isinstance(spec, dict):
        return raw or "{}", False

    changed = False
    for key in ("vibe_agent_name", "scheduled_target_agent_name"):
        if _owns_agent_reference(
            spec.get("vibe_agent_id"),
            spec.get(key),
            agent_id=agent_id,
            reference_names=reference_names,
        ):
            spec[key] = new_name
            changed = True
    target = spec.get("agent_session_target")
    if isinstance(target, dict) and _owns_agent_reference(
        target.get("agent_id"),
        target.get("agent_name"),
        agent_id=agent_id,
        reference_names=reference_names,
    ):
        target["agent_name"] = new_name
        changed = True
    return (_json_dumps(payload), True) if changed else (raw or "{}", False)


@dataclass(frozen=True)
class VibeAgent:
    id: str
    name: str
    normalized_name: str
    backend: str
    description: Optional[str] = None
    model: Optional[str] = None
    reasoning_effort: Optional[str] = None
    system_prompt: Optional[str] = None
    enabled: bool = True
    source: str = "user"
    source_ref: Optional[str] = None
    metadata: dict[str, Any] = field(default_factory=dict)
    archived_at: Optional[str] = None
    created_at: str = field(default_factory=_utc_now_iso)
    updated_at: str = field(default_factory=_utc_now_iso)

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["archived"] = self.archived_at is not None
        payload["display_name"] = archived_agent_original_name(self) or self.name
        payload["bot"] = agent_bot_summary(self)
        payload["former_bot"] = agent_former_bot_summary(self)
        return payload


@dataclass(frozen=True)
class AgentArchiveResult:
    agent: VibeAgent
    original_name: str
    archived_name: str
    references: dict[str, int]
    default_agent_name: Optional[str] = None


def agent_bot_summary(agent: VibeAgent) -> Optional[dict[str, Any]]:
    """The Bot an Agent is, as Agent lists show it: handle and display name, or None."""
    record = agent_bot_record(agent) if agent.archived_at is None else None
    if record is None:
        return None
    return {
        "handle": str(record["handle"]),
        "display_name": str(record.get("display_name") or ""),
        "builtin": is_main_bot_agent(agent),
    }


def agent_former_bot_summary(agent: VibeAgent) -> Optional[dict[str, Any]]:
    """The Bot an Agent was until its role was removed, or None. Setting it again brings this Bot back; an archived Agent cannot be one."""
    if agent.archived_at is not None:
        return None
    record = _agent_metadata(agent).get(BOT_METADATA_KEY)
    if not isinstance(record, dict) or not record.get("removed_at") or not str(record.get("handle") or "").strip():
        return None
    avatar = record.get("avatar")
    return {
        "handle": str(record["handle"]),
        "display_name": str(record.get("display_name") or ""),
        # A picture is served for current Bots only; it is there again once this one is.
        "avatar": avatar if isinstance(avatar, dict) and avatar.get("kind") == "emoji" else None,
    }


def archived_agent_original_name(agent: VibeAgent) -> Optional[str]:
    if agent.archived_at is None:
        return None
    archive_metadata = agent.metadata.get(AGENT_ARCHIVE_METADATA_KEY)
    if not isinstance(archive_metadata, dict):
        return None
    original_name = str(archive_metadata.get("original_name") or "").strip()
    return original_name or None


def agent_reference_is_usable(
    *,
    enabled: bool,
    archived_at: Optional[str],
    metadata: Mapping[str, Any] | None,
) -> bool:
    """Return whether an Agent may back an existing durable reference."""

    if enabled:
        return True
    archive_metadata = (metadata or {}).get(AGENT_ARCHIVE_METADATA_KEY)
    archived_was_enabled = (
        archive_metadata.get("was_enabled", True)
        if isinstance(archive_metadata, dict)
        else True
    )
    return archived_at is not None and bool(archived_was_enabled)


def resolve_effective_default_agent(connection, *, enabled_only: bool = True, for_projection: bool = False) -> VibeAgent | None:
    """Resolve the same instance-wide default used by runtime dispatch."""

    raw_name = connection.execute(
        select(state_meta.c.value_json).where(state_meta.c.key == DEFAULT_AGENT_META_KEY).limit(1)
    ).scalar_one_or_none()
    from storage.configured_assistants import configured_id

    configured_name = _json_loads(raw_name, None)
    if configured_id(configured_name):
        # Defaults store a name. An ordinary Agent can already have a name in
        # this namespace; only a Settings-owned row gets strict admission.
        row = connection.execute(select(agents).where(agents.c.normalized_name == configured_name)).mappings().first()
        if row is None or (row["source"] == "configured" and
                           (row["id"] != configured_name or row["archived_at"] is not None)):
            raise AgentUnavailableError("assistant_not_found", agent_name=configured_name, reason="missing")
        if row["source"] == "configured":
            agent = VibeAgentStore._from_row(row)
            return VibeAgentStore._require_reference_agent(agent) if enabled_only and not for_projection else agent
    candidates = [configured_name, DEFAULT_AGENT_NAME]
    seen: set[str] = set()
    for candidate in candidates:
        if not isinstance(candidate, str) or not candidate.strip():
            continue
        try:
            normalized = normalize_agent_name(candidate)
        except ValueError:
            continue
        if normalized in seen:
            continue
        seen.add(normalized)
        statement = select(agents).where(agents.c.normalized_name == normalized)
        if enabled_only:
            statement = statement.where(agents.c.enabled == 1)
        row = connection.execute(statement.limit(1)).mappings().first()
        if row is not None:
            return VibeAgentStore._from_row(row)

    if not enabled_only:
        return None
    rows = connection.execute(select(agents).where(agents.c.enabled == 1).order_by(agents.c.name)).mappings().all()
    return _implicit_default(VibeAgentStore._from_row(row) for row in rows)


# Default routing surfaces -- the instance-wide default Agent and a project's
# default Agent -- are resolved on behalf of whoever starts an unpinned session,
# never on behalf of whoever configured them. Validating the assignment against
# the resource policy's *shape* was tried and abandoned: no predicate over
# {public, scope, private, absent} is both sound and usable. `private` and
# `scope` narrow the audience; `absent` is the normal shape on a personal
# install, where no Agent carries an ACL row at all, so rejecting it refuses
# every Agent on the primary local-first deployment; and `public` still admits
# only active members of the policy's organization, while instance and project
# access are also granted to email and email-domain principals.
#
# So a default is advisory, and the ACL is enforced where it is meaningful: at
# use time, against the principal actually resolving it. A default that some
# principal cannot use degrades for that principal instead of being refused for
# everyone at assignment time.
def resolve_usable_default_agent(
    connection,
    *,
    context,
    agent: VibeAgent | None,
) -> VibeAgent | None:
    """Degrade a resolved default to one this caller may actually use.

    A default is configured by one principal and resolved by another, so the
    configurer can perfectly well name an Agent some of the audience cannot use.
    Refusing the assignment cannot fix that (see the note above), and refusing
    the session is worse than it looks: for a project default it means nobody
    except the configurer can start a normal session there.

    So fall back instead. Prefer a builtin, then any other enabled Agent the
    caller can use, so an unpinned session keeps working. Return ``None`` when
    nothing is usable and let the caller raise the existing machine-readable
    access error, which is the signal the UI uses to prompt for an explicit
    choice.

    This is the *unpinned* path only. An explicit Agent selection is a stated
    intent, not an advisory hint, so ``ensure_agent_selection_access`` still
    errors rather than silently substituting a different Agent.
    """

    from storage import resource_access_service

    def _usable(candidate: VibeAgent | None) -> bool:
        return candidate is not None and resource_access_service.can_use_resource(
            context,
            "agent",
            candidate.id,
            connection=connection,
        )

    if _usable(agent):
        return agent

    rows = (
        connection.execute(select(agents).where(agents.c.enabled == 1).order_by(agents.c.name))
        .mappings()
        .all()
    )
    # A Bot is a standing colleague, never a substitute default.
    candidates = [agent for agent in map(VibeAgentStore._from_row, rows) if not is_bot_agent(agent)]
    # Builtins first: they are the shape every install has and the one a caller
    # is most likely to be entitled to. A built-in backend's Agents still come last.
    candidates.sort(key=lambda item: (implicit_default_rank(item.backend), 0 if item.source == "builtin" else 1))
    for candidate in candidates:
        if agent is not None and candidate.id == agent.id:
            continue
        if _usable(candidate):
            return candidate
    return None


def ensure_default_agent_access(
    connection,
    *,
    user_context: Any = None,
    missing_is_error: bool = False,
) -> VibeAgent | None:
    """Resolve the effective default Agent for a caller, degrading if needed."""

    context = resolve_resource_access_context(user_context)
    agent = resolve_effective_default_agent(connection)
    if agent is None:
        if missing_is_error:
            raise LookupError("Default Agent not found")
        return None
    usable = resolve_usable_default_agent(connection, context=context, agent=agent)
    if usable is None:
        raise VibeAgentAccessError("Agent access is not permitted.")
    return usable


def ensure_session_agent_access(
    connection,
    session: dict[str, Any],
    *,
    user_context: Any = None,
    bot_conversation: bool = False,
) -> VibeAgent | None:
    """Revalidate the Agent selected by a persisted session before dispatch."""

    context = resolve_resource_access_context(user_context)
    if (bot_conversation and session.get("agent_id")
            and visible_bot_session_agent_id(connection, session.get("id")) == session["agent_id"]):
        from storage import project_access_service

        if not project_access_service.can_chat_session(connection, context, session["id"], bot_conversation=True):
            raise VibeAgentAccessError("Bot conversation access is not permitted.")
        # Only this validated permanent Session may use its fixed Agent under
        # chat authority. Agent selection and catalogue ACLs are unchanged.
        row = connection.execute(select(agents).where(agents.c.id == session["agent_id"])).mappings().one()
        return VibeAgentStore._from_row(row)
    if session.get("agent_id") or session.get("agent_name"):
        return ensure_agent_selection_access(
            connection,
            agent_name=session.get("agent_name"),
            agent_id=session.get("agent_id"),
            user_context=context,
        )
    if not session.get("agent_backend"):
        return ensure_default_agent_access(connection, user_context=context)
    # A backend-only row predates the Agent catalog. Dispatch entitlement
    # follows Agent management rank; it is not an Owner identity operation.
    if not context.has_role("member"):
        raise VibeAgentAccessError("Agent access is not permitted.")
    return None


@dataclass(frozen=True)
class AgentImportCandidate:
    name: str
    backend: str
    description: Optional[str] = None
    model: Optional[str] = None
    reasoning_effort: Optional[str] = None
    system_prompt: Optional[str] = None
    source: str = "import"
    source_ref: Optional[str] = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class AgentImportResult:
    imported: list[VibeAgent]
    skipped: list[dict[str, Any]]


class VibeAgentStore:
    def __init__(self, db_path: Optional[Path] = None, *, read_only: bool = False, track_changes: bool = True):
        self.db_path = db_path or paths.get_sqlite_state_path()
        # Read-only callers own readiness; opening a reader must never repair or
        # materialize legacy Agent models as a side effect of discovery.
        if not read_only:
            guard_source_checkout_default_state_migration(self.db_path)
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            if db_path is None:
                ensure_sqlite_state(primary_platform=resolve_primary_platform_from_config(paths.get_state_dir()))
            else:
                run_migrations(self.db_path)
        self._owns_engine = is_migration_lock_held_by_current_thread(self.db_path)
        self.engine = (
            create_sqlite_engine(self.db_path, read_only=read_only, synchronous_full=not read_only)
            if self._owns_engine
            else get_cached_sqlite_engine(self.db_path, read_only=read_only)
        )
        try:
            if not read_only:
                self.prefill_missing_models()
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

    def maybe_reload(self) -> bool:
        return self._probe is None or self._probe.has_external_write()

    def prefill_missing_models(self) -> int:
        """Materialize release recommendations on legacy model-less Agents."""

        if not RECOMMENDED_AGENT_MODELS:
            return 0
        with self.engine.connect() as conn:
            needs_prefill = conn.execute(
                select(agents.c.id)
                .where(agents.c.backend.in_(tuple(RECOMMENDED_AGENT_MODELS)))
                .where(agents.c.archived_at.is_(None))
                .where(agents.c.model.is_(None) | (func.trim(agents.c.model) == ""))
                .limit(1)
            ).first()
        if needs_prefill is None:
            return 0

        now = _utc_now_iso()
        updated = 0
        with self.engine.begin() as conn:
            for backend, model in RECOMMENDED_AGENT_MODELS.items():
                result = conn.execute(
                    agents.update()
                    .where(agents.c.backend == backend)
                    .where(agents.c.archived_at.is_(None))
                    .where(agents.c.model.is_(None) | (func.trim(agents.c.model) == ""))
                    .values(model=model, updated_at=now)
                )
                updated += int(result.rowcount or 0)
        return updated

    def list_agents(
        self,
        *,
        include_disabled: bool = True,
        include_archived: bool = False,
        user_context: Any = None,
        connection: Connection | None = None,
    ) -> list[VibeAgent]:
        from storage import resource_access_service

        context = resolve_resource_access_context(user_context)
        with nullcontext(connection) if connection is not None else self.engine.connect() as conn:
            stmt = select(agents).order_by(agents.c.name)
            if not include_disabled:
                if include_archived:
                    stmt = stmt.where(or_(agents.c.enabled == 1, agents.c.archived_at.is_not(None)))
                else:
                    stmt = stmt.where(agents.c.enabled == 1)
            if not include_archived:
                stmt = stmt.where(agents.c.archived_at.is_(None))
            rows = conn.execute(stmt).mappings().all()
            rows = resource_access_service.filter_accessible_resources(
                context,
                "agent",
                rows,
                connection=conn,
            )
            return [self._from_row(row) for row in rows]

    def organization_onboarding_inventory(self, *, user_context: Any = None) -> dict[str, Any]:
        """Return the safe owner inventory for explicit Organization onboarding."""

        from storage import resource_access_service

        context = _require_agent_onboarding_access(user_context)
        organization_id = context.organization_id if context.is_active_organization_member else None
        if not organization_id or not context.subject:
            return {
                "available": False,
                "organization_id": None,
                "agents": [],
                "counts": _agent_onboarding_counts([]),
            }

        with self.engine.connect() as conn:
            rows = conn.execute(select(agents).order_by(agents.c.name)).mappings().all()
            policies = {
                str(policy["resource_id"]): policy
                for policy in resource_access_service.list_resource_policies(
                    resource_kind="agent",
                    connection=conn,
                )
            }

        inventory: list[dict[str, Any]] = []
        for row in rows:
            agent = self._from_row(row)
            policy = policies.get(agent.id)
            visible_policy = policy if policy and policy.get("organization_id") == organization_id else None
            if policy is None:
                status = "not_onboarded"
            elif visible_policy is None:
                status = "managed_elsewhere"
            elif visible_policy.get("access_level") == "private":
                status = "private"
            else:
                status = "published"
            inventory.append(
                {
                    "id": agent.id,
                    "name": agent.name,
                    "backend": agent.backend,
                    "source": agent.source,
                    "enabled": agent.enabled,
                    "status": status,
                    "access_level": visible_policy.get("access_level") if visible_policy else None,
                    "group_ids": list(visible_policy.get("group_ids") or []) if visible_policy else [],
                    "policy_revision": int(visible_policy.get("policy_revision") or 0) if visible_policy else None,
                    "applied_acl_revision": (
                        int(visible_policy.get("last_applied_control_plane_revision") or 0)
                        if visible_policy
                        else None
                    ),
                }
            )
        return {
            "available": True,
            "organization_id": organization_id,
            "agents": inventory,
            "counts": _agent_onboarding_counts(inventory),
        }

    def onboard_organization_agents(self, *, user_context: Any = None) -> dict[str, Any]:
        """Register every missing Agent as private without replacing any ACL."""

        from storage import resource_access_service

        context = _require_agent_onboarding_access(user_context)
        if not context.is_active_organization_member or not context.organization_id or not context.subject:
            raise VibeAgentAccessError("Agent access is not permitted.")

        created = 0
        unchanged = 0
        conflicts = 0
        with self.engine.begin() as conn:
            rows = conn.execute(select(agents).order_by(agents.c.name)).mappings().all()
            policies = {
                str(policy["resource_id"]): policy
                for policy in resource_access_service.list_resource_policies(
                    resource_kind="agent",
                    connection=conn,
                )
            }
            for row in rows:
                agent = self._from_row(row)
                existing = policies.get(agent.id)
                if existing is not None:
                    if existing.get("organization_id") == context.organization_id:
                        unchanged += 1
                    else:
                        conflicts += 1
                    continue
                resource_access_service.ensure_resource_policy(
                    conn,
                    resource_kind="agent",
                    resource_id=agent.id,
                    organization_id=context.organization_id,
                    owner_user_id=context.subject,
                    owner_email=context.email,
                    access_level="private",
                    created_by_user_id=context.subject,
                    updated_by_user_id=context.subject,
                )
                created += 1

        result = self.organization_onboarding_inventory(user_context=context)
        result.update({"created": created, "unchanged": unchanged, "conflicts": conflicts})
        return result

    def get(self, name: str) -> Optional[VibeAgent]:
        normalized = normalize_agent_name(name)
        with self.engine.connect() as conn:
            row = conn.execute(
                select(agents).where(agents.c.normalized_name == normalized).limit(1)
            ).mappings().first()
            return self._from_row(row) if row else None

    def get_by_id(self, agent_id: str) -> Optional[VibeAgent]:
        cleaned = str(agent_id or "").strip()
        if not cleaned:
            return None
        with self.engine.connect() as conn:
            row = conn.execute(
                select(agents).where(agents.c.id == cleaned).limit(1)
            ).mappings().first()
            return self._from_row(row) if row else None

    def require(self, name: str) -> VibeAgent:
        agent = self.get(name)
        if agent is None:
            # Same message as before, now with a type: "this Agent is gone" is the
            # only resolution failure a caller may degrade for, and it has to be
            # distinguishable from "the catalog could not be read" (which raises
            # OperationalError from ``get`` and now propagates past the narrow catch).
            raise AgentUnavailableError(f"agent '{name}' not found", agent_name=name, reason="missing")
        return agent

    def require_enabled(self, name: str) -> VibeAgent:
        agent = self.require(name)
        if not agent.enabled or agent.archived_at is not None:
            raise AgentUnavailableError(
                f"agent '{agent.name}' is disabled", agent_name=agent.name, reason="disabled"
            )
        return agent

    def require_reference(self, name: str) -> VibeAgent:
        """Resolve a durable Agent reference, including a disabled archive."""

        return self._require_reference_agent(self.require(name))

    def routing_name_for_backend(self, backend: str) -> str:
        """The Agent name a backend choice routes to: its built-in Agent's, whatever the row is called."""

        agent = self.get_builtin_default_agent_for_backend(backend, enabled_only=False)
        return agent.name if agent is not None else backend

    def require_reference_by_id(self, agent_id: str) -> VibeAgent:
        """Resolve a durable Agent identity across rename/archive operations."""

        agent = self.get_by_id(agent_id)
        if agent is None:
            raise AgentUnavailableError(
                f"agent id '{agent_id}' not found",
                agent_name=str(agent_id),
                reason="missing",
            )
        return self._require_reference_agent(agent)

    @staticmethod
    def _require_reference_agent(agent: VibeAgent) -> VibeAgent:
        if not agent_reference_is_usable(
            enabled=agent.enabled,
            archived_at=agent.archived_at,
            metadata=agent.metadata,
        ):
            raise AgentUnavailableError(
                f"agent '{agent.name}' is disabled", agent_name=agent.name, reason="disabled"
            )
        return agent

    def require_accessible(
        self, name: str, *, user_context: Any = None, enabled_only: bool = False, connection: Connection | None = None,
    ) -> VibeAgent:
        """Return an Agent only when the caller may use its ACL resource."""

        try:
            with nullcontext(connection) if connection is not None else self.engine.connect() as conn:
                agent = ensure_agent_selection_access(
                    conn,
                    agent_name=name,
                    user_context=user_context,
                    missing_is_error=True,
                )
        except LookupError as exc:
            raise ValueError(f"agent '{name}' not found") from exc
        assert agent is not None
        if enabled_only and not agent.enabled:
            raise ValueError(f"agent '{agent.name}' is disabled")
        return agent

    def require_manageable(self, name: str, *, user_context: Any = None) -> VibeAgent:
        """Return an Agent only when the caller may change its resource."""
        with self.engine.connect() as conn:
            row = conn.execute(
                select(agents).where(agents.c.normalized_name == normalize_agent_name(name)).limit(1)
            ).mappings().first()
            if row is None:
                raise ValueError(f"agent '{name}' not found")
            agent = self._from_row(row)
            return self._require_manageable_agent(
                conn,
                agent,
                user_context=user_context,
            )

    @staticmethod
    def _require_manageable_agent(
        conn: Connection,
        agent: VibeAgent,
        *,
        user_context: Any = None,
    ) -> VibeAgent:
        """Check mutation access using the transaction that owns the Agent row."""

        from storage import resource_access_service

        context = resolve_resource_access_context(user_context)
        if not resource_access_service.can_manage_resource_acl(
            context,
            "agent",
            agent.id,
            connection=conn,
        ):
            raise VibeAgentAccessError("Agent access is not permitted.")
        return agent

    def create(
        self,
        *,
        name: str,
        backend: str,
        description: Optional[str] = None,
        model: Optional[str] = None,
        reasoning_effort: Optional[str] = None,
        system_prompt: Optional[str] = None,
        source: str = "user",
        source_ref: Optional[str] = None,
        metadata: Optional[dict[str, Any]] = None,
        enabled: bool = True,
        user_context: Any = None,
    ) -> VibeAgent:
        return self._create(
            name=name,
            backend=backend,
            description=description,
            model=model,
            reasoning_effort=reasoning_effort,
            system_prompt=system_prompt,
            source=source,
            source_ref=source_ref,
            metadata=metadata,
            enabled=enabled,
            user_context=user_context,
        )

    def _create(
        self,
        *,
        name: str,
        backend: str,
        description: Optional[str] = None,
        model: Optional[str] = None,
        reasoning_effort: Optional[str] = None,
        system_prompt: Optional[str] = None,
        source: str = "user",
        source_ref: Optional[str] = None,
        metadata: Optional[dict[str, Any]] = None,
        enabled: bool = True,
        user_context: Any = None,
        store_metadata: Optional[dict[str, Any]] = None,
        before_insert: Any = None,
        after_insert: Any = None,
    ) -> VibeAgent:
        """``create``, plus the catalog's own writes: ``store_metadata`` (store-owned keys, such as a Bot's fields)
        and ``before_insert``/``after_insert`` callbacks run under the write lock in the inserting transaction."""
        from storage import resource_access_service

        raw_name, normalized = _validated_public_agent_name(name)
        normalized_backend = validate_agent_backend(backend)
        context = resolve_resource_access_context(user_context)
        if source != "builtin":
            _require_agent_create_access(context)
        now = _utc_now_iso()
        agent = VibeAgent(
            id=uuid4().hex[:12],
            name=raw_name,
            normalized_name=normalized,
            backend=normalized_backend,
            description=_clean_optional(description),
            model=_clean_optional(model) or recommended_agent_model(normalized_backend),
            reasoning_effort=_clean_optional(reasoning_effort),
            system_prompt=_clean_optional(system_prompt),
            enabled=bool(enabled),
            source=str(source or "user"),
            source_ref=_clean_optional(source_ref),
            metadata={
                **(dict(metadata or {}) if source == "builtin" else _without_builtin_markers(metadata)),
                **dict(store_metadata or {}),
            },
            created_at=now,
            updated_at=now,
        )
        try:
            with self.engine.begin() as conn:
                if before_insert is not None:
                    reserve_write_lock(conn)
                    before_insert(conn, agent)
                conn.execute(agents.insert().values(**self._values(agent)))
                # Register a private ACL for any creating subject, including a
                # Personal/email member. Organization *use* still follows the
                # stored policy; omitting the row hid the Agent from its creator
                # because missing-policy fails closed for non-owners.
                if source != "builtin" and context.subject:
                    resource_access_service.ensure_resource_policy(
                        conn,
                        resource_kind="agent",
                        resource_id=agent.id,
                        organization_id=context.organization_id,
                        owner_user_id=context.subject,
                        owner_email=context.email,
                        access_level="private",
                        created_by_user_id=context.subject,
                        updated_by_user_id=context.subject,
                    )
                if after_insert is not None:
                    after_insert(conn, agent)
        except IntegrityError as exc:
            raise ValueError(f"agent '{name}' already exists") from exc
        return agent

    def update(
        self,
        name: str,
        *,
        description: Any = _UNSET,
        model: Any = _UNSET,
        reasoning_effort: Any = _UNSET,
        speed: Any = _UNSET,
        system_prompt: Any = _UNSET,
        metadata: Any = _UNSET,
        enabled: Any = _UNSET,
        only_if_model_unset: bool = False,
        user_context: Any = None,
    ) -> VibeAgent:
        normalized = normalize_agent_name(name)
        with self.engine.begin() as conn:
            reserve_write_lock(conn)
            row = conn.execute(
                select(agents).where(agents.c.normalized_name == normalized).limit(1)
            ).mappings().first()
            if row is None:
                raise AgentUnavailableError(
                    f"agent '{name}' not found", agent_name=name, reason="missing"
                )
            existing = self._from_row(row)
            self._require_manageable_agent(
                conn,
                existing,
                user_context=user_context,
            )
            if existing.archived_at is not None:
                raise AgentArchivedEditError(agent_name=name)
            if existing.source == "configured" and enabled is not _UNSET and bool(enabled) != existing.enabled:
                raise AssistantSettingsRequired(agent_name=existing.name)
            if only_if_model_unset and _clean_optional(existing.model):
                # Decided under the write lock, so a model chosen meanwhile stands.
                return existing

            values: dict[str, Any] = {"updated_at": _utc_now_iso()}
            if description is not _UNSET:
                values["description"] = _clean_optional(description)
            if model is not _UNSET:
                values["model"] = _clean_optional(model) or recommended_agent_model(existing.backend)
            if reasoning_effort is not _UNSET:
                values["reasoning_effort"] = _clean_optional(reasoning_effort)
            record = agent_bot_record(existing)
            if record and record["handle"] in SYSTEM_BOT_HANDLES:
                record = None
            route_changed = False
            if record and any(v is not _UNSET for v in (model, reasoning_effort, speed)):
                from core.bots import bot_session_id
                from storage.workbench_sessions_service import sync_bot_route
                from vibe.authorization import require_instance_role

                require_instance_role(resolve_resource_access_context(user_context), "member")
                changes = {key: values[key] for key in ("model", "reasoning_effort") if key in values}
                if speed is not _UNSET:
                    changes["speed"] = speed
                route_changed = sync_bot_route(
                    conn,
                    str(record.get("session_id") or "").strip() or bot_session_id(record["handle"]),
                    agent_id=existing.id,
                    seed=only_if_model_unset,
                    **changes,
                )
                if route_changed is not None:
                    values.pop("reasoning_effort", None)
                elif speed is not _UNSET:
                    raise BotChatNotReady
                if route_changed is not None or not values.get("model"):
                    values.pop("model", None)
            elif speed is not _UNSET:
                raise ValueError("Unsupported Agent fields: speed")
            if system_prompt is not _UNSET:
                values["system_prompt"] = _clean_optional(system_prompt)
            if metadata is not _UNSET:
                # The built-in markers and Bot fields belong to the catalog: a caller neither sets nor clears them.
                metadata = _without_builtin_markers(metadata)
                metadata.update(
                    (key, existing.metadata[key]) for key in STORE_OWNED_METADATA_KEYS if key in existing.metadata
                )
                values["metadata_json"] = _json_dumps(metadata)
            if enabled is not _UNSET:
                if not enabled and (is_always_enabled_agent(existing) or is_main_bot_agent(existing)):
                    raise AgentAlwaysEnabledError(agent_name=existing.name)
                if not enabled and is_bot_agent(existing):
                    raise AgentBotLockedError(agent_name=existing.name)
                values["enabled"] = 1 if bool(enabled) else 0
            if record and len(values) == 1 and not route_changed:
                return existing
            result = conn.execute(
                agents.update()
                .where(agents.c.id == existing.id)
                .where(agents.c.archived_at.is_(None))
                .values(**values)
            )
            if result.rowcount != 1:
                raise AgentArchivedEditError(agent_name=name)
            updated = conn.execute(
                select(agents).where(agents.c.id == existing.id).limit(1)
            ).mappings().one()
            agent = self._from_row(updated)
        # The Bot role is its Agent description, including edits through Agent APIs/CLI.
        if record is not None and (agent.description != existing.description or route_changed
                                   or (agent.model, agent.reasoning_effort) != (existing.model, existing.reasoning_effort)):
            from core.inbox_events import publish_bots_changed

            publish_bots_changed(str(record["handle"]))
        return agent

    def set_enabled(self, name: str, enabled: bool, *, user_context: Any = None) -> VibeAgent:
        return self.update(name, enabled=enabled, user_context=user_context)

    def rename(
        self,
        name: str,
        new_name: str,
        *,
        user_context: Any = None,
    ) -> VibeAgent:
        raw_new_name, new_normalized = _validated_public_agent_name(new_name)
        old_normalized = normalize_agent_name(name)
        now = _utc_now_iso()
        try:
            with self.engine.begin() as conn:
                reserve_write_lock(conn)
                row = conn.execute(
                    select(agents).where(agents.c.normalized_name == old_normalized).limit(1)
                ).mappings().first()
                if row is None:
                    raise AgentUnavailableError(
                        f"agent '{name}' not found", agent_name=name, reason="missing"
                )
                agent = self._from_row(row)
                self._require_manageable_agent(
                    conn,
                    agent,
                    user_context=user_context,
                )
                if agent.archived_at is not None:
                    raise AgentArchivedEditError(agent_name=name)
                if agent.source == "configured":
                    raise AssistantSettingsRequired(agent_name=agent.name)
                if is_builtin_default_agent(agent):
                    raise ValueError(f"agent '{agent.name}' is built in and cannot be renamed")
                if is_bot_agent(agent):
                    raise AgentBotLockedError(agent_name=agent.name)
                if new_normalized == agent.normalized_name:
                    if raw_new_name == agent.name:
                        return agent
                collision = conn.execute(
                    select(agents.c.id)
                    .where(agents.c.normalized_name == new_normalized)
                    .where(agents.c.id != agent.id)
                    .limit(1)
                ).first()
                if collision is not None:
                    raise ValueError(f"agent '{new_name}' already exists")

                conn.execute(
                    agents.update()
                    .where(agents.c.id == agent.id)
                    .values(name=raw_new_name, normalized_name=new_normalized, updated_at=now)
                )
                self._rewrite_references(
                    conn,
                    agent_id=agent.id,
                    reference_names=frozenset((agent.name, agent.normalized_name)),
                    new_name=raw_new_name,
                    revision=now,
                )
                default_name = self._default_agent_name(conn)
                try:
                    default_matches = (
                        default_name is not None
                        and normalize_agent_name(default_name) == agent.normalized_name
                    )
                except ValueError:
                    default_matches = False
                if default_matches:
                    self._write_default_agent_name(conn, raw_new_name, now=now)
                updated = conn.execute(
                    select(agents).where(agents.c.id == agent.id).limit(1)
                ).mappings().one()
        except IntegrityError as exc:
            raise ValueError(f"agent '{new_name}' already exists") from exc
        return self._from_row(updated)

    def archive(
        self,
        name: str,
        *,
        user_context: Any = None,
    ) -> Optional[AgentArchiveResult]:
        normalized = normalize_agent_name(name)
        now = _utc_now_iso()
        with self.engine.begin() as conn:
            reserve_write_lock(conn)
            row = conn.execute(
                select(agents).where(agents.c.normalized_name == normalized).limit(1)
            ).mappings().first()
            if row is None:
                legacy = self._legacy_archive_for_original_name(conn, normalized)
                if legacy is None:
                    return None
                self._require_manageable_agent(
                    conn,
                    legacy,
                    user_context=user_context,
                )
                return self._compact_legacy_archive(conn, legacy, now=now)
            agent = self._from_row(row)
            self._require_manageable_agent(
                conn,
                agent,
                user_context=user_context,
            )
            if agent.source == "configured" and agent.archived_at is None:
                raise AssistantSettingsRequired(agent_name=agent.name)
            if is_builtin_default_agent(agent):
                raise AgentArchiveError(
                    code="agent_builtin",
                    agent_name=agent.name,
                )
            if is_bot_agent(agent):
                raise AgentArchiveError(code=AgentBotLockedError.code, agent_name=agent.name)
            if agent.archived_at is not None:
                if agent.name.startswith(LEGACY_ARCHIVED_AGENT_NAME_PREFIX):
                    return self._compact_legacy_archive(conn, agent, now=now)
                raise AgentArchiveError(
                    code="agent_already_archived",
                    agent_name=agent.name,
                )

            default_name = self._default_agent_name(conn)
            effective_default = self._effective_default_agent(conn)
            explicit_default_matches = (
                default_name is not None
                and normalize_agent_name(default_name) == agent.normalized_name
            )
            replacement = None
            if effective_default is not None and effective_default.id == agent.id:
                replacement = self._archive_default_replacement(conn, agent)
                if replacement is None:
                    raise AgentArchiveError(
                        code="agent_no_default_replacement",
                        agent_name=agent.name,
                    )
            elif explicit_default_matches:
                replacement = effective_default

            archived_name, archived_normalized = self._available_archive_name(
                conn,
                normalized_name=agent.normalized_name,
            )

            reference_names = frozenset((agent.name, agent.normalized_name))
            references = self._reference_counts(conn, reference_names, agent_id=agent.id)
            archive_metadata = {
                "original_name": agent.name,
                "archived_at": now,
                "was_enabled": agent.enabled,
            }
            metadata = {**agent.metadata, AGENT_ARCHIVE_METADATA_KEY: archive_metadata}
            conn.execute(
                agents.update()
                .where(agents.c.id == agent.id)
                .values(
                    name=archived_name,
                    normalized_name=archived_normalized,
                    enabled=0,
                    metadata_json=_json_dumps(metadata),
                    archived_at=now,
                    updated_at=now,
                )
            )
            self._rewrite_references(
                conn,
                agent_id=agent.id,
                reference_names=reference_names,
                new_name=archived_name,
                revision=now,
            )
            if replacement is not None:
                self._write_default_agent_name(conn, replacement.name, now=now)
                remaining_default_name = replacement.name
            elif explicit_default_matches:
                conn.execute(state_meta.delete().where(state_meta.c.key == DEFAULT_AGENT_META_KEY))
                remaining_default_name = None
            else:
                remaining_default_name = default_name

            archived_agent = VibeAgent(
                **{
                    **asdict(agent),
                    "name": archived_name,
                    "normalized_name": archived_normalized,
                    "enabled": False,
                    "metadata": metadata,
                    "archived_at": now,
                    "updated_at": now,
                }
            )
            return AgentArchiveResult(
                agent=archived_agent,
                original_name=agent.name,
                archived_name=archived_name,
                references=references,
                default_agent_name=remaining_default_name,
            )

    @staticmethod
    def _available_archive_name(conn: Any, *, normalized_name: str) -> tuple[str, str]:
        slug = str(normalized_name or "agent").strip("-_")[:ARCHIVED_AGENT_SLUG_LENGTH] or "agent"
        while True:
            token = uuid4().hex[:ARCHIVED_AGENT_TOKEN_LENGTH]
            archived_name = f"{ARCHIVED_AGENT_NAME_PREFIX}{slug}-{token}"
            archived_normalized = normalize_agent_name(archived_name)
            collision = conn.execute(
                select(agents.c.id).where(agents.c.normalized_name == archived_normalized).limit(1)
            ).first()
            if collision is None:
                return archived_name, archived_normalized

    @staticmethod
    def _legacy_archive_for_original_name(conn: Any, normalized_name: str) -> Optional[VibeAgent]:
        with conn.execute(
            select(agents)
            .where(agents.c.archived_at.is_not(None))
            .order_by(agents.c.updated_at.desc())
        ) as result:
            for row in result.mappings():
                agent = VibeAgentStore._from_row(row)
                if not agent.name.startswith(LEGACY_ARCHIVED_AGENT_NAME_PREFIX):
                    continue
                original_name = archived_agent_original_name(agent)
                if original_name and normalize_agent_name(original_name) == normalized_name:
                    return agent
        return None

    def _compact_legacy_archive(
        self,
        conn: Any,
        agent: VibeAgent,
        *,
        now: str,
    ) -> AgentArchiveResult:
        original_name = archived_agent_original_name(agent) or agent.name
        archived_name, archived_normalized = self._available_archive_name(
            conn,
            normalized_name=normalize_agent_name(original_name),
        )
        reference_names = frozenset((agent.name, agent.normalized_name))
        references = self._reference_counts(conn, reference_names, agent_id=agent.id)
        conn.execute(
            agents.update()
            .where(agents.c.id == agent.id)
            .values(
                name=archived_name,
                normalized_name=archived_normalized,
                updated_at=now,
            )
        )
        self._rewrite_references(
            conn,
            agent_id=agent.id,
            reference_names=reference_names,
            new_name=archived_name,
            revision=now,
        )
        archived_agent = VibeAgent(
            **{
                **asdict(agent),
                "name": archived_name,
                "normalized_name": archived_normalized,
                "updated_at": now,
            }
        )
        return AgentArchiveResult(
            agent=archived_agent,
            original_name=original_name,
            archived_name=archived_name,
            references=references,
            default_agent_name=self._default_agent_name(conn),
        )

    def remove(self, name: str, *, user_context: Any = None) -> bool:
        from storage import resource_access_service

        with self.engine.begin() as conn:
            reserve_write_lock(conn)
            row = conn.execute(
                select(agents)
                .where(agents.c.normalized_name == normalize_agent_name(name))
                .limit(1)
            ).mappings().first()
            if row is None:
                return False
            agent = self._from_row(row)
            self._require_manageable_agent(
                conn,
                agent,
                user_context=user_context,
            )
            if is_builtin_default_agent(agent):
                raise ValueError(f"agent '{agent.name}' is built in and cannot be deleted")
            if is_bot_agent(agent):
                raise AgentBotLockedError(agent_name=agent.name)
            result = conn.execute(agents.delete().where(agents.c.id == agent.id))
            if result.rowcount:
                resource_access_service.delete_resource_policy(conn, "agent", agent.id)
            return bool(result.rowcount)

    def reference_counts(self, name: str) -> dict[str, int]:
        agent = self.get(name)
        if agent is None:
            return {}
        with self.engine.connect() as conn:
            return self._reference_counts(
                conn,
                frozenset((agent.name, agent.normalized_name)),
                agent_id=agent.id,
            )

    @staticmethod
    def _reference_counts(
        conn: Any,
        reference_names: frozenset[str],
        *,
        agent_id: str,
    ) -> dict[str, int]:
        reference_names = _normalized_agent_reference_names(reference_names)
        scope_names = conn.execute(
            select(scope_settings.c.agent_name).where(scope_settings.c.agent_name.is_not(None))
        ).scalars()
        session_rows = conn.execute(
            select(agent_sessions.c.agent_id, agent_sessions.c.agent_name)
        ).mappings()
        definition_names = conn.execute(
            select(run_definitions.c.agent_name)
            .where(run_definitions.c.agent_name.is_not(None))
            .where(run_definitions.c.deleted_at.is_(None))
        ).scalars()
        return {
            "scopes": sum(_matches_agent_reference(name, reference_names) for name in scope_names),
            "sessions": sum(
                _owns_agent_reference(
                    row["agent_id"],
                    row["agent_name"],
                    agent_id=agent_id,
                    reference_names=reference_names,
                )
                for row in session_rows
            ),
            "definitions": sum(
                _matches_agent_reference(name, reference_names) for name in definition_names
            ),
        }

    @staticmethod
    def _rewrite_references(
        conn: Any,
        *,
        agent_id: str,
        reference_names: frozenset[str],
        new_name: str,
        revision: str,
    ) -> None:
        reference_names = _normalized_agent_reference_names(reference_names)
        session_ids = [
            row["id"]
            for row in conn.execute(
                select(agent_sessions.c.id, agent_sessions.c.agent_id, agent_sessions.c.agent_name)
            ).mappings()
            if _owns_agent_reference(
                row["agent_id"],
                row["agent_name"],
                agent_id=agent_id,
                reference_names=reference_names,
            )
        ]
        if session_ids:
            conn.execute(
                agent_sessions.update()
                .where(agent_sessions.c.id.in_(session_ids))
                .values(agent_id=agent_id, agent_name=new_name)
            )

        run_ids = [
            row["id"]
            for row in conn.execute(
                select(agent_runs.c.id, agent_runs.c.agent_id, agent_runs.c.agent_name)
                .where(agent_runs.c.status.in_(("pending", "queued", "processing", "running")))
            ).mappings()
            if _owns_agent_reference(
                row["agent_id"],
                row["agent_name"],
                agent_id=agent_id,
                reference_names=reference_names,
            )
        ]
        if run_ids:
            conn.execute(
                agent_runs.update()
                .where(agent_runs.c.id.in_(run_ids))
                .values(agent_id=agent_id, agent_name=new_name)
            )

        scope_rows = conn.execute(
            select(
                scope_settings.c.scope_id,
                scope_settings.c.agent_name,
                scope_settings.c.settings_json,
                scopes.c.scope_type,
            ).select_from(scope_settings.join(scopes, scopes.c.id == scope_settings.c.scope_id))
        ).mappings().all()
        runtime_settings_changed = False
        for row in scope_rows:
            values: dict[str, Any] = {}
            if _matches_agent_reference(row["agent_name"], reference_names):
                values["agent_name"] = new_name
            settings, changed = _rewrite_scope_agent_name(
                row["settings_json"], reference_names, new_name
            )
            if changed:
                values["settings_json"] = settings
            if values:
                conn.execute(
                    scope_settings.update()
                    .where(scope_settings.c.scope_id == row["scope_id"])
                    .values(**values)
                )
                if str(row["scope_type"]) in RUNTIME_SETTINGS_SCOPE_TYPES:
                    runtime_settings_changed = True

        if runtime_settings_changed:
            mark_runtime_settings_changed(conn)

        definition_rows = conn.execute(
            select(run_definitions.c.id, run_definitions.c.agent_name, run_definitions.c.metadata_json)
            .where(run_definitions.c.deleted_at.is_(None))
        ).mappings().all()
        for row in definition_rows:
            values = {}
            direct_binding_changed = _matches_agent_reference(row["agent_name"], reference_names)
            if direct_binding_changed:
                values["agent_name"] = new_name
            metadata, changed = _rewrite_definition_agent_name(
                row["metadata_json"],
                reference_names,
                new_name,
                direct_binding_changed=direct_binding_changed,
                revision=revision,
            )
            if changed:
                values["metadata_json"] = metadata
            if values:
                conn.execute(
                    run_definitions.update()
                    .where(run_definitions.c.id == row["id"])
                    .values(**values)
                )

    @staticmethod
    def _default_agent_name(conn: Any) -> Optional[str]:
        value = conn.execute(
            select(state_meta.c.value_json).where(state_meta.c.key == DEFAULT_AGENT_META_KEY).limit(1)
        ).scalar_one_or_none()
        payload = _json_loads(value, None)
        return str(payload).strip() if payload else None

    @staticmethod
    def _write_default_agent_name(conn: Any, name: str, *, now: str) -> None:
        conn.execute(state_meta.delete().where(state_meta.c.key == DEFAULT_AGENT_META_KEY))
        conn.execute(
            state_meta.insert().values(
                key=DEFAULT_AGENT_META_KEY,
                value_json=_json_dumps(name),
                updated_at=now,
            )
        )

    @staticmethod
    def _archive_default_replacement(conn: Any, archived: VibeAgent) -> Optional[VibeAgent]:
        rows = conn.execute(
            select(agents)
            .where(agents.c.id != archived.id)
            .where(agents.c.enabled == 1)
            .where(agents.c.archived_at.is_(None))
            .order_by(agents.c.name)
        ).mappings()
        candidates = [agent for agent in map(VibeAgentStore._from_row, rows) if not is_bot_agent(agent)]
        for candidate in candidates:
            if candidate.backend == archived.backend and is_builtin_default_agent(candidate):
                return candidate
        for candidate in candidates:
            if candidate.backend == archived.backend:
                return candidate
        return _implicit_default(candidates)

    @staticmethod
    def _effective_default_agent(conn: Any) -> Optional[VibeAgent]:
        explicit_name = VibeAgentStore._default_agent_name(conn)
        if explicit_name:
            explicit = conn.execute(
                select(agents)
                .where(agents.c.normalized_name == normalize_agent_name(explicit_name))
                .where(agents.c.enabled == 1)
                .where(agents.c.archived_at.is_(None))
                .limit(1)
            ).mappings().first()
            if explicit is not None:
                return VibeAgentStore._from_row(explicit)

        fallback = conn.execute(
            select(agents)
            .where(agents.c.normalized_name == normalize_agent_name(DEFAULT_AGENT_NAME))
            .where(agents.c.enabled == 1)
            .where(agents.c.archived_at.is_(None))
            .limit(1)
        ).mappings().first()
        if fallback is not None:
            return VibeAgentStore._from_row(fallback)

        enabled = conn.execute(
            select(agents)
            .where(agents.c.enabled == 1)
            .where(agents.c.archived_at.is_(None))
            .order_by(agents.c.name)
        ).mappings()
        return _implicit_default(VibeAgentStore._from_row(row) for row in enabled)

    def import_candidates(
        self,
        candidates: Iterable[AgentImportCandidate],
        *,
        user_context: Any = None,
    ) -> AgentImportResult:
        imported: list[VibeAgent] = []
        skipped: list[dict[str, Any]] = []
        for candidate in candidates:
            try:
                if self.get(candidate.name):
                    skipped.append({"name": candidate.name, "reason": "name_conflict"})
                    continue
                imported.append(
                    self.create(
                        name=candidate.name,
                        backend=candidate.backend,
                        description=candidate.description,
                        model=candidate.model,
                        reasoning_effort=candidate.reasoning_effort,
                        system_prompt=candidate.system_prompt,
                        source=candidate.source,
                        source_ref=candidate.source_ref,
                        metadata=candidate.metadata,
                        user_context=user_context,
                    )
                )
            except VibeAgentAccessError:
                raise
            except Exception as exc:
                skipped.append({"name": candidate.name, "reason": "invalid", "error": str(exc)})
        return AgentImportResult(imported=imported, skipped=skipped)

    def ensure_default_agent(self, *, backend: str = "claude") -> VibeAgent:
        existing = self.get(DEFAULT_AGENT_NAME)
        if existing:
            self.set_default_agent_name(existing.name, user_context=instance_owner_context())
            return existing
        agent = self.create(
            name=DEFAULT_AGENT_NAME,
            backend=backend,
            description="Default avibe agent.",
            source="builtin",
            metadata={"builtin": True},
            enabled=True,
        )
        self.set_default_agent_name(agent.name, user_context=instance_owner_context())
        return agent

    def ensure_builtin_default_agent(self, *, backend: str, name: str | None = None) -> VibeAgent:
        backend = validate_agent_backend(backend)
        metadata = {**BUILTIN_DEFAULT_AGENT_METADATA, "backend": backend}
        if name is None:
            current = self.get_builtin_default_agent_for_backend(backend, enabled_only=False)
            if current is not None:
                return self._write_builtin_state(current, metadata={**current.metadata, **metadata})
            # An always-enabled backend needs its own row: when another Agent holds the
            # backend's name, the built-in takes the next free one.
            name = self._free_agent_name(backend) if is_builtin_backend(backend) else backend
        agent_name = str(name).strip()
        existing = self.get(agent_name)
        if existing:
            if existing.backend != backend:
                raise ValueError(
                    f"agent '{agent_name}' already exists with backend '{existing.backend}', "
                    f"cannot use it as the built-in default for '{backend}'"
                )
            if not is_builtin_default_agent(existing):
                # An Agent that is not the built-in keeps its own identity.
                return existing
            return self._write_builtin_state(existing, metadata={**existing.metadata, **metadata})
        return self.create(
            name=agent_name,
            backend=backend,
            description=_BUILTIN_AGENT_DESCRIPTIONS.get(
                backend, f"Default Agent for the {display_name_for_backend(backend)} backend."
            ),
            source="builtin",
            metadata=metadata,
            enabled=True,
        )

    def _free_agent_name(self, name: str) -> str:
        candidate, suffix = name, 1
        while self.get(candidate) is not None:
            suffix += 1
            candidate = f"{name}-{suffix}"
        return candidate

    def _write_builtin_state(self, agent: VibeAgent, *, metadata: Any = _UNSET, enabled: Any = _UNSET) -> VibeAgent:
        """The catalog's own write to a built-in row: its markers and enabled state."""
        values: dict[str, Any] = {}
        if metadata is not _UNSET and metadata != agent.metadata:
            values["metadata_json"] = _json_dumps(metadata)
        if enabled is not _UNSET and bool(enabled) != agent.enabled:
            values["enabled"] = 1 if enabled else 0
        if not values:
            return agent
        with self.engine.begin() as conn:
            reserve_write_lock(conn)
            conn.execute(
                agents.update().where(agents.c.id == agent.id).values(updated_at=_utc_now_iso(), **values)
            )
            row = conn.execute(select(agents).where(agents.c.id == agent.id).limit(1)).mappings().one()
        return self._from_row(row)

    def sync_builtin_default_agent(self, *, backend: str, backend_enabled: bool, name: str | None = None) -> VibeAgent:
        backend = validate_agent_backend(backend)
        agent = self.ensure_builtin_default_agent(backend=backend, name=name)
        if not is_builtin_default_agent(agent):
            return agent

        backend_enabled = bool(backend_enabled) or is_always_enabled_agent(agent)
        previous_backend_enabled = agent.metadata.get(BUILTIN_BACKEND_ENABLED_META_KEY)
        metadata = {**agent.metadata, BUILTIN_BACKEND_ENABLED_META_KEY: backend_enabled}
        should_enable = backend_enabled and previous_backend_enabled is not True
        should_disable = not backend_enabled and agent.enabled
        enabled: Any = True if should_enable else False if should_disable else _UNSET
        return self._write_builtin_state(agent, metadata=metadata, enabled=enabled)

    def ensure_builtin_default_agents(
        self,
        backends: Iterable[str],
    ) -> list[VibeAgent]:
        ensured: list[VibeAgent] = []
        enabled_backends: list[str] = []
        # A built-in backend is always enabled, whatever the caller read from config.
        for backend in (*backends, *BUILTIN_AGENT_BACKENDS):
            normalized_backend = validate_agent_backend(backend)
            if normalized_backend not in enabled_backends:
                enabled_backends.append(normalized_backend)
        enabled_backend_set = set(enabled_backends)
        for backend in enabled_backends:
            try:
                ensured.append(self.sync_builtin_default_agent(backend=backend, backend_enabled=True))
            except ValueError as exc:
                logger.warning("Skipping built-in default Agent for backend %s: %s", backend, exc)
        with self.engine.connect() as conn:
            rows = conn.execute(select(agents)).mappings().all()
        for row in rows:
            agent = self._from_row(row)
            if (
                is_builtin_default_agent(agent)
                and agent.backend not in enabled_backend_set
            ):
                self.sync_builtin_default_agent(backend=agent.backend, backend_enabled=False, name=agent.name)
        try:
            self.ensure_main_bot_agent()
        except ValueError as exc:
            logger.warning("Skipping the main Bot's Agent: %s", exc)
        from storage.configured_assistants import configured_id

        default_name = self.get_default_agent_name()
        default_agent = self.get(default_name) if default_name else None
        enabled_ensured = [agent for agent in ensured if agent.enabled]
        # A new install has no default yet and starts with the built-in Agent. A default that was
        # recorded is kept; only one that can no longer be used is replaced, by the replacement rank.
        if default_name is None:
            chosen = _first_default(enabled_ensured)
        elif (default_agent is not None and default_agent.source == "configured" and default_agent.id == default_name
              and configured_id(default_name) and default_agent.archived_at is None):
            # Settings owns this choice even while disabled. Neither listing
            # Agents nor starting the controller may rewrite it.
            chosen = None
        elif default_agent is None or not default_agent.enabled:
            chosen = _implicit_default(enabled_ensured)
        else:
            chosen = None
        if chosen is not None:
            self.set_default_agent_name(chosen.name, user_context=instance_owner_context())
        return ensured

    def get_main_bot_agent(self) -> Optional[VibeAgent]:
        """The main Bot's Agent: the oldest row the store created and marked for it, under any name."""
        with self.engine.connect() as conn:
            rows = conn.execute(
                select(agents)
                .where(agents.c.source == "builtin", agents.c.archived_at.is_(None))
                .order_by(agents.c.created_at, agents.c.id)
            ).mappings().all()
        return next((agent for agent in map(self._from_row, rows) if is_main_bot_agent(agent)), None)

    def ensure_main_bot_agent(self) -> VibeAgent:
        """The dedicated built-in Agent behind the main Bot (``bots.md`` D9).

        Created once on the Vibey backend, named ``main`` (or the next free name when a user Agent holds it), with
        the built-in Vibey Agent's model and effort at creation. It is always enabled and always the main Bot: a
        missing or removed Bot record is restored, keeping what the user chose (``MAIN_BOT_USER_FIELDS``).
        """
        current = self.get_main_bot_agent()
        if current is not None:
            record = current.metadata.get(BOT_METADATA_KEY)
            record = dict(record) if isinstance(record, dict) else {}
            restored = {**_main_bot_record(), **{key: record[key] for key in MAIN_BOT_USER_FIELDS if key in record}}
            desired_metadata = {**current.metadata, BOT_METADATA_KEY: restored}
            if current.enabled and current.archived_at is None and current.metadata == desired_metadata:
                return current
            updated = self._write_builtin_state(
                current, metadata=desired_metadata, enabled=True
            )
            if current.metadata.get(BOT_METADATA_KEY) != restored:
                from core.inbox_events import publish_bots_changed

                publish_bots_changed(MAIN_BOT_HANDLE)
            return updated
        vibey = self.get_builtin_default_agent_for_backend("vibey", enabled_only=False)

        def only_one(conn: Connection, _agent: VibeAgent) -> None:
            # Decided under the writer lock in the inserting transaction: two processes starting together create
            # one main Bot, whatever names they computed before the lock.
            rows = conn.execute(
                select(agents)
                .where(agents.c.source == "builtin", agents.c.archived_at.is_(None))
                .where(func.json_extract(agents.c.metadata_json, f"$.{BUILTIN_BOT_METADATA_KEY}") == MAIN_BOT_HANDLE)
                .limit(1)
            ).first()
            if rows is not None:
                raise _MainBotExists()

        try:
            created = self._create(
                name=self._free_agent_name(MAIN_BOT_AGENT_NAME),
                backend="vibey",
                description=MAIN_BOT_DESCRIPTION,
                model=vibey.model if vibey is not None else None,
                reasoning_effort=vibey.reasoning_effort if vibey is not None else None,
                source="builtin",
                metadata={BUILTIN_BOT_METADATA_KEY: MAIN_BOT_HANDLE, BOT_METADATA_KEY: _main_bot_record()},
                enabled=True,
                before_insert=only_one,
            )
        except (_MainBotExists, ValueError):
            # Another process created it first (or took the name it computed).
            current = self.get_main_bot_agent()
            if current is None:
                raise
            return current
        from core.inbox_events import publish_bots_changed

        publish_bots_changed(MAIN_BOT_HANDLE)
        return created

    def get_builtin_default_agent_for_backend(self, backend: str, *, enabled_only: bool = True) -> Optional[VibeAgent]:
        """The backend's built-in Agent: the one owner of built-in identity.

        It is the oldest row the store created and marked for the backend
        (``is_builtin_default_agent``; no caller can write either), under any name.
        ``enabled_only`` reports a disabled one as missing.
        """
        backend = validate_agent_backend(backend)
        with self.engine.connect() as conn:
            rows = conn.execute(
                select(agents)
                .where(agents.c.backend == backend, agents.c.source == "builtin", agents.c.archived_at.is_(None))
                .order_by(agents.c.created_at, agents.c.id)
            ).mappings().all()
        built_in = next((agent for agent in map(self._from_row, rows) if _has_builtin_markers(agent)), None)
        if built_in is None or (enabled_only and not built_in.enabled):
            return None
        return built_in

    def get_default_agent_name(self) -> Optional[str]:
        with self.engine.connect() as conn:
            return self._default_agent_name(conn)

    def set_default_agent_name(
        self,
        name: str,
        *,
        user_context: Any = None,
    ) -> None:
        normalized = normalize_agent_name(name)
        context = resolve_resource_access_context(user_context)
        if not context.can_manage_agents:
            raise VibeAgentAccessError("Agent access is not permitted.")
        now = _utc_now_iso()
        with self.engine.begin() as conn:
            reserve_write_lock(conn)
            row = conn.execute(
                select(agents).where(agents.c.normalized_name == normalized).limit(1)
            ).mappings().first()
            if row is None:
                raise AgentUnavailableError(
                    f"agent '{name}' not found", agent_name=name, reason="missing"
                )
            agent = self._from_row(row)
            self._require_manageable_agent(
                conn,
                agent,
                user_context=user_context,
            )
            if not agent.enabled or agent.archived_at is not None:
                raise AgentUnavailableError(
                    f"agent '{agent.name}' is disabled",
                    agent_name=agent.name,
                    reason="disabled",
                )
            if is_bot_agent(agent):
                # A Bot is a standing colleague with one conversation; new chats never start on its Agent.
                raise AgentBotLockedError(agent_name=agent.name)
            # No audience validation here: the default is advisory and the ACL
            # is enforced per-principal at use time. Agent managers may point
            # instance-wide routing without widening the target Agent's ACL.
            self._write_default_agent_name(conn, agent.name, now=now)

    def get_default_agent(self, *, enabled_only: bool = True, for_projection: bool = False) -> Optional[VibeAgent]:
        with self.engine.connect() as conn:
            return resolve_effective_default_agent(conn, enabled_only=enabled_only, for_projection=for_projection)

    @staticmethod
    def _from_row(row: Any) -> VibeAgent:
        return VibeAgent(
            id=row["id"],
            name=row["name"],
            normalized_name=row["normalized_name"],
            backend=row["backend"],
            description=row["description"],
            model=row["model"],
            reasoning_effort=row["reasoning_effort"],
            system_prompt=row["system_prompt"],
            enabled=bool(row["enabled"]),
            source=row["source"],
            source_ref=row["source_ref"],
            metadata=_json_loads(row["metadata_json"], {}),
            archived_at=row.get("archived_at"),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    @staticmethod
    def _values(agent: VibeAgent) -> dict[str, Any]:
        return {
            "id": agent.id,
            "name": agent.name,
            "normalized_name": agent.normalized_name,
            "description": agent.description,
            "backend": agent.backend,
            "model": agent.model,
            "reasoning_effort": agent.reasoning_effort,
            "system_prompt": agent.system_prompt,
            "enabled": 1 if agent.enabled else 0,
            "source": agent.source,
            "source_ref": agent.source_ref,
            "metadata_json": _json_dumps(agent.metadata),
            "archived_at": agent.archived_at,
            "created_at": agent.created_at,
            "updated_at": agent.updated_at,
        }


def parse_agent_file(path: Path, *, backend: str) -> AgentImportCandidate:
    backend = validate_agent_backend(backend)
    raw = path.read_text(encoding="utf-8")
    header: dict[str, Any] = {}
    body = raw.strip()
    if raw.startswith("---"):
        parts = raw.split("---", 2)
        if len(parts) >= 3:
            header = yaml.safe_load(parts[1]) or {}
            body = parts[2].strip()
    name = str(header.get("name") or path.stem).strip()
    description = header.get("description")
    model = header.get("model")
    effort_keys = (
        ("reasoning_effort", "reasoningEffort", "thought_level", "thoughtLevel")
        if backend == "antigravity"
        else ("reasoning_effort", "reasoningEffort")
    )
    reasoning_effort = next(
        (cleaned for key in effort_keys if (cleaned := _clean_optional(header.get(key))) is not None),
        None,
    )
    consumed_keys = {"name", "description", "model", *effort_keys}
    metadata = {
        key: value
        for key, value in header.items()
        if key not in consumed_keys
    }
    return AgentImportCandidate(
        name=name,
        backend=backend,
        description=str(description).strip() if description else None,
        model=str(model).strip() if model else None,
        reasoning_effort=reasoning_effort,
        system_prompt=body or None,
        source="file",
        source_ref=str(path),
        metadata=metadata,
    )


def _has_builtin_markers(agent: VibeAgent) -> bool:
    return bool(agent.metadata.get("builtin_default") or agent.metadata.get("lock_delete"))


def _without_builtin_markers(metadata: Any) -> dict[str, Any]:
    return {key: value for key, value in dict(metadata or {}).items() if key not in STORE_OWNED_METADATA_KEYS}


class _MainBotExists(Exception):
    """The main Bot's Agent was created by someone else while this one waited for the writer lock."""


#: Restoring the main Bot's store-owned record keeps its user-editable profile and conversation settings.
MAIN_BOT_USER_FIELDS = ("display_name", "avatar", "hide_details", "voice")


def _main_bot_record() -> dict[str, Any]:
    return {"handle": MAIN_BOT_HANDLE, "display_name": "", "avatar": None}


def _agent_metadata(agent: Any) -> Mapping[str, Any]:
    metadata = getattr(agent, "metadata", None)
    return metadata if isinstance(metadata, Mapping) else {}


def agent_bot_record(agent: VibeAgent) -> Optional[dict[str, Any]]:
    """The Agent's Bot fields while it is a Bot: a record with a handle and no ``removed_at``."""
    return bot_record_from_metadata(_agent_metadata(agent))


def bot_record_from_metadata(metadata: Any) -> Optional[dict[str, Any]]:
    """The same Bot check for a registry projection and a full Agent."""
    record = metadata.get(BOT_METADATA_KEY) if isinstance(metadata, Mapping) else None
    if not isinstance(record, dict) or not str(record.get("handle") or "").strip() or record.get("removed_at"):
        return None
    return record


def is_bot_agent(agent: VibeAgent) -> bool:
    return getattr(agent, "archived_at", None) is None and agent_bot_record(agent) is not None


def is_selectable_agent(agent: VibeAgent) -> bool:
    """Whether pickers offer ``agent`` and a new route may name it (``bots.md`` D1).

    Enabled Agents minus the Agents of current Bots, the main Bot's included: a Bot's Agent is internal to its Bot,
    so users pick the Bot and never its Agent. A removed Bot's Agent is an ordinary Agent again. A Session, Project,
    IM scope, or default that already names a Bot's Agent keeps it until changed, and ``vibe agent run --agent``
    still accepts any enabled Agent (D4). The Web pickers read the same rule from the Agent rows' ``bot`` field
    (``isSelectableAgent`` in ``ui/src/lib/bots.ts``).
    """
    return bool(getattr(agent, "enabled", False)) and getattr(agent, "archived_at", None) is None and (
        not is_bot_agent(agent)
    )


def is_main_bot_agent(agent: VibeAgent) -> bool:
    """The main Bot's Agent: store-made (``source == "builtin"``) and marked by the store."""
    return getattr(agent, "source", None) == "builtin" and _agent_metadata(agent).get(BUILTIN_BOT_METADATA_KEY) == (
        MAIN_BOT_HANDLE
    )


def is_builtin_default_agent(agent: VibeAgent) -> bool:
    """A backend's built-in Agent: store-made (``source == "builtin"``) and marked by the catalog."""
    return agent.source == "builtin" and _has_builtin_markers(agent)


def is_always_enabled_agent(agent: VibeAgent) -> bool:
    """The built-in Agent of a built-in backend: model, prompt and effort stay editable, ``enabled`` does not."""
    return is_builtin_default_agent(agent) and is_builtin_backend(agent.backend)


def _implicit_default(candidates: Iterable[VibeAgent]) -> Optional[VibeAgent]:
    """The first candidate by ``implicit_default_rank``, keeping the given order among equals.

    A Bot is a standing colleague, not a worker new chats start on, so it is never chosen implicitly.
    """
    return min(
        (agent for agent in candidates if not is_bot_agent(agent)),
        key=lambda agent: implicit_default_rank(agent.backend),
        default=None,
    )


def _first_default(candidates: list[VibeAgent]) -> Optional[VibeAgent]:
    """A new install's first default: the built-in backend's Agent, unless this instance can never run it."""
    from config.v2_config import hub_supply_block

    # Without a Model Hub config, the answer is the instance's own Model Hub switch: a built-in
    # backend gets every model through the Hub, so with it switched off the built-in Agent cannot run.
    for agent in candidates:
        if is_always_enabled_agent(agent) and hub_supply_block(agent.backend, None) is None:
            return agent
    return _implicit_default(candidates)


def iter_global_agent_files(source: str) -> list[tuple[Path, str]]:
    source_key = str(source or "").strip().lower()
    home = Path.home()
    if source_key == "claude":
        return [(path, "claude") for path in sorted((home / ".claude" / "agents").glob("*.md"))]
    if source_key == "codex":
        search_dirs = [home / ".codex" / "agents"]
        return [(path, "codex") for directory in search_dirs for path in sorted(directory.glob("*.md"))]
    if source_key == "opencode":
        search_dirs = [
            home / ".config" / "opencode" / "agent",
            home / ".config" / "opencode" / "agents",
        ]
        return [(path, "opencode") for directory in search_dirs for path in sorted(directory.glob("*.md"))]
    if source_key == "antigravity":
        search_dirs = [
            home / ".gemini" / "config" / "agents",
            home / ".agents" / "agents",
        ]
        return [(path, "antigravity") for directory in search_dirs for path in sorted(directory.glob("*.md"))]
    raise ValueError("--from must be one of: claude, codex, opencode, antigravity")


def _clean_optional(value: Any) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip()
    return text or None
