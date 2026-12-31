"""Applied Project access policy storage and centralized role evaluation."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import re
from typing import Any, Iterable, Mapping, Sequence

from sqlalchemy import delete, insert, select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import Connection

from config.json_time import utc_now_iso_z
from storage.agent_session_rows import is_partner_topic, is_bot_session, is_bot_session_id, visible_bot_session_agent_id, visible_bot_session_ids
from storage.models import (
    agent_sessions,
    project_access_bindings,
    project_access_policies,
    scope_settings,
    scopes,
)
from vibe.authorization import AuthorizationContext, manages

PROJECT_SCOPE_PREFIX = "avibe::project::"
PROJECT_ACCESS_MODES = frozenset({"inherit", "restricted"})
PROJECT_ACCESS_ROLES = frozenset({"editor", "viewer"})
PROJECT_PRINCIPAL_KINDS = frozenset({"email", "email_domain", "organization_group"})
MAX_CONTROL_PLANE_REVISION = (1 << 53) - 1
_ROLE_RANK = {"viewer": 1, "editor": 2, "member": 3, "owner": 4}
_EMAIL_RE = re.compile(
    r"^[a-z0-9._%+-]+@[a-z0-9](?:[a-z0-9-]*[a-z0-9])?"
    r"(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)*\.[a-z]{2,}$"
)
_DOMAIN_RE = re.compile(
    r"^(?=.{1,253}$)[a-z0-9](?:[a-z0-9-]*[a-z0-9])?"
    r"(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)*\.[a-z]{2,}$"
)


class ProjectAccessIntentError(ValueError):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class ProjectAccessIntentResult:
    project_id: str
    revision: int
    outcome: str
    error_code: str | None = None
    changed: bool = False


def project_scope_id(project_id: str) -> str:
    return f"{PROJECT_SCOPE_PREFIX}{project_id}"


def project_id_from_scope_id(scope_id: Any) -> str | None:
    if not isinstance(scope_id, str) or not scope_id.startswith(PROJECT_SCOPE_PREFIX):
        return None
    project_id = scope_id[len(PROJECT_SCOPE_PREFIX) :].strip()
    return project_id or None


def _safe_string(value: Any, *, code: str, limit: int = 240) -> str:
    if not isinstance(value, str):
        raise ProjectAccessIntentError(code)
    cleaned = value.strip()
    if (
        not cleaned
        or len(cleaned) > limit
        or any(ord(char) < 32 or ord(char) == 127 for char in cleaned)
    ):
        raise ProjectAccessIntentError(code)
    return cleaned


def _revision(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ProjectAccessIntentError("invalid_project_access_revision")
    if value < 0 or value > MAX_CONTROL_PLANE_REVISION:
        raise ProjectAccessIntentError("invalid_project_access_revision")
    return value


def _normalize_binding(raw: Any) -> dict[str, str]:
    if not isinstance(raw, Mapping):
        raise ProjectAccessIntentError("invalid_project_access_binding")
    if set(raw) != {"principal_kind", "principal_value", "access_role"}:
        raise ProjectAccessIntentError("invalid_project_access_binding")
    kind = _safe_string(raw.get("principal_kind"), code="invalid_project_access_binding")
    if kind not in PROJECT_PRINCIPAL_KINDS:
        raise ProjectAccessIntentError("invalid_project_access_binding")
    role = _safe_string(raw.get("access_role"), code="invalid_project_access_binding")
    if role not in PROJECT_ACCESS_ROLES:
        raise ProjectAccessIntentError("invalid_project_access_binding")
    value = _safe_string(
        raw.get("principal_value"),
        code="invalid_project_access_binding",
        limit=320,
    )
    if kind != "organization_group":
        value = value.lower()
    if kind == "email" and not _EMAIL_RE.fullmatch(value):
        raise ProjectAccessIntentError("invalid_project_access_email")
    if kind == "email_domain" and not _DOMAIN_RE.fullmatch(value):
        raise ProjectAccessIntentError("invalid_project_access_domain")
    if kind == "organization_group" and any(char in value for char in ("/", "\\")):
        raise ProjectAccessIntentError("invalid_project_access_group")
    return {"principal_kind": kind, "principal_value": value, "access_role": role}


def validate_project_access_intent(intent: Any) -> dict[str, Any]:
    if not isinstance(intent, Mapping):
        raise ProjectAccessIntentError("invalid_project_access_intent")
    if set(intent) - {"project_id", "revision", "mode", "bindings", "organization_id"}:
        raise ProjectAccessIntentError("invalid_project_access_intent")
    project_id = _safe_string(intent.get("project_id"), code="invalid_project_id", limit=200)
    if any(char in project_id for char in ("/", "\\")):
        raise ProjectAccessIntentError("invalid_project_id")
    revision = _revision(intent.get("revision"))
    mode = _safe_string(intent.get("mode"), code="invalid_project_access_mode")
    if mode not in PROJECT_ACCESS_MODES:
        raise ProjectAccessIntentError("invalid_project_access_mode")
    raw_bindings = intent.get("bindings")
    if not isinstance(raw_bindings, list) or len(raw_bindings) > 512:
        raise ProjectAccessIntentError("invalid_project_access_bindings")
    bindings = [_normalize_binding(binding) for binding in raw_bindings]
    if mode == "inherit" and bindings:
        raise ProjectAccessIntentError("invalid_project_access_bindings")
    keys = {(item["principal_kind"], item["principal_value"]) for item in bindings}
    if len(keys) != len(bindings):
        raise ProjectAccessIntentError("duplicate_project_access_principal")
    organization_id = intent.get("organization_id")
    if organization_id is not None:
        organization_id = _safe_string(
            organization_id,
            code="invalid_project_access_organization",
            limit=200,
        )
    return {
        "project_id": project_id,
        "revision": revision,
        "mode": mode,
        "bindings": bindings,
        "organization_id": organization_id,
    }


def _project_scope(conn: Connection, project_id: str, *, include_archived: bool = False) -> str | None:
    scope_id = project_scope_id(project_id)
    row = conn.execute(
        select(scopes.c.id, scope_settings.c.enabled)
        .select_from(scopes.outerjoin(scope_settings, scope_settings.c.scope_id == scopes.c.id))
        .where(
            scopes.c.id == scope_id,
            scopes.c.platform == "avibe",
            scopes.c.scope_type == "project",
        )
        .limit(1)
    ).first()
    if row is None or (row.enabled == 0 and not include_archived):
        return None
    return str(row.id)


def is_active_project(conn: Connection, project_id: str) -> bool:
    return _project_scope(conn, project_id) is not None


def apply_project_access_intent(
    conn: Connection,
    intent: Any,
    *,
    now: str | None = None,
) -> ProjectAccessIntentResult:
    """Atomically apply a newer validated intent or classify a replay/stale intent."""

    try:
        normalized = validate_project_access_intent(intent)
    except ProjectAccessIntentError as error:
        project_id = str(intent.get("project_id") or "") if isinstance(intent, Mapping) else ""
        revision = intent.get("revision", 0) if isinstance(intent, Mapping) else 0
        return ProjectAccessIntentResult(
            project_id=project_id,
            revision=revision if isinstance(revision, int) and not isinstance(revision, bool) else 0,
            outcome="rejected",
            error_code=error.code,
        )

    project_id = normalized["project_id"]
    revision = normalized["revision"]
    scope_id = _project_scope(conn, project_id)
    if scope_id is None:
        return ProjectAccessIntentResult(
            project_id=project_id,
            revision=revision,
            outcome="rejected",
            error_code="project_not_found",
        )

    current = conn.execute(
        select(project_access_policies).where(project_access_policies.c.project_id == project_id)
    ).mappings().first()
    applied_revision = int(current["last_applied_control_plane_revision"] or 0) if current else 0
    if revision < applied_revision:
        return ProjectAccessIntentResult(
            project_id=project_id,
            revision=revision,
            outcome="stale",
        )
    if revision == applied_revision and current is not None:
        return ProjectAccessIntentResult(
            project_id=project_id,
            revision=revision,
            outcome="applied",
        )

    timestamp = now or utc_now_iso_z(timespec="seconds")
    policy_revision = (int(current["policy_revision"] or 0) if current else 0) + 1
    statement = sqlite_insert(project_access_policies).values(
        project_id=project_id,
        scope_id=scope_id,
        organization_id=normalized["organization_id"],
        mode=normalized["mode"],
        policy_revision=policy_revision,
        last_applied_control_plane_revision=revision,
        created_at=current["created_at"] if current else timestamp,
        updated_at=timestamp,
    )
    conn.execute(
        statement.on_conflict_do_update(
            index_elements=[project_access_policies.c.project_id],
            set_={
                "scope_id": scope_id,
                "organization_id": normalized["organization_id"],
                "mode": normalized["mode"],
                "policy_revision": policy_revision,
                "last_applied_control_plane_revision": revision,
                "updated_at": timestamp,
            },
        )
    )
    conn.execute(
        delete(project_access_bindings).where(project_access_bindings.c.project_id == project_id)
    )
    if normalized["bindings"]:
        conn.execute(
            insert(project_access_bindings),
            [
                {"project_id": project_id, **binding, "created_at": timestamp}
                for binding in normalized["bindings"]
            ],
        )
    return ProjectAccessIntentResult(
        project_id=project_id,
        revision=revision,
        outcome="applied",
        changed=True,
    )


def get_project_policy(conn: Connection, project_id: str) -> dict[str, Any] | None:
    policy = conn.execute(
        select(project_access_policies).where(project_access_policies.c.project_id == project_id)
    ).mappings().first()
    if policy is None:
        return None
    bindings = conn.execute(
        select(project_access_bindings)
        .where(project_access_bindings.c.project_id == project_id)
        .order_by(
            project_access_bindings.c.principal_kind,
            project_access_bindings.c.principal_value,
        )
    ).mappings().all()
    return {**dict(policy), "bindings": [dict(binding) for binding in bindings]}


def _matching_binding_role(
    context: AuthorizationContext,
    policy: Mapping[str, Any],
    bindings: Sequence[Mapping[str, Any]],
) -> str | None:
    email = (context.email or "").strip().lower()
    domain = email.rsplit("@", 1)[1] if "@" in email else ""
    policy_organization_id = str(policy.get("organization_id") or "").strip()
    roles: list[str] = []
    for binding in bindings:
        kind = str(binding.get("principal_kind") or "")
        value = str(binding.get("principal_value") or "")
        if kind == "email" and email and value == email:
            roles.append(str(binding.get("access_role") or ""))
        elif kind == "email_domain" and domain and value == domain:
            roles.append(str(binding.get("access_role") or ""))
        elif (
            kind == "organization_group"
            and value in context.group_ids
            and (not policy_organization_id or policy_organization_id == context.organization_id)
        ):
            roles.append(str(binding.get("access_role") or ""))
    valid_roles = [role for role in roles if role in PROJECT_ACCESS_ROLES]
    return max(valid_roles, key=_ROLE_RANK.__getitem__) if valid_roles else None


def get_effective_project_role(
    conn: Connection,
    context: AuthorizationContext,
    project_id: str,
) -> str | None:
    if context.is_instance_owner:
        return "owner"
    if context.can_manage_projects:
        # Project archive is reversible. Managers must still see its record to
        # reopen the folder; session archive/execution guards remain separate.
        return context.instance_role if _project_scope(conn, project_id, include_archived=True) else None
    if not is_active_project(conn, project_id):
        return None
    return _policy_role(context, get_project_policy(conn, project_id))


def _policy_role(context: AuthorizationContext, policy: Mapping[str, Any] | None) -> str | None:
    instance_role = context.instance_role
    if instance_role not in _ROLE_RANK:
        return None
    if policy is None or policy["mode"] == "inherit":
        return instance_role
    binding_role = _matching_binding_role(context, policy, policy["bindings"])
    if binding_role is None:
        return None
    return min((instance_role, binding_role), key=_ROLE_RANK.__getitem__)


def active_project_roles(conn: Connection, context: AuthorizationContext, ids: list[str]) -> dict[str, str | None]:
    """Same decisions for a page of already loaded, active Project rows."""
    if context.can_manage_projects or not ids:
        return dict.fromkeys(ids, context.instance_role)
    policies = {p["project_id"]: dict(p, bindings=[]) for p in conn.execute(
        select(project_access_policies).where(project_access_policies.c.project_id.in_(ids))
    ).mappings()}
    if policies:
        for binding in conn.execute(select(project_access_bindings).where(
            project_access_bindings.c.project_id.in_(policies.keys())
        )).mappings():
            policies[binding["project_id"]]["bindings"].append(binding)
    return {pid: _policy_role(context, policies.get(pid)) for pid in ids}


def role_allows(role: str | None, minimum_role: str) -> bool:
    return _ROLE_RANK.get(role or "", 0) >= _ROLE_RANK.get(minimum_role, 1 << 30)


def can_read_project(conn: Connection, context: AuthorizationContext, project_id: str) -> bool:
    return role_allows(get_effective_project_role(conn, context, project_id), "viewer")


def can_chat_project(conn: Connection, context: AuthorizationContext, project_id: str) -> bool:
    return role_allows(get_effective_project_role(conn, context, project_id), "editor")


def can_manage_project(conn: Connection, context: AuthorizationContext, project_id: str) -> bool:
    return context.can_manage_projects and role_allows(
        get_effective_project_role(conn, context, project_id), "member"
    )


def filter_accessible_projects(
    conn: Connection,
    context: AuthorizationContext,
    projects: Iterable[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    return [
        dict(project)
        for project in projects
        if can_read_project(conn, context, str(project.get("id") or ""))
    ]


def bot_conversation_roles(conn: Connection, context: AuthorizationContext, ids: Sequence[str]) -> dict[str, str]:
    """One conversation read boundary for individual chats and batched roster facts."""
    if not ids or not context.can_read_instance:
        return {}
    if len(ids) == 1:
        sid = ids[0]
        return {sid: context.instance_role} if visible_bot_session_agent_id(conn, sid) is not None else {}
    visible = visible_bot_session_ids(conn)
    return {sid: context.instance_role for sid in ids if sid in visible}


def chat_visibility_role(
    conn: Connection,
    context: AuthorizationContext | None,
    session_id: str,
    *,
    bot_conversation: bool = False,
) -> str | None:
    """Single canonical rule for who sees which conversation (owner/管理者 vs 查看者).

    - Untouched private empty chats (`metadata.opened_empty_by`) are visible to their creator alone.
    - Owner & 管理者 (`manages(context)`) see every active/archived ordinary chat and partner topic
      (including root chats/topics without a Project).
    - 查看者 / non-managers see ONLY ordinary chats and partner topics inside active Projects they can
      read (`can_read_project`), read-only (`"viewer"`) on partner topics — never root chats/topics
      and never another user's untouched empty chat. An ended (archived) partner topic stays out of
      `/api/archived-chats` (`chat_visibility_sql(..., archived=True)`), while opening it by link
      stays read-only for a Viewer who can read its active Project.
    - When `bot_conversation=True`, live visible partner main chats delegate to `bot_conversation_roles`
      (read-only `"viewer"` for 查看者; `"owner"`/`"member"` for managers).
    """
    if not context or not context.can_read_instance or not session_id:
        return None
    if bot_conversation and is_bot_session(conn, session_id):
        return bot_conversation_roles(conn, context, [session_id]).get(session_id)

    row = conn.execute(
        select(
            agent_sessions.c.scope_id,
            agent_sessions.c.visibility,
            agent_sessions.c.status,
            agent_sessions.c.metadata_json,
        ).where(agent_sessions.c.id == session_id)
    ).first()
    if row is None:
        return None
    return _chat_role(context, session_id, row, lambda pid: get_effective_project_role(conn, context, pid))


def _chat_role(context, session_id, row, project_role):
    """One decision, whether a single room or its whole page supplied the facts."""
    from storage import empty_topic

    if not empty_topic.visible_to_context(row.metadata_json, context):
        return None
    pid = project_id_from_scope_id(row.scope_id)
    if is_partner_topic(session_id) or row.visibility == 'topic':
        if manages(context):
            return context.instance_role
        return 'viewer' if pid and role_allows(project_role(pid), 'viewer') else None
    if pid is None:
        return context.instance_role if manages(context) else None
    return project_role(pid)


def chat_visibility_sql(context: AuthorizationContext | None, *, archived: bool = False):
    """Exact SQL batch mirror of ``chat_visibility_role`` inside a query already scoped to readable Projects."""
    from storage import empty_topic

    c = agent_sessions.c
    if context is None:
        kind_clause = c.visibility == "foreground"
    elif manages(context):
        kind_clause = c.visibility.in_(("foreground", "topic"))
    elif archived:
        # Project read access to a live topic does not expose archived partner topics in /api/archived-chats.
        kind_clause = c.visibility == "foreground"
    else:
        kind_clause = (c.visibility == "foreground") | ((c.visibility == "topic") & c.scope_id.is_not(None))
    return kind_clause & empty_topic.sql_visible_to(context)


def can_read_partner_topic(conn: Connection, context: AuthorizationContext) -> bool:
    """Working in a topic: its writes, its cards and page, its notifications. Never granted from Project access."""
    return manages(context)


def can_read_partner_history(conn: Connection, context: AuthorizationContext, sid: str) -> bool:
    if not is_partner_topic(sid):
        return False
    return chat_visibility_role(conn, context, sid) is not None


def get_effective_session_role(
    conn: Connection,
    context: AuthorizationContext,
    session_id: str,
    *,
    bot_conversation: bool = False,
) -> str | None:
    return chat_visibility_role(conn, context, session_id, bot_conversation=bot_conversation)


def can_chat_session(
    conn: Connection, context: AuthorizationContext, session_id: str, *, bot_conversation: bool = False,
) -> bool:
    if not context.can_chat:
        return False
    return role_allows(get_effective_session_role(conn, context, session_id, bot_conversation=bot_conversation), "editor")


def get_session_project_id(conn: Connection, session_id: str) -> str | None:
    """Return a session's owning project id without applying caller access."""

    scope_id = conn.execute(
        select(agent_sessions.c.scope_id).where(agent_sessions.c.id == session_id).limit(1)
    ).scalar_one_or_none()
    return project_id_from_scope_id(scope_id)


def session_exists(conn: Connection, session_id: str) -> bool:
    """Return whether the session row still exists."""

    return conn.execute(
        select(agent_sessions.c.id).where(agent_sessions.c.id == session_id).limit(1)
    ).scalar_one_or_none() is not None


def accessible_project_ids(
    conn: Connection,
    context: AuthorizationContext,
    *,
    include_archived: bool = False,
) -> set[str]:
    query = (
        select(scopes.c.native_id, scope_settings.c.enabled)
        .select_from(scopes.outerjoin(scope_settings, scope_settings.c.scope_id == scopes.c.id))
        .where(scopes.c.platform == "avibe", scopes.c.scope_type == "project")
    )
    return {
        str(row.native_id)
        for row in conn.execute(query)
        if (include_archived or row.enabled is None or row.enabled != 0)
        and can_read_project(conn, context, str(row.native_id))
    }


def _digest_projects(conn: Connection, context: AuthorizationContext):
    # Use the batched project-list projection, not a policy read per project
    # for every 200 changes. Require the same canonical scope as _project_scope.
    query = (select(scopes.c.id, scopes.c.native_id, scope_settings.c.enabled)
             .select_from(scopes.outerjoin(scope_settings, scope_settings.c.scope_id == scopes.c.id))
             .where(scopes.c.platform == 'avibe', scopes.c.scope_type == 'project'))
    ids = [str(r.native_id) for r in conn.execute(query) if r.enabled != 0 and r.id == project_scope_id(r.native_id)]
    return {pid: role for start in range(0, len(ids), 500)
            for pid, role in active_project_roles(conn, context, ids[start:start + 500]).items()
            if role_allows(role, 'viewer')}


class ReaderAccess:
    """Project and roster facts shared by the digest and the current page. Never cached across reads."""

    def __init__(self, conn: Connection, context: AuthorizationContext):
        from storage.agent_session_rows import visible_bot_details

        self.context = context
        self.partners = visible_bot_details(conn, can_manage=context.can_manage_instance)
        self.projects = {} if manages(context) else _digest_projects(conn, context)

    def digest(self) -> str:
        basis = dict(role=self.context.instance_role or '', projects=self.projects, partners=self.partners)
        encoded = json.dumps(basis, sort_keys=True, separators=(',', ':')).encode('utf-8')
        return hashlib.sha256(encoded).hexdigest()[:32]

    def rooms(self, conn: Connection, rows):
        from storage import empty_topic
        from storage.agent_session_rows import reserved_chat_ids

        context = self.context
        if not context.can_read_instance:
            return
        reserved = reserved_chat_ids(conn)
        hidden_by_agent = dict(self.partners.values())
        projects = self.projects
        if manages(context) and not context.is_instance_owner:
            # A manager can also read an archived Project, but not a dangling scope.
            wanted = {row.scope_id for row in rows if project_id_from_scope_id(row.scope_id)}
            if wanted:
                projects = {project_id_from_scope_id(scope): context.instance_role for scope in conn.scalars(
                    select(scopes.c.id).where(scopes.c.id.in_(wanted), scopes.c.platform == 'avibe', scopes.c.scope_type == 'project'))}

        def project_role(pid):
            return 'owner' if context.is_instance_owner else projects.get(pid)

        for row in rows:
            if row.visibility not in ('foreground', 'topic'):
                continue
            if row.id in reserved:
                # Removed partners cannot fall through to the manager's root-chat rule.
                if row.id not in self.partners or not empty_topic.visible_to_context(row.metadata_json, context):
                    continue
                role, hidden = context.instance_role, self.partners[row.id][1]
            else:
                role = _chat_role(context, row.id, row, project_role)
                if not role_allows(role, 'viewer'):
                    continue
                hidden = False
                if is_partner_topic(row.id):
                    # A removed partner's topics are readable, but never their details.
                    meta = empty_topic._parse_metadata(row.metadata_json)
                    agent = meta.get('partner_agent_id') if row.visibility == 'topic' else None
                    hidden = hidden_by_agent.get(agent, True) if isinstance(agent, str) else True
            yield row, {'role': role, 'details_hidden': hidden}


def reader_access_digest(conn: Connection, context: AuthorizationContext) -> str:
    """A digest of what ``context`` may read.

    A client keeps the last one it saw, so it can notice an access change whose
    ``authorization.changed`` event it never received (every tab closed, or the
    event stream down) and clear what it stored, as that event would have
    (``docs/plans/local-sync-store.md``, access digest). A role that manages the
    instance reads every project and every Session outside one, so its role
    alone decides project access, and a new project leaves it unchanged. Any other role reads
    the active projects its policies admit, so their ids are part of it: losing
    one changes the digest, as gaining one does.
    """

    return ReaderAccess(conn, context).digest()
