"""Accepted communication records in the platform-agnostic ``messages`` table.

The workbench Inbox + per-session history both read through this
module so they get a consistent shape regardless of which platform
originated the row. Inbound content materializes here only after a Delivery is
accepted; ``append`` is for communication that is already accepted when written,
such as agent output and mirrored IM records.
"""

from __future__ import annotations

from collections import OrderedDict
import hashlib
import json
import logging
import re
import secrets
import threading
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping, Optional

from markdown_it import MarkdownIt
from markdown_it.common.utils import isMdAsciiPunct, isPunctChar, isWhiteSpace
from markdown_it.parser_inline import ParserInline
from markdown_it.rules_block.state_block import StateBlock
from markdown_it.rules_core.state_core import StateCore
from markdown_it.rules_inline.state_inline import Scanned, StateInline
from sqlalchemy import and_, bindparam, case, delete, func, literal, or_, select, update
from sqlalchemy.engine import Connection
from sqlalchemy.exc import DatabaseError

from storage.agent_session_rows import (
    INBOX_SESSION_VISIBILITIES,
    WORKSPACE_NOTICE_SESSION_ID,
    WORKSPACE_NOTICE_UNREAD_METADATA_KEY,
)
from core.notification_categories import (
    CATEGORY_BOT,
    CATEGORY_SESSION,
    category_expression,
    current_bot_session_ids,
    current_bot_session_predicate,
    normalize_category,
    split_unread_counts,
)
from storage.db import escape_sql_like
from storage.models import (
    agent_runs,
    agent_sessions,
    agents,
    message_deliveries,
    messages,
    scope_settings,
    scopes,
    session_turns,
    vault_requests,
)
from storage.pagination import PageRequest, PageResult, page_result_from_limit_plus_one
from storage.sender_identity import attach_sender_labels
from storage.sessions_service import session_agent_display_label
from vibe.authorization import AuthorizationContext, require_instance_role
from vibe.message_identity import HARNESS_TYPE, INPUT_TURN_AUTHOR_TYPES, NOTIFY_TYPE, VAULT_TYPE
from vibe.message_types import activity_role_for, is_detached_completion, spec_for, types_with


logger = logging.getLogger(__name__)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace(
        "+00:00", "Z"
    )


def canonical_message_timestamp(value: Any) -> str | None:
    """Return one lexically sortable UTC representation for Message timestamps."""

    text = str(value or "").strip()
    if not text:
        return None
    parseable = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        instant = datetime.fromisoformat(parseable)
    except ValueError:
        return text
    if instant.tzinfo is None:
        instant = instant.replace(tzinfo=timezone.utc)
    return instant.astimezone(timezone.utc).isoformat(timespec="microseconds").replace(
        "+00:00", "Z"
    )


def _timestamp_key(value: Any, row_id: Any) -> tuple[datetime, str]:
    text = str(value or "").strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        instant = datetime.fromisoformat(text)
    except ValueError:
        instant = datetime.min.replace(tzinfo=timezone.utc)
    if instant.tzinfo is None:
        instant = instant.replace(tzinfo=timezone.utc)
    return instant.astimezone(timezone.utc), str(row_id or "")


def _new_message_id() -> str:
    """Time-sortable message id.

    The durable transcript key uses Message acceptance-or-creation time plus id.
    Legacy and imported rows may still have second-resolution timestamps, so a
    microsecond-clock prefix makes the id tie-break preserve insertion order.
    The random suffix keeps ids unique within the same microsecond.
    """
    return f"msg_{int(time.time() * 1_000_000):015x}{uuid.uuid4().hex[:8]}"


def _row_to_payload(
    row: dict[str, Any],
    *,
    include_private_metadata: bool = False,
    include_local_error_detail: bool = False,
    conn: Connection | None = None,
) -> dict[str, Any]:
    try:
        content = json.loads(row.get("content_json") or "{}")
    except json.JSONDecodeError:
        content = {}
    if isinstance(content, dict):
        # A transcript row's model payload (the Avibe Agent's context) is not display:
        # no reader of a message payload uses it, and it can be large or private.
        content.pop("model", None)
        if isinstance(content.get("quick_replies"), list) and content["quick_replies"]:
            from core.message_answers import revision

            content["quick_reply_revision"] = revision(content["quick_replies"])
    try:
        metadata = json.loads(row.get("metadata_json") or "{}")
    except json.JSONDecodeError:
        metadata = {}
    # A failure notice in the workspace Session reports on another Session: name it,
    # and say whether that failed Turn can be retried from here (the same boundary
    # the retry checks when pressed). Its retry lives in that Session.
    retry_session_id = row.get("session_id")
    if (
        conn is not None
        and isinstance(content, dict)
        and isinstance(metadata, dict)
        and row.get("session_id") == WORKSPACE_NOTICE_SESSION_ID
        and row.get("type") == NOTIFY_TYPE
        and metadata.get("event") == "backend_failure"
    ):
        from storage.message_deliveries import workspace_notice_source

        # A transcript read, or the write that delivers the notice, never fails on what is added for display.
        try:
            source_session_id, turn_id = workspace_notice_source(conn, metadata)
            if source_session_id:
                retry_session_id = source_session_id
                content["failure_source"] = {"session_id": source_session_id, "retry": False}
                if turn_id:
                    from core.backend_failure_retry import workspace_notice_retry_available

                    content["failure_source"]["retry"] = workspace_notice_retry_available(
                        conn,
                        {"type": row.get("type"), "author": row.get("author"), "source": row.get("source"), "metadata": metadata},
                        source_session_id,
                        str(turn_id),
                    )
        except Exception:
            logger.debug("workspace notice source unavailable for %s", row.get("id"), exc_info=True)
    link = content.get("failure_retry") if isinstance(content, dict) else None
    if conn is not None and isinstance(link, dict):
        from storage.message_deliveries import failure_retry_state, get_delivery

        delivery = get_delivery(conn, str(link.get("delivery_id") or ""))
        content["failure_retry"] = {
            "delivery_id": link.get("delivery_id"),
            "state": (
                failure_retry_state(delivery)
                if delivery is not None and delivery["session_id"] == retry_session_id
                else "retired"
            ),
        }
    if not isinstance(metadata, dict):
        metadata = {}
    elif not include_private_metadata:
        from storage.message_deliveries import public_message_metadata

        metadata = public_message_metadata(metadata, include_local_error_detail=include_local_error_detail)
    return {
        "id": row["id"],
        "scope_id": row.get("scope_id"),
        "session_id": row.get("session_id"),
        "platform": row.get("platform"),
        "author": row.get("author"),
        "type": row.get("type"),
        "author_id": row.get("author_id"),
        "author_name": row.get("author_name"),
        "source": row.get("source"),
        "native_message_id": row.get("native_message_id"),
        "parent_native_message_id": row.get("parent_native_message_id"),
        "text": row.get("content_text") or content.get("text") or "",
        "content": content,
        "metadata": metadata,
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
        "delivered_at": row.get("delivered_at"),
        "read_at": row.get("read_at"),
    }


_AGENT_RUN_NATIVE_PREFIX = "agent_run:"


def _native_harness_provenance(native_message_id: Any) -> tuple[str | None, str | None]:
    """Recover trigger kind/definition from the stable native Message identity.

    Delivery snapshots written before provenance was carried through the durable
    queue can have null ``author_name``/``author_id`` even though the native id
    still records the exact trigger. This is read compatibility for those rows;
    current writers persist the same values directly.
    """

    parts = str(native_message_id or "").split(":")
    kind = parts[0] if parts else ""
    if kind in {"watch", "webhook", "scheduled"}:
        return kind, parts[1] if len(parts) >= 3 and parts[1] else None
    if kind in {"hook", "agent_run"}:
        return kind, None
    return None, None


def _attach_harness_provenance(
    conn: Connection,
    payloads: list[dict[str, Any]],
    *,
    authorization_context: AuthorizationContext | Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Read-side provenance for every durable Harness chat message.

    Stable native ids repair legacy queued rows whose trigger fields were lost.
    A harness ``agent_run`` prompt is stored as ``native_message_id =
    "agent_run:<execution_id>"`` with no source-session pointer (the write path
    records none). Resolve it read-side: message → its ``agent_runs`` row
    (``id == <execution_id>``) → the run's ``source_actor`` (the session that
    triggered the callback) → that session's title, so the Chat chip can name the
    source and deep-link to ``/chat/<source_session_id>``. Vault callbacks additionally
    resolve their ``vault:<request_id>`` actor into stable request type/status metadata
    so the transcript can label the callback as coming from Vault. Batched: at most
    two extra queries per page, only when such a message is present.
    """
    exec_by_msg: dict[str, str] = {}
    for payload in payloads:
        native_id = payload.get("native_message_id")
        if payload.get("source") == "harness":
            kind, definition_id = _native_harness_provenance(native_id)
            if not payload.get("author_name") and kind:
                payload["author_name"] = kind
            if not payload.get("author_id") and definition_id:
                payload["author_id"] = definition_id
        if (
            payload.get("source") == "harness"
            and isinstance(native_id, str)
            and native_id.startswith(_AGENT_RUN_NATIVE_PREFIX)
        ):
            exec_by_msg[payload["id"]] = native_id[len(_AGENT_RUN_NATIVE_PREFIX):]
    if not exec_by_msg:
        return payloads
    context = require_instance_role(authorization_context, "viewer")

    # execution_id == agent_runs.id. The source SESSION differs by run kind:
    #  - source_kind='agent'   → source_actor IS the caller session id.
    #  - source_kind='callback'→ source_actor is the parent RUN id (or a decorated
    #    "<run>:terminal:<status>"), NOT a session; the real source is the parent
    #    (delegated) run's session_id.
    runs = {
        row["id"]: row
        for row in conn.execute(
            select(
                agent_runs.c.id, agent_runs.c.source_kind,
                agent_runs.c.source_actor, agent_runs.c.parent_run_id,
            ).where(agent_runs.c.id.in_(set(exec_by_msg.values())))
        ).mappings()
    }
    callback_parents = {
        run["parent_run_id"] for run in runs.values()
        if run["source_kind"] == "callback" and run["parent_run_id"]
    }
    parent_session: dict[str, str] = {}
    if callback_parents:
        for row in conn.execute(
            select(agent_runs.c.id, agent_runs.c.session_id).where(
                agent_runs.c.id.in_(callback_parents)
            )
        ).mappings():
            sess = (row["session_id"] or "").strip()
            if sess:
                parent_session[row["id"]] = sess

    source_by_exec: dict[str, str] = {}
    for exec_id, run in runs.items():
        if run["source_kind"] == "callback":
            source_id = parent_session.get(run["parent_run_id"])
        else:
            source_id = (run["source_actor"] or "").strip() or None
        # A session id never contains ':' (decorated run/terminal forms do); guard
        # so an unexpected source_actor shape can't become a bogus /chat target.
        if source_id and ":" not in source_id:
            source_by_exec[exec_id] = source_id
    vault_by_exec: dict[str, tuple[str, dict[str, Any] | None]] = {}
    vault_request_ids: set[str] = set()
    for exec_id, run in runs.items():
        actor = str(run["source_actor"] or "").strip()
        if run["source_kind"] == "callback" and actor.startswith("vault:"):
            request_id = actor[len("vault:"):].strip()
            if request_id:
                vault_by_exec[exec_id] = (request_id, None)
                vault_request_ids.add(request_id)
    if vault_request_ids:
        request_rows = {
            str(row["id"]): dict(row)
            for row in conn.execute(
                select(
                    vault_requests.c.id,
                    vault_requests.c.request_type,
                    vault_requests.c.status,
                ).where(vault_requests.c.id.in_(vault_request_ids))
            ).mappings()
        }
        vault_by_exec = {
            exec_id: (request_id, request_rows.get(request_id))
            for exec_id, (request_id, _row) in vault_by_exec.items()
        }
    if not source_by_exec and not vault_by_exec:
        return payloads

    meta_by_session: dict[str, dict[str, Optional[str]]] = {}
    if source_by_exec:
        from storage import project_access_service

        for row in conn.execute(
            select(
                agent_sessions.c.id,
                agent_sessions.c.scope_id,
                agent_sessions.c.title,
                agent_sessions.c.agent_name,
                agent_sessions.c.agent_backend,
                agents.c.name.label("catalog_agent_name"),
                agents.c.archived_at.label("catalog_agent_archived_at"),
                agents.c.metadata_json.label("catalog_agent_metadata_json"),
            )
            .select_from(
                agent_sessions.outerjoin(
                    agents,
                    or_(
                        agents.c.id == agent_sessions.c.agent_id,
                        and_(
                            agent_sessions.c.agent_id.is_(None),
                            agents.c.name == agent_sessions.c.agent_name,
                        ),
                    ),
                )
                )
            .where(
                agent_sessions.c.id.in_(set(source_by_exec.values()))
            )
        ).mappings():
            project_id = project_access_service.project_id_from_scope_id(row["scope_id"])
            if (
                not context.can_manage_instance
                and (
                    project_id is None
                    or not project_access_service.can_read_project(conn, context, project_id)
                )
            ):
                continue
            meta_by_session[row["id"]] = {
                "title": row["title"],
                "agent_name": session_agent_display_label(row),
            }

    for payload in payloads:
        exec_id = exec_by_msg.get(payload["id"], "")
        source_id = source_by_exec.get(exec_id)
        # Only attach when the source session still exists (is in meta_by_session);
        # a stale/imported/deleted source would otherwise write source_session_id
        # and produce a dead /chat/<missing id> link with only the fallback label.
        if source_id in meta_by_session:
            meta = meta_by_session[source_id]
            payload["source_session_id"] = source_id
            payload["source_session_title"] = meta.get("title")
            payload["source_session_agent_name"] = meta.get("agent_name")
        vault_info = vault_by_exec.get(exec_id)
        if vault_info is not None:
            request_id, request = vault_info
            metadata = dict(payload.get("metadata") or {})
            metadata.setdefault("source_kind", "callback")
            metadata.setdefault("source_actor", f"vault:{request_id}")
            if request is not None:
                metadata.setdefault("vault_request_type", request.get("request_type"))
                metadata.setdefault("vault_request_status", request.get("status"))
            payload["metadata"] = metadata
    return payloads


def _attach_transcript_identity(
    conn: Connection,
    payloads: list[dict[str, Any]],
    *,
    authorization_context: AuthorizationContext | Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Everything a transcript row needs read-side but does not store.

    One entry point for enrichments so every transcript window inherits them
    together instead of picking up whichever one its neighbour happened to call.
    """
    enriched = attach_sender_labels(
        conn,
        _attach_harness_provenance(
            conn, payloads, authorization_context=authorization_context
        ),
    )
    from core.mention_resolution import enrich_message_rows_in_conn

    enrich_message_rows_in_conn(
        conn, enriched, authorization_context=authorization_context
    )
    return enriched


def transcript_order_value(table: Any = messages) -> Any:
    """SQLite ordering key for when a Message entered the transcript.

    A queued Delivery may be submitted while another Turn is active. Its Message
    is authored then but enters the transcript only when native start accepts it,
    recorded in ``delivered_at``. Directly accepted rows have no ``delivered_at``
    and keep their microsecond ``created_at`` plus id tie-break.
    """

    return func.coalesce(table.c.delivered_at, table.c.created_at)


_WS_RE = re.compile(r"\s+")

# Snippet window radii (chars) either side of the matched term. Tuned for a
# single-line result row: a little context before, a bit more after.
_SNIPPET_BEFORE = 40
_SNIPPET_AFTER = 50
# Fallback head shown when the term isn't found in ``content_text`` (e.g. the
# match lived in a non-text field) — keeps the row from rendering empty.
_SNIPPET_FALLBACK_HEAD = 90


def _collapse_ws(value: str) -> str:
    """Collapse any run of whitespace/newlines to a single space (no strip)."""
    return _WS_RE.sub(" ", value)


def build_snippet(content_text: str, query: str) -> dict[str, str]:
    """Split *content_text* into ``{prefix, match, suffix}`` around *query*.

    The match is located case-insensitively but ``match`` carries the ORIGINAL
    casing from the text. A window of ~``_SNIPPET_BEFORE`` chars before and
    ~``_SNIPPET_AFTER`` after is kept; whitespace/newlines are collapsed to single
    spaces so the row stays one line. A leading ``…`` marks a prefix truncated at
    the start, a trailing ``…`` a suffix truncated at the end. When the query
    isn't found, fall back to the first ~``_SNIPPET_FALLBACK_HEAD`` chars as the
    prefix with an empty match (so the API contract — three string fields — holds
    regardless of where the DB matched)."""
    text = content_text or ""
    idx = text.lower().find(query.lower())
    if idx == -1:
        head = text[:_SNIPPET_FALLBACK_HEAD]
        prefix = _collapse_ws(head)
        if len(text) > _SNIPPET_FALLBACK_HEAD:
            prefix = f"{prefix}…"
        return {"prefix": prefix, "match": "", "suffix": ""}

    end = idx + len(query)
    start = max(0, idx - _SNIPPET_BEFORE)
    stop = min(len(text), end + _SNIPPET_AFTER)

    prefix = _collapse_ws(text[start:idx])
    match = text[idx:end]  # original casing
    suffix = _collapse_ws(text[end:stop])
    if start > 0:
        prefix = f"…{prefix}"
    if stop < len(text):
        suffix = f"{suffix}…"
    return {"prefix": prefix, "match": match, "suffix": suffix}


def search_messages(
    conn: Connection,
    *,
    query: str,
    platform: str = "avibe",
    types: Optional[Iterable[str]] = None,
    limit: int = 50,
    include_archived: bool = False,
    scope_ids: Optional[Iterable[str]] = None,
    hidden_session_ids: Optional[Iterable[str]] = None,
) -> dict[str, Any]:
    """Global message-content search, grouped by session.

    Substring (case-insensitive) ``LIKE`` over ``messages.content_text``, with
    optional FTS5 trigram candidates plus unindexed changes, scoped
    to one ``platform`` (Workbench = ``avibe``) and a set of transcript-visible
    ``types`` (human prompts + harness prompts + the agent's rendered ``result``
    replies + Show annotations — all land on a message the chat
    actually renders, so a clicked result is always jumpable). Archived SESSIONS
    are excluded unless ``include_archived=True`` opts them in (archive is
    terminal, so those transcripts are read-only — the flag only makes them
    findable). Messages under an archived PROJECT are excluded
    UNCONDITIONALLY, independent of ``include_archived``:
    ``projects_service.archive_project``
    disables a project by setting ``scope_settings.enabled = 0`` (its sessions
    stay ``active``), so the scope's disabled state is the authoritative
    "archived project" signal here, and project archive is reversible through its
    own restore flow rather than through search. A scope with no
    ``scope_settings`` row is
    treated as enabled (legacy / folder-less projects never got one). ``limit``
    caps the number of returned matched messages (newest first); the matches
    are then grouped into sessions. The snippet is built in Python (see
    :func:`build_snippet`) so the client renders ``match`` with a highlight and
    needs no offset math.

    Returns ``{"sessions": [...], "total": <#matches>, "session_count": <#sessions>}``
    where each session is ``{session_id, title, project_id, project_name,
    archived, matches: [{id, author, source, type, created_at, snippet}]}``.
    ``archived`` is always present and is ``False`` for every group in the
    default (opt-out) mode. Sessions are
    ordered by their most-recent match; matches are newest-first within a session.
    An empty / whitespace query short-circuits to an empty result.
    """
    cleaned = (query or "").strip()
    if not cleaned:
        return {"sessions": [], "total": 0, "session_count": 0}
    allowed_scope_ids = list(dict.fromkeys(scope_ids)) if scope_ids is not None else None
    if allowed_scope_ids == []:
        return {"sessions": [], "total": 0, "session_count": 0}

    like = escape_sql_like(cleaned)
    type_list = list(types if types is not None else types_with("searchable"))
    effective_limit = min(max(int(limit), 1), 200)
    # Applied in place below so the default (opt-out) statement keeps exactly the
    # predicates — and the predicate order — it had before the flag existed.
    archived_session_filters = () if include_archived else (agent_sessions.c.status != "archived",)

    from storage.message_search_index import candidate_messages

    index_attempt = False

    def load_rows(indexed: bool) -> list[Mapping[str, Any]]:
        nonlocal index_attempt
        # Python SQLite does not BEGIN for SELECT in legacy transaction mode.
        # Pin readiness and candidates to one snapshot; preserve caller writes.
        with conn.begin_nested():
            index_attempt = indexed
            indexed_source = candidate_messages(conn, cleaned) if indexed else None
            index_attempt = indexed_source is not None
            message_rows = messages if indexed_source is None else indexed_source

            stmt = (
                select(
                    message_rows.c.id,
                    message_rows.c.session_id,
                    message_rows.c.author,
                    message_rows.c.source,
                    message_rows.c.type,
                    message_rows.c.content_text,
                    message_rows.c.created_at,
                    agent_sessions.c.title,
                    agent_sessions.c.status,
                    scopes.c.native_id.label("project_id"),
                    scopes.c.display_name.label("project_name"),
                )
                .select_from(
                    message_rows.join(agent_sessions, agent_sessions.c.id == message_rows.c.session_id)
                    .join(scopes, scopes.c.id == agent_sessions.c.scope_id, isouter=True)
                    .join(scope_settings, scope_settings.c.scope_id == agent_sessions.c.scope_id, isouter=True)
                )
                .where(message_rows.c.platform == platform)
                .where(message_rows.c.type.in_(type_list))
                .where(message_rows.c.content_text.is_not(None))
                .where(message_rows.c.content_text.ilike(f"%{like}%", escape="\\"))
                .where(*archived_session_filters)
                # Search is narrower than the inbox: system/background rows are
                # not conversations a user can open from a search result.
                .where(agent_sessions.c.visibility == "foreground")
                # A disabled project never becomes searchable through session
                # archive opt-in. Legacy scopes without settings are enabled.
                .where(or_(scope_settings.c.enabled.is_(None), scope_settings.c.enabled != 0))
                .order_by(transcript_order_value(message_rows).desc(), message_rows.c.id.desc())
                .limit(effective_limit)
            )
            if allowed_scope_ids is not None:
                stmt = stmt.where(agent_sessions.c.scope_id.in_(allowed_scope_ids))
            hidden = _hidden_ids(hidden_session_ids)
            if hidden:
                stmt = stmt.where(message_rows.c.session_id.not_in(hidden))
            return list(conn.execute(stmt).mappings().all())

    try:
        rows = load_rows(True)
    except DatabaseError as exc:
        if not index_attempt:
            raise
        # The accelerator is derived, never an availability gate for the ledger.
        # Retry once with exactly the same access predicates, after rolling back
        # only our savepoint. A failure of the original query still propagates.
        code = getattr(exc.orig, "sqlite_errorcode", None)
        logger.warning(
            "Message search index failed (%s, sqlite_code=%s); retrying authoritative LIKE search",
            type(exc.orig).__name__, code if type(code) is int else None,
        )
        rows = load_rows(False)

    # Group by session, preserving the newest-match-first row order: the first
    # time a session appears is its most-recent match, so insertion order already
    # ranks sessions by recency and matches stay newest-first within each.
    grouped: dict[str, dict[str, Any]] = {}
    total = 0
    for row in rows:
        session_id = row["session_id"]
        bucket = grouped.get(session_id)
        if bucket is None:
            bucket = {
                "session_id": session_id,
                "title": row["title"],
                "project_id": row["project_id"],
                "project_name": row["project_name"],
                "archived": row["status"] == "archived",
                "matches": [],
            }
            grouped[session_id] = bucket
        bucket["matches"].append(
            {
                "id": row["id"],
                "author": row["author"],
                "source": row["source"],
                "type": row["type"],
                "created_at": row["created_at"],
                "snippet": build_snippet(row["content_text"], cleaned),
            }
        )
        total += 1

    sessions = list(grouped.values())
    return {"sessions": sessions, "total": total, "session_count": len(sessions)}


_LEGACY_RESULT_FOOTER_RE = re.compile(
    r"^(?:✅|⚠️|❌) (?:⏱️ (?:[0-9]+m )?[0-9]+s(?: · 🪙 [0-9]+(?:\.[0-9]+)?[kM]? tok)?|🪙 [0-9]+(?:\.[0-9]+)?[kM]? tok)\Z"
)
_MEDIA_PROXY_URL_RE = re.compile(r"^/api/media/[^/?#]+")
_HTTP_URL_RE = re.compile(r"^https?://", re.IGNORECASE)
_HEALTH_REQUEST_ID_RE = re.compile(r"^mreq_[0-9a-f]{32}\Z")
_HEALTH_REQUEST_OPERATIONS = frozenset({"health.connect", "health.refresh"})
_HEALTH_REQUEST_STATES = frozenset({"queued", "claimed", "succeeded", "failed", "expired", "canceled"})
_SECRET_REQUEST_RE = re.compile(r"\$<([A-Za-z_][A-Za-z0-9_]*)>")
_MARKDOWN_CODE_SPAN_RE = re.compile(r"```[\s\S]*?```|~~~[\s\S]*?~~~|`[^`\n]*`")
_INDENTED_CODE_LINE_RE = re.compile(r"^(?: {4}|\t)")
_TASK_LIST_PREFIX_RE = re.compile(r"^\[[ xX]\][ \t]+")
_NON_AGENT_KEY_RE = re.compile(r"[^a-z0-9_-]+")
_INLINE_CODE_SPAN_RE = re.compile(r"(?<!`)(`+)(?!`)(?:(?!\r?\n\r?\n)[\s\S])*?(?<!`)\1(?!`)")


def _is_cjk_char(ch: str) -> bool:
    code = ord(ch)
    return (
        0x3000 <= code <= 0x30FF
        or 0x4E00 <= code <= 0x9FFF
        or 0xAC00 <= code <= 0xD7AF
        or 0xFF00 <= code <= 0xFFEF
    )


def _is_cjk_punct(ch: str) -> bool:
    # Strictly CJK / fullwidth punctuation (not general Latin curly quotes like “”‘’),
    # so `中文**「重要」**B` relaxes flanking while all-Latin `A**“quoted”**B` stays verbatim.
    code = ord(ch)
    return 0x3000 <= code <= 0x303F or 0xFF00 <= code <= 0xFFEF


class _CjkFriendlyStateInline(StateInline):
    """Align ``markdown-it`` ``*`` delimiter flanking with ``remark-cjk-friendly`` inside the
    real inline tokenizer (so mixed CJK/Latin flanks, fences, inline code, escapes, and
    whitespace all match the shipped remark parser)."""

    def scanDelims(self, start: int, canSplitWord: bool) -> Scanned:
        res = super().scanDelims(start, canSplitWord)
        if self.src[start] != "*":
            return res
        last_ch = self.src[start - 1] if start > 0 else " "
        next_pos = start + res.length
        next_ch = self.src[next_pos] if next_pos < self.posMax else " "
        if not (_is_cjk_char(last_ch) or _is_cjk_char(next_ch) or _is_cjk_punct(last_ch) or _is_cjk_punct(next_ch)):
            return res
        last_ws = isWhiteSpace(ord(last_ch))
        next_ws = isWhiteSpace(ord(next_ch))
        last_punct = isMdAsciiPunct(ord(last_ch)) or isPunctChar(last_ch)
        next_punct = isMdAsciiPunct(ord(next_ch)) or isPunctChar(next_ch)
        # In remark-cjk-friendly, CJK/fullwidth punctuation does not block flanking,
        # and general punctuation (e.g. curly quotes) relaxes only when flanked by a CJK char.
        next_blocks_left = next_punct and not _is_cjk_punct(next_ch)
        last_blocks_right = last_punct and not _is_cjk_punct(last_ch)
        left_flanking = not (
            next_ws or (next_blocks_left and not (last_ws or last_punct or _is_cjk_char(last_ch)))
        )
        right_flanking = not (
            last_ws or (last_blocks_right and not (next_ws or next_punct or _is_cjk_char(next_ch)))
        )
        return Scanned(left_flanking, right_flanking, res.length)


class _CjkFriendlyParserInline(ParserInline):
    def parse(self, src: str, md: Any, env: Any, tokens: list[Any]) -> list[Any]:
        state = _CjkFriendlyStateInline(src, md, env, tokens)
        self.tokenize(state)
        for rule in self.ruler2.getRules(""):
            rule(state)
        return state.tokens


def _dedent_columns(line: str, max_cols: int, bs_count: int = 0) -> str:
    """Strip up to ``max_cols`` leading indentation columns (expanding 4-col tabs)."""
    col = 0
    idx = 0
    length = len(line)
    while idx < length and col < max_cols:
        ch = line[idx]
        if ch == " ":
            col += 1
            idx += 1
        elif ch == "\t":
            tab_w = 4 - ((col + bs_count) % 4)
            if col + tab_w > max_cols:
                return " " * (col + tab_w - max_cols) + line[idx + 1 :]
            col += tab_w
            idx += 1
        else:
            break
    return line[idx:]


def _update_fn_fence_state(
    dedented: str,
    fence_char: str | None,
    fence_len: int,
) -> tuple[str | None, int, bool]:
    """Track fenced code state inside a footnote definition so lines after a closed fence
    never lazily continue the footnote."""
    stripped = dedented.lstrip(" ")
    indent = len(dedented) - len(stripped)
    if fence_char is not None:
        if (
            indent <= 3
            and stripped.startswith(fence_char * fence_len)
            and stripped.strip() == fence_char * len(stripped.strip())
        ):
            return None, 0, True
        return fence_char, fence_len, False
    if indent <= 3 and (stripped.startswith("```") or stripped.startswith("~~~")):
        ch = stripped[0]
        run_len = len(stripped) - len(stripped.lstrip(ch))
        if ch != "`" or "`" not in stripped[run_len:]:
            return ch, run_len, False
    return None, 0, False


def _gfm_footnote_def(state: StateBlock, startLine: int, endLine: int, silent: bool) -> bool:
    """Parser-level GFM footnote definition block rule (runs after code/fence/html_block/
    blockquote/list recognition, in strictly O(N) linear time, sharing ``state.env``)."""
    if state.is_code_block(startLine):
        return False
    pos = state.bMarks[startLine] + state.tShift[startLine]
    max_pos = state.eMarks[startLine]
    if pos + 4 >= max_pos:
        return False
    src = state.src
    if src[pos] != "[" or src[pos + 1] != "^":
        return False

    close_idx = pos + 2
    while close_idx < max_pos:
        ch = src[close_idx]
        if ch == "]":
            break
        if ch in (" ", "\t", "\n", "\r", "["):
            return False
        close_idx += 1
    if close_idx == pos + 2 or close_idx + 1 >= max_pos or src[close_idx] != "]" or src[close_idx + 1] != ":":
        return False
    if silent:
        return True

    norm_id = src[pos + 2 : close_idx].lower()
    body_start = close_idx + 2
    while body_start < max_pos and src[body_start] in (" ", "\t"):
        body_start += 1
    first_line = src[body_start:max_pos]

    fence_char, fence_len, just_closed_fence = _update_fn_fence_state(first_line, None, 0)
    fn_lines: list[str] = [first_line]
    pending_blanks: list[str] = []
    terminator_rules = state.md.block.ruler.getRules("paragraph")

    cur = startLine + 1
    while cur < endLine:
        if state.isEmpty(cur):
            pending_blanks.append("")
            cur += 1
            continue
        if state.sCount[cur] - state.blkIndent >= 4:
            if pending_blanks:
                fn_lines.extend(pending_blanks)
                pending_blanks.clear()
            dedented = _dedent_columns(
                src[state.bMarks[cur] : state.eMarks[cur]],
                state.blkIndent + 4,
                state.bsCount[cur],
            )
            fence_char, fence_len, just_closed_fence = _update_fn_fence_state(dedented, fence_char, fence_len)
            fn_lines.append(dedented)
            cur += 1
            continue
        # Non-blank line with indent < blkIndent + 4:
        # Buffered blank lines always end the footnote; otherwise allow lazy paragraph
        # continuation only when the preceding line is an open paragraph line and no
        # paragraph-interrupting block rule matches at `cur`.
        if pending_blanks or state.sCount[cur] < state.blkIndent or just_closed_fence or fence_char is not None:
            break
        if not fn_lines[-1].strip():
            break
        if any(rule(state, cur, endLine, True) for rule in terminator_rules):
            break
        dedented = _dedent_columns(
            src[state.bMarks[cur] : state.eMarks[cur]],
            state.blkIndent + 4,
            state.bsCount[cur],
        )
        fn_lines.append(dedented)
        cur += 1

    # Every line between the last content line and `cur` was blank, so advancing straight to
    # `cur` guarantees each blank line is inspected at most once (strictly linear time).
    state.line = cur

    footnotes = state.env.setdefault("footnotes", {"defs": {}, "order": [], "ordinals": {}})
    if norm_id not in footnotes["defs"]:
        fn_src = "\n".join(fn_lines)
        fn_tokens: list[Any] = []
        if fn_src.strip():
            state.md.block.parse(fn_src, state.md, state.env, fn_tokens)
        footnotes["defs"][norm_id] = fn_tokens
    return True


def _gfm_footnote_ref(state: StateInline, silent: bool) -> bool:
    """Parser-level GFM footnote reference inline rule (runs after escape/backticks)."""
    # Return False in silent mode so parseLinkLabel does not mistake `[^a]` inside
    # `[label [^a]](url)` for a forbidden nested link.
    if silent:
        return False
    pos = state.pos
    max_pos = state.posMax
    if pos + 3 >= max_pos:
        return False
    src = state.src
    if src[pos] != "[" or src[pos + 1] != "^":
        return False
    footnotes = state.env.get("footnotes")
    if not footnotes or not footnotes.get("defs"):
        return False
    close_idx = pos + 2
    while close_idx < max_pos:
        ch = src[close_idx]
        if ch == "]":
            break
        if ch in (" ", "\t", "\n", "\r", "["):
            return False
        close_idx += 1
    if close_idx == pos + 2 or close_idx >= max_pos or src[close_idx] != "]":
        return False
    norm_id = src[pos + 2 : close_idx].lower()
    if norm_id not in footnotes["defs"]:
        return False
    if not silent:
        ordinals = footnotes["ordinals"]
        ordinal = ordinals.get(norm_id)
        if ordinal is None:
            order = footnotes["order"]
            order.append(norm_id)
            ordinal = len(order)
            ordinals[norm_id] = ordinal
        tok = state.push("text", "", 0)
        tok.content = str(ordinal)
    state.pos = close_idx + 1
    return True


def _gfm_footnote_tail(state: StateCore) -> None:
    """Parse inline tokens for referenced footnotes using the shared document ``state.env``
    (preserving document reference links and resolving recursive note-to-note references)."""
    footnotes = state.env.get("footnotes")
    if not footnotes:
        return
    defs = footnotes.get("defs")
    order = footnotes.get("order")
    if not defs or not order:
        return
    idx = 0
    while idx < len(order):
        fn_id = order[idx]
        idx += 1
        fn_tokens = defs.get(fn_id)
        if not fn_tokens:
            continue
        for tok in fn_tokens:
            if tok.type == "inline":
                tok.children = []
                state.md.inline.parse(tok.content, state.md, state.env, tok.children)
        state.tokens.extend(fn_tokens)


def _build_find_markdown() -> MarkdownIt:
    # CommonMark + GFM tables + single/double-tilde strikethrough + GFM footnotes +
    # CJK-friendly `*` flanking.
    # html=True recognizes raw HTML blocks/inline tags as html_block/html_inline tokens (so
    # Markdown inside `<div>**bold** [docs](/url) &amp;</div>` is NOT reparsed), and we emit
    # their tok.content verbatim as inert text — matching ReactMarkdown without skipHtml.
    # validateLink=True tokenizes `[Open](file:///...)` as a link label without executing URLs.
    md = MarkdownIt(
        "commonmark",
        {"html": True, "strikethrough_single_tilde": True},
    ).enable(["table", "strikethrough"])
    md.block.ruler.before(
        "reference",
        "gfm_footnote_def",
        _gfm_footnote_def,
        {"alt": ["paragraph", "reference", "blockquote", "list"]},
    )
    md.inline.ruler.before("link", "gfm_footnote_ref", _gfm_footnote_ref)
    md.core.ruler.after("inline", "gfm_footnote_tail", _gfm_footnote_tail)
    cjk_inline = _CjkFriendlyParserInline()
    cjk_inline.ruler = md.inline.ruler
    cjk_inline.ruler2 = md.inline.ruler2
    md.inline = cjk_inline
    md.validateLink = lambda _url: True  # type: ignore[method-assign]
    return md


_FIND_MARKDOWN = _build_find_markdown()

_FIND_BATCH_SIZE = 256
_FIND_PROJECTION_CACHE_MAX_ENTRIES = 4096
_FIND_PROJECTION_CACHE_MAX_BYTES = 4 * 1024 * 1024
_FIND_PROJECTION_CACHE_MAX_ENTRY_BYTES = 64 * 1024


class _ScanResistantProjectionCache:
    """Bounded, byte-budgeted, scan-resistant 2-segment cache with ghost admission.

    - ``protected`` is capped (80% of entries/bytes, or ``max_entries - 1`` when small) so
      one warmed session can never monopolize the whole cache and starve a new active session.
    - Cold misses enter ``probation``; evicted probation keys are remembered in a bounded
      ``ghost`` set. A second visit to a ghost key promotes straight into ``protected`` (aging
      out ``protected``'s LRU), while a one-pass scan slightly above capacity evicts probation
      MRU so earlier rows stay warm. Oversized entries bypass caching entirely.
    """

    def __init__(
        self,
        *,
        max_entries: int = _FIND_PROJECTION_CACHE_MAX_ENTRIES,
        max_bytes: int = _FIND_PROJECTION_CACHE_MAX_BYTES,
        max_entry_bytes: int = _FIND_PROJECTION_CACHE_MAX_ENTRY_BYTES,
    ) -> None:
        self._lock = threading.Lock()
        self._max_entries = max_entries
        self._max_protected = (
            max(1, min(max_entries - 1, int(max_entries * 0.8))) if max_entries >= 2 else max_entries
        )
        self._max_bytes = max_bytes
        self._max_protected_bytes = int(max_bytes * 0.8) if max_entries >= 2 else max_bytes
        self._max_entry_bytes = max_entry_bytes
        self._max_ghost = max(16, max_entries * 2)
        self._protected: "OrderedDict[tuple[Any, ...], tuple[tuple[str, ...], int]]" = OrderedDict()
        self._probation: "OrderedDict[tuple[Any, ...], tuple[tuple[str, ...], int]]" = OrderedDict()
        self._ghost: "OrderedDict[tuple[Any, ...], None]" = OrderedDict()
        self._protected_bytes = 0
        self._probation_bytes = 0

    def clear(self) -> None:
        with self._lock:
            self._protected.clear()
            self._probation.clear()
            self._ghost.clear()
            self._protected_bytes = 0
            self._probation_bytes = 0

    def _record_ghost_locked(self, key: tuple[Any, ...]) -> None:
        self._ghost[key] = None
        self._ghost.move_to_end(key)
        while len(self._ghost) > self._max_ghost:
            self._ghost.popitem(last=False)

    def _admit_protected_locked(self, key: tuple[Any, ...], blocks: tuple[str, ...], size: int) -> None:
        self._protected[key] = (blocks, size)
        self._protected.move_to_end(key)
        self._protected_bytes += size
        while (
            len(self._protected) > self._max_protected
            or self._protected_bytes > self._max_protected_bytes
        ):
            demoted_key, (demoted_blocks, demoted_size) = self._protected.popitem(last=False)
            self._protected_bytes -= demoted_size
            # Demote protected LRU into probation so a warmed working set fills all slots.
            self._probation[demoted_key] = (demoted_blocks, demoted_size)
            self._probation.move_to_end(demoted_key, last=False)
            self._probation_bytes += demoted_size
        self._evict_locked()

    def get(self, key: tuple[Any, ...]) -> tuple[str, ...] | None:
        with self._lock:
            hit = self._protected.get(key)
            if hit is not None:
                self._protected.move_to_end(key)
                return hit[0]
            hit = self._probation.pop(key, None)
            if hit is not None:
                blocks, size = hit
                self._probation_bytes -= size
                self._admit_protected_locked(key, blocks, size)
                return blocks
            return None

    def put(self, key: tuple[Any, ...], blocks: tuple[str, ...]) -> None:
        size = sum(len(b.encode("utf-8", errors="ignore")) for b in blocks) + 64
        if size > self._max_entry_bytes or self._max_entries <= 0:
            return
        with self._lock:
            if key in self._protected:
                _, old_size = self._protected[key]
                self._protected[key] = (blocks, size)
                self._protected.move_to_end(key)
                self._protected_bytes += size - old_size
                self._evict_locked()
                return
            if key in self._probation:
                _, old_size = self._probation.pop(key)
                self._probation_bytes -= old_size
            if key in self._ghost:
                self._ghost.pop(key, None)
                # Returning key was seen recently: promote into protected, aging out stale protected LRU.
                self._evict_locked(reserve_entries=1, reserve_bytes=size, prefer_protected=True)
                self._admit_protected_locked(key, blocks, size)
                self._evict_locked()
                return
            self._evict_locked(reserve_entries=1, reserve_bytes=size, prefer_protected=False)
            self._probation[key] = (blocks, size)
            self._probation_bytes += size

    def _evict_locked(
        self,
        *,
        reserve_entries: int = 0,
        reserve_bytes: int = 0,
        prefer_protected: bool = False,
    ) -> None:
        while (
            len(self._protected) + len(self._probation) + reserve_entries > self._max_entries
            or self._protected_bytes + self._probation_bytes + reserve_bytes > self._max_bytes
        ):
            if prefer_protected and self._protected:
                evicted_key, (_, evicted_size) = self._protected.popitem(last=False)
                self._protected_bytes -= evicted_size
                self._record_ghost_locked(evicted_key)
            elif self._probation:
                evicted_key, (_, evicted_size) = self._probation.popitem(last=True)
                self._probation_bytes -= evicted_size
                self._record_ghost_locked(evicted_key)
            elif self._protected:
                evicted_key, (_, evicted_size) = self._protected.popitem(last=False)
                self._protected_bytes -= evicted_size
                self._record_ghost_locked(evicted_key)
            else:
                break


_FIND_PROJECTION_CACHE = _ScanResistantProjectionCache()


def _parse_json_dict(raw: Any) -> dict[str, Any]:
    if not raw or not isinstance(raw, str):
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _utf16_len(text: str) -> int:
    return len(text.encode("utf-16-le", errors="surrogatepass")) // 2


def _strip_result_footer_with_edits(
    text: str,
    *,
    author: str | None,
    msg_type: str | None,
    content: Mapping[str, Any],
) -> tuple[str, list[tuple[int, int, int]]]:
    """Mirror ``resultFooterParts`` in ``ui/src/lib/resultFooter.ts`` with UTF-16 ``TextEdit``s."""
    if author != "agent" or msg_type not in ("result", "error"):
        return text, []
    structured = content.get("result_footer")
    if isinstance(structured, str) and structured.strip():
        suffix = f"\n\n{structured.strip()}"
        if text.endswith(suffix):
            body = text[: -len(suffix)]
            return body, [(_utf16_len(body), _utf16_len(text), 0)]
        return text, []
    if _LEGACY_RESULT_FOOTER_RE.fullmatch(text):
        return "", [(0, _utf16_len(text), 0)]
    split_at = text.rfind("\n\n")
    if split_at >= 0 and _LEGACY_RESULT_FOOTER_RE.fullmatch(text[split_at + 2 :]):
        body = text[:split_at]
        return body, [(_utf16_len(body), _utf16_len(text), 0)]
    return text, []


def _inline_alt_text(tokens: Optional[Iterable[Any]]) -> str:
    """Collect plain visible alt text from an image token's children."""
    if not tokens:
        return ""
    parts: list[str] = []
    for tok in tokens:
        t = tok.type
        if t in ("text", "code_inline"):
            parts.append(tok.content)
        elif t in ("softbreak", "hardbreak"):
            parts.append("\n")
        elif t == "image":
            parts.append(_inline_alt_text(tok.children) or tok.content)
    return "".join(parts)


def _utf16_unit_to_py_index(text: str) -> list[int]:
    """Map UTF-16 code-unit offsets (0..len_utf16) to Python string indices."""
    mapping: list[int] = []
    for py_idx, ch in enumerate(text):
        units = 2 if ord(ch) > 0xFFFF else 1
        for _ in range(units):
            mapping.append(py_idx)
    mapping.append(len(text))
    return mapping


def _py_index_to_utf16_unit(text: str) -> list[int]:
    """Map Python string indices (0..len(text)) to UTF-16 code-unit offsets."""
    mapping: list[int] = []
    u16 = 0
    for ch in text:
        mapping.append(u16)
        u16 += 2 if ord(ch) > 0xFFFF else 1
    mapping.append(u16)
    return mapping


def _bind_citations_for_find(
    raw_citations: Any,
    raw_text: str,
) -> tuple[list[tuple[int, int]], set[tuple[str, str]]] | None:
    """Mirror ``bindCitations`` in ``ui/src/lib/citations.ts`` as a unit.

    Rejects mixed provenance+legacy sidecars, mismatched ``body_sha256``,
    out-of-range spans, or overlapping spans as a unit (returning ``None``).
    """
    if not isinstance(raw_citations, list) or not raw_citations:
        return None

    usable: list[Mapping[str, Any]] = []
    for entry in raw_citations:
        if not isinstance(entry, Mapping):
            continue
        url = entry.get("url")
        label = entry.get("label")
        index = entry.get("index")
        if (
            not isinstance(url, str)
            or not isinstance(label, str)
            or isinstance(index, bool)
            or not isinstance(index, (int, float))
            or not _HTTP_URL_RE.match(url)
        ):
            continue
        usable.append(entry)

    if not usable:
        return None

    # Mirror JS `row.spans !== undefined || row.body_sha256 !== undefined`: explicit
    # `spans: null` or `body_sha256: null` claims provenance and must fail validation, not
    # fall back to legacy pair matching.
    provenance = [e for e in usable if "spans" in e or "body_sha256" in e]
    if not provenance:
        return [], {(str(e["url"]), str(e["label"])) for e in usable}
    if len(provenance) != len(usable):
        # Mixed bound and legacy entries in one sidecar -> reject as a unit.
        return None

    digest = hashlib.sha256(raw_text.encode("utf-16-le", errors="surrogatepass")).hexdigest()
    u16_limit = _utf16_len(raw_text)
    claimed: list[tuple[int, int]] = []
    for entry in provenance:
        if entry.get("body_sha256") != digest:
            return None
        raw_spans = entry.get("spans")
        if not isinstance(raw_spans, list) or not raw_spans:
            return None
        for span in raw_spans:
            if (
                not isinstance(span, (list, tuple))
                or len(span) != 2
                or isinstance(span[0], bool)
                or isinstance(span[1], bool)
                or not isinstance(span[0], int)
                or not isinstance(span[1], int)
                or span[0] < 0
                or span[1] <= span[0]
                or span[1] > u16_limit
            ):
                return None
            claimed.append((span[0], span[1]))

    claimed.sort()
    for i in range(1, len(claimed)):
        if claimed[i][0] < claimed[i - 1][1]:
            return None
    return claimed, set()


def _remap_citation_spans(
    spans: list[tuple[int, int]],
    edits: list[tuple[int, int, int]],
) -> list[tuple[int, int]]:
    """Mirror ``remapCitations`` in ``ui/src/lib/citations.ts``."""
    if not spans or not edits:
        return spans
    ordered = sorted(edits, key=lambda e: e[0])
    moved: list[tuple[int, int]] = []
    for start, end in spans:
        shift = 0
        invalidated = False
        for e_start, e_end, e_inserted in ordered:
            if e_end <= start:
                shift += e_inserted - (e_end - e_start)
                continue
            if e_start >= end:
                break
            invalidated = True
            break
        if not invalidated:
            moved.append((start + shift, end + shift))
    return moved


def _linkify_secret_requests_with_edits(text: str) -> tuple[str, list[tuple[int, int, int]]]:
    """Mirror ``linkifySecretRequests`` in ``ui/src/lib/chatFind.ts`` with UTF-16 ``TextEdit``s."""
    if "$<" not in text:
        return text, []
    u16_of = _py_index_to_utf16_unit(text)
    edits: list[tuple[int, int, int]] = []
    out: list[str] = []

    def _rewrite_segment(seg_start: int, seg_end: int) -> None:
        pos = seg_start
        for raw_line in text[seg_start:seg_end].splitlines(keepends=True):
            line_no_nl = raw_line.rstrip("\r\n")
            if _INDENTED_CODE_LINE_RE.match(line_no_nl):
                out.append(raw_line)
            else:
                last = 0
                for m in _SECRET_REQUEST_RE.finditer(raw_line):
                    out.append(raw_line[last : m.start()])
                    card = f"[{m.group(1)}](avibe-secret:{m.group(1)})"
                    out.append(card)
                    edits.append((u16_of[pos + m.start()], u16_of[pos + m.end()], _utf16_len(card)))
                    last = m.end()
                out.append(raw_line[last:])
            pos += len(raw_line)

    cursor = 0
    for code_match in _MARKDOWN_CODE_SPAN_RE.finditer(text):
        _rewrite_segment(cursor, code_match.start())
        out.append(code_match.group(0))
        cursor = code_match.end()
    _rewrite_segment(cursor, len(text))
    return "".join(out), edits


def _normalize_agent_key(name: str) -> str:
    return _NON_AGENT_KEY_RE.sub("-", name.strip().lower()).strip("-_")


def _rewrite_mentions_for_find(
    text: str,
    *,
    references: list[Mapping[str, Any]],
    agent_mentions: bool,
) -> tuple[str, list[tuple[int, int, int]]]:
    """Mirror ``linkifyMentions`` in ``ui/src/lib/mentions.ts`` with UTF-16 ``TextEdit``s."""
    from core.mention_resolution import (
        _AGENT_MENTION_RE,
        _BRACKETED_MENTION_RE,
        _LIST_ITEM_LINE_RE,
        _MARKER_LINK_DEST_RE,
        _SKIP_SEGMENT_RE,
    )

    resolved_bots = {str(r.get("handle")) for r in references if r.get("kind") == "bot" and r.get("handle")}
    resolved_agents: set[str] = set()
    for r in references:
        if r.get("kind") == "agent" and isinstance(r.get("name"), str) and r["name"]:
            resolved_agents.add(r["name"])
            norm = _normalize_agent_key(r["name"])
            if norm:
                resolved_agents.add(norm)
    resolved_sessions = {
        str(r.get("session_id"))
        for r in references
        if r.get("kind") == "session" and r.get("session_id") and r.get("openable") is not False
    }

    def _is_resolved(trigger: str, inner: str) -> bool:
        if trigger == "#":
            return inner.strip() in resolved_sessions
        if inner.startswith("bot:"):
            return inner[4:].strip() in resolved_bots
        if inner.startswith("agent:"):
            raw_name = inner[6:].strip()
            return raw_name in resolved_agents or _normalize_agent_key(raw_name) in resolved_agents
        return False

    u16_of = _py_index_to_utf16_unit(text)
    edits: list[tuple[int, int, int]] = []
    out: list[str] = []

    def _rewrite_prose(seg_start: int, seg_end: int) -> None:
        pos = seg_start
        in_list = False
        for raw_line in text[seg_start:seg_end].splitlines(keepends=True):
            line_no_nl = raw_line.rstrip("\r\n")
            if not line_no_nl.strip():
                in_list = False
                out.append(raw_line)
                pos += len(raw_line)
                continue
            if _LIST_ITEM_LINE_RE.match(line_no_nl):
                in_list = True
            elif _INDENTED_CODE_LINE_RE.match(line_no_nl) and not in_list:
                out.append(raw_line)
                pos += len(raw_line)
                continue

            pattern = _AGENT_MENTION_RE if agent_mentions else _BRACKETED_MENTION_RE
            last = 0
            for m in pattern.finditer(raw_line):
                out.append(raw_line[last : m.start()])
                if agent_mentions:
                    bare_ses = m.group("bare_session")
                    if bare_ses:
                        repl = "[](avibe-mention:resolved)" if bare_ses in resolved_sessions else m.group(0)
                    else:
                        trigger = m.group("trigger")
                        inner = m.group("inner")
                        if _is_resolved(trigger, inner):
                            repl = "[](avibe-mention:resolved)"
                        else:
                            repl = f"{trigger}\\<{inner}>"
                else:
                    repl = "[](avibe-mention:resolved)"
                out.append(repl)
                if repl != m.group(0):
                    edits.append((u16_of[pos + m.start()], u16_of[pos + m.end()], _utf16_len(repl)))
                last = m.end()
            out.append(raw_line[last:])
            pos += len(raw_line)

    def _escape_markers_outside_inline_code(label: str) -> str:
        parts_lbl: list[str] = []
        pos_lbl = 0
        for cm in _INLINE_CODE_SPAN_RE.finditer(label):
            parts_lbl.append(
                _BRACKETED_MENTION_RE.sub(
                    lambda m: f"{m.group('trigger')}\\<{m.group('inner')}>",
                    label[pos_lbl : cm.start()],
                )
            )
            parts_lbl.append(cm.group(0))
            pos_lbl = cm.end()
        parts_lbl.append(
            _BRACKETED_MENTION_RE.sub(
                lambda m: f"{m.group('trigger')}\\<{m.group('inner')}>",
                label[pos_lbl:],
            )
        )
        return "".join(parts_lbl)

    cursor = 0
    for match in _SKIP_SEGMENT_RE.finditer(text):
        _rewrite_prose(cursor, match.start())
        md_label = match.group("md_label")
        md_dest = match.group("md_dest")
        is_image = match.start() > 0 and text[match.start() - 1] == "!"
        if agent_mentions and md_dest and not is_image:
            marker_dest = _MARKER_LINK_DEST_RE.match(md_dest)
            if marker_dest:
                trigger = marker_dest.group("trigger")
                inner = marker_dest.group("inner")
                if _is_resolved(trigger, inner):
                    repl = "[](avibe-mention:resolved)"
                    out.append(repl)
                    edits.append((u16_of[match.start()], u16_of[match.end()], _utf16_len(repl)))
                    cursor = match.end()
                    continue
            # Ordinary Markdown link in an agent reply: escape `<...>` markers outside inline code
            # in the label so CommonMark does not drop `<ses...>` as raw inline HTML.
            if md_label and ("@<" in md_label or "#<" in md_label):
                escaped_label = _escape_markers_outside_inline_code(md_label)
                repl = escaped_label + md_dest
                out.append(repl)
                if repl != match.group(0):
                    edits.append((u16_of[match.start()], u16_of[match.end()], _utf16_len(repl)))
                cursor = match.end()
                continue
        out.append(match.group(0))
        cursor = match.end()
    _rewrite_prose(cursor, len(text))
    return "".join(out), edits


def _mark_bound_citation_links(
    text: str,
    bound_spans: list[tuple[int, int]],
    sentinel_url: str,
) -> str:
    """Replace each validated bound citation link's destination with an unforgeable per-call
    sentinel URL without deleting surrounding Markdown syntax (e.g. ``*[Source](url)*`` stays
    emphasized with empty link content rather than leaving stray ``**``)."""
    if not bound_spans:
        return text
    u16_map = _utf16_unit_to_py_index(text)
    max_u16 = len(u16_map) - 1
    out: list[str] = []
    cursor = 0
    for u_start, u_end in sorted(bound_spans):
        if u_start < 0 or u_end > max_u16 or u_end <= u_start:
            continue
        p_start, p_end = u16_map[u_start], u16_map[u_end]
        if p_start < cursor or p_end <= p_start:
            continue
        span_text = text[p_start:p_end]
        split_idx = span_text.rfind("](")
        if span_text.startswith("[") and span_text.endswith(")") and split_idx > 0:
            out.append(text[cursor:p_start])
            out.append(f"{span_text[: split_idx + 1]}({sentinel_url})")
            cursor = p_end
    out.append(text[cursor:])
    return "".join(out)


def _prepare_markdown_for_find(
    raw_text: str,
    body: str,
    footer_edits: list[tuple[int, int, int]],
    *,
    is_agent_authored: bool,
    is_harness: bool,
    content: Mapping[str, Any],
) -> tuple[str, set[tuple[str, str]], str | None]:
    """Mirror ``Markdown.tsx`` pre-parse rewrites (citations, secret cards, mention chips)."""
    bound_spans: list[tuple[int, int]] = []
    legacy_citation_pairs: set[tuple[str, str]] = set()
    if is_agent_authored:
        bound = _bind_citations_for_find(content.get("citations"), raw_text)
        if bound is not None:
            bound_spans, legacy_citation_pairs = bound
            bound_spans = _remap_citation_spans(bound_spans, footer_edits)

    text = body
    if is_agent_authored and "$<" in text:
        text, secret_edits = _linkify_secret_requests_with_edits(text)
        bound_spans = _remap_citation_spans(bound_spans, secret_edits)

    raw_refs = content.get("references")
    refs = [r for r in raw_refs if isinstance(r, Mapping)] if isinstance(raw_refs, list) else []
    agent_mentions = is_agent_authored or is_harness
    if (agent_mentions or refs) and ("@" in text or "#" in text):
        text, mention_edits = _rewrite_mentions_for_find(
            text, references=refs, agent_mentions=agent_mentions
        )
        bound_spans = _remap_citation_spans(bound_spans, mention_edits)

    citation_sentinel: str | None = None
    if bound_spans:
        citation_sentinel = f"avibe-citation-internal:{secrets.token_hex(12)}"
        text = _mark_bound_citation_links(text, bound_spans, citation_sentinel)

    return text, legacy_citation_pairs, citation_sentinel


def _render_inline_tokens(
    tokens: Optional[Iterable[Any]],
    *,
    citation_pairs: set[tuple[str, str]] | None = None,
    citation_sentinel: str | None = None,
    strip_task_checkbox: bool = False,
) -> str:
    """Project an inline token stream into the exact visible text drawn by Markdown."""
    if not tokens:
        return ""
    token_list = list(tokens)
    parts: list[str] = []
    skip_link_depth = 0
    idx = 0
    while idx < len(token_list):
        tok = token_list[idx]
        t = tok.type
        if t == "link_open":
            href = str(tok.attrGet("href") or "")
            is_internal_citation = citation_sentinel is not None and href == citation_sentinel
            if skip_link_depth > 0 or is_internal_citation or href.startswith(("avibe-mention:", "avibe-secret:")):
                skip_link_depth += 1
                idx += 1
                continue
            if citation_pairs:
                depth = 1
                inner_parts: list[str] = []
                scan = idx + 1
                while scan < len(token_list) and depth > 0:
                    st = token_list[scan]
                    if st.type == "link_open":
                        depth += 1
                    elif st.type == "link_close":
                        depth -= 1
                    elif st.type in ("text", "code_inline"):
                        inner_parts.append(st.content)
                    scan += 1
                if (href, "".join(inner_parts)) in citation_pairs:
                    idx = scan
                    continue
            idx += 1
            continue
        if t == "link_close":
            if skip_link_depth > 0:
                skip_link_depth -= 1
            idx += 1
            continue
        if skip_link_depth > 0:
            idx += 1
            continue
        if t == "text":
            content_str = tok.content
            if strip_task_checkbox and idx == 0:
                content_str = _TASK_LIST_PREFIX_RE.sub("", content_str, count=1)
            parts.append(content_str)
        elif t in ("code_inline", "html_inline"):
            parts.append(tok.content)
        elif t in ("softbreak", "hardbreak"):
            parts.append("\n")
        elif t == "image":
            src = str(tok.attrGet("src") or "")
            if not src or _MEDIA_PROXY_URL_RE.match(src):
                idx += 1
                continue
            alt = _inline_alt_text(tok.children)
            parts.append(f"🖼 {alt or src}")
        idx += 1
    return "".join(parts)


def _markdown_visible_blocks(
    text: str,
    *,
    citation_pairs: set[tuple[str, str]] | None = None,
    citation_sentinel: str | None = None,
) -> list[str]:
    """Project Markdown source into rendered leaf text blocks matching ``rehypeFindHighlights``."""
    blocks: list[str] = []
    # Track whether the very first direct child block of a `list_item_open` is a `paragraph_open`
    # so `- # [x] Heading` keeps `[x] Heading` while `- [x] Task` strips the checkbox marker.
    expect_task_para = False
    in_task_para = False

    for tok in _FIND_MARKDOWN.parse(text):
        if tok.type == "list_item_open":
            expect_task_para = True
            in_task_para = False
        elif tok.type == "paragraph_open" and expect_task_para:
            expect_task_para = False
            in_task_para = True
        elif tok.type == "inline":
            strip_checkbox = bool(in_task_para and _TASK_LIST_PREFIX_RE.match(tok.content or ""))
            in_task_para = False
            expect_task_para = False
            rendered = _render_inline_tokens(
                tok.children,
                citation_pairs=citation_pairs,
                citation_sentinel=citation_sentinel,
                strip_task_checkbox=strip_checkbox,
            )
            if rendered:
                blocks.append(rendered)
        elif tok.type in ("fence", "code_block", "html_block"):
            expect_task_para = False
            in_task_para = False
            content_val = tok.content.rstrip("\n") if tok.type == "html_block" else tok.content
            if content_val:
                blocks.append(content_val)
        else:
            expect_task_para = False
            if tok.type in ("paragraph_close", "list_item_close"):
                in_task_para = False

    return blocks


def _is_valid_health_request(value: Any) -> bool:
    """Mirror ``readHealthRequest`` in ``ui/src/lib/healthRequests.ts``."""
    if not isinstance(value, Mapping):
        return False
    req_id = value.get("id")
    if not isinstance(req_id, str) or not _HEALTH_REQUEST_ID_RE.fullmatch(req_id):
        return False
    operation = value.get("operation")
    if not isinstance(operation, str) or operation not in _HEALTH_REQUEST_OPERATIONS:
        return False
    state = value.get("state")
    if not isinstance(state, str) or state not in _HEALTH_REQUEST_STATES:
        return False
    if not isinstance(value.get("requires_user"), bool):
        return False
    if not isinstance(value.get("created_at"), str) or not isinstance(value.get("expires_at"), str):
        return False
    metrics = value.get("metrics")
    if not isinstance(metrics, list) or not all(isinstance(item, str) for item in metrics):
        return False
    error = value.get("error")
    if error is not None and (not isinstance(error, Mapping) or not isinstance(error.get("code"), str)):
        return False
    return True


def _chat_row_kind(row: Mapping[str, Any], metadata: Mapping[str, Any]) -> str:
    """Mirror ``chatRowKind`` in ``ui/src/lib/chatRowKind.ts`` family precedence."""
    msg_type = str(row.get("type") or "")
    if msg_type == "annotation":
        return "annotation"
    spec = spec_for(msg_type)
    render = spec["render"]
    is_boundary = render == "agent" and (
        activity_role_for(msg_type, metadata) == "boundary"
        or is_detached_completion(msg_type, metadata)
    )
    if is_boundary or render == "muted":
        return "boundary"
    if render == "status":
        event = metadata.get("event")
        if isinstance(event, str) and event in spec["agentRenderWhenEvents"]:
            return "agentNotice"
        return "notify"
    author = row.get("author")
    if author == "agent":
        return "agent"
    if author == "system":
        return "system"
    if row.get("source") == HARNESS_TYPE:
        return "harness"
    return "user"


def _row_needs_live_mention_enrichment(
    raw_text: str,
    *,
    row_kind: str,
    author: str | None,
    content: Mapping[str, Any],
) -> bool:
    """True only when ``enrich_message_rows_in_conn`` would actually inspect this row
    (real Session/Bot/Agent mention candidates or a user row carrying stored references)."""
    if row_kind == "notify" or not raw_text:
        return False
    if author in ("agent", "harness"):
        if "@" not in raw_text and "#" not in raw_text:
            return False
        from core.mention_resolution import extract_mention_candidates

        sids, handles, agent_names = extract_mention_candidates(raw_text, include_bare_sessions=True)
        return bool(sids or handles or agent_names)
    refs = content.get("references")
    return isinstance(refs, list) and len(refs) > 0


def _compute_visible_transcript_blocks(
    row: Mapping[str, Any],
    *,
    content: Mapping[str, Any],
    metadata: Mapping[str, Any],
    row_kind: str,
    include_harness: bool,
) -> tuple[str, ...]:
    if not include_harness and row_kind == "harness":
        return ()
    if (
        row_kind == "notify"
        and row.get("author") == HARNESS_TYPE
        and _is_valid_health_request(metadata.get("mobile_request"))
    ):
        return ()
    fallback_text = content.get("text") if isinstance(content.get("text"), str) else ""
    raw_text = row.get("content_text") or fallback_text or ""
    if not raw_text:
        return ()
    body, footer_edits = _strip_result_footer_with_edits(
        raw_text,
        author=row.get("author"),
        msg_type=row.get("type"),
        content=content,
    )
    if not body:
        return ()
    if row_kind == "notify":
        return (body,)
    is_agent_authored = (
        spec_for(str(row.get("type") or ""))["render"] != "status"
        and row.get("author") == "agent"
    )
    prepared, legacy_citation_pairs, citation_sentinel = _prepare_markdown_for_find(
        raw_text,
        body,
        footer_edits,
        is_agent_authored=is_agent_authored,
        is_harness=row_kind == "harness",
        content=content,
    )
    return tuple(
        _markdown_visible_blocks(
            prepared,
            citation_pairs=legacy_citation_pairs,
            citation_sentinel=citation_sentinel,
        )
    )


def _visible_transcript_blocks(
    row: Mapping[str, Any],
    *,
    include_harness: bool = True,
) -> list[str]:
    content = _parse_json_dict(row.get("content_json"))
    metadata = _parse_json_dict(row.get("metadata_json"))
    row_kind = _chat_row_kind(row, metadata)
    return list(
        _compute_visible_transcript_blocks(
            row,
            content=content,
            metadata=metadata,
            row_kind=row_kind,
            include_harness=include_harness,
        )
    )


def _compact_projection_cache_key(row: Mapping[str, Any], *, include_harness: bool) -> tuple[Any, ...]:
    """Build a compact fixed-size digest key without retaining raw row/JSON blobs in memory."""
    h = hashlib.sha256()
    for field in ("author", "source", "type", "content_text", "content_json", "metadata_json"):
        val = row.get(field)
        h.update(b"\x00")
        if val is not None:
            h.update(str(val).encode("utf-8", errors="surrogatepass"))
    return (row.get("id"), row.get("updated_at"), include_harness, h.digest())


def _cached_static_projection(
    row: Mapping[str, Any],
    *,
    include_harness: bool,
) -> tuple[str, ...] | None:
    """Return cached visible blocks for a row that does not depend on caller-scoped mentions."""
    cache_key = _compact_projection_cache_key(row, include_harness=include_harness)
    cached = _FIND_PROJECTION_CACHE.get(cache_key)
    if cached is not None:
        return cached

    content = _parse_json_dict(row.get("content_json"))
    metadata = _parse_json_dict(row.get("metadata_json"))
    row_kind = _chat_row_kind(row, metadata)
    fallback_text = content.get("text") if isinstance(content.get("text"), str) else ""
    raw_text = row.get("content_text") or fallback_text or ""
    if _row_needs_live_mention_enrichment(
        raw_text,
        row_kind=row_kind,
        author=row.get("author"),
        content=content,
    ):
        # Caller-scoped mention enrichment depends on authorization_context and live
        # Session/Bot state, so never place it in the shared cache.
        return None

    blocks = _compute_visible_transcript_blocks(
        row,
        content=content,
        metadata=metadata,
        row_kind=row_kind,
        include_harness=include_harness,
    )
    _FIND_PROJECTION_CACHE.put(cache_key, blocks)
    return blocks


def find_in_session(
    conn: Connection,
    *,
    session_id: str,
    query: str,
    types: Optional[Iterable[str]] = None,
    include_harness: bool = True,
    authorization_context: AuthorizationContext | None = None,
) -> dict[str, Any]:
    """Find case-insensitive substring occurrences within one session's rendered transcript.

    Streams fixed-size batches of ``session_id`` via ``ix_messages_session_transcript_id`` over
    :data:`TRANSCRIPT_TYPES` (excluding hidden ``assistant`` / ``tool_call`` /
    ``agent_initiated`` rows), ordered chronologically by
    ``(coalesce(delivered_at, created_at), id)`` to match :func:`list_session_messages`.
    """
    raw_query = query or ""
    if not raw_query.strip():
        return {"matches": [], "total": 0}

    type_list = list(types if types is not None else TRANSCRIPT_TYPES)
    if not type_list:
        return {"matches": [], "total": 0}

    order_value = transcript_order_value()
    stmt = (
        select(
            messages.c.id,
            messages.c.updated_at,
            messages.c.author,
            messages.c.source,
            messages.c.type,
            messages.c.content_text,
            messages.c.content_json,
            messages.c.metadata_json,
        )
        .where(messages.c.session_id == session_id)
        .where(messages.c.type.in_(type_list))
        .order_by(order_value.asc(), messages.c.id.asc())
    )

    needle = raw_query.lower()
    matched: list[dict[str, Any]] = []
    total = 0

    result = conn.execute(stmt).mappings()
    try:
        while True:
            batch = result.fetchmany(_FIND_BATCH_SIZE)
            if not batch:
                break

            projections: list[tuple[str, ...] | None] = []
            mention_indices: list[int] = []
            mention_payloads: list[dict[str, Any]] = []
            mention_meta: list[tuple[dict[str, Any], str]] = []

            for idx, row in enumerate(batch):
                cached = _cached_static_projection(row, include_harness=include_harness)
                projections.append(cached)
                if cached is None:
                    content = _parse_json_dict(row.get("content_json"))
                    metadata = _parse_json_dict(row.get("metadata_json"))
                    row_kind = _chat_row_kind(row, metadata)
                    fallback_text = content.get("text") if isinstance(content.get("text"), str) else ""
                    mention_indices.append(idx)
                    mention_payloads.append(
                        {
                            "id": row["id"],
                            "author": row.get("author"),
                            "source": row.get("source"),
                            "type": row.get("type"),
                            "text": row.get("content_text") or fallback_text or "",
                            "content": content,
                            "metadata": metadata,
                        }
                    )
                    mention_meta.append((metadata, row_kind))

            if mention_payloads:
                from core.mention_resolution import enrich_message_rows_in_conn

                enrich_message_rows_in_conn(
                    conn,
                    mention_payloads,
                    authorization_context=authorization_context,
                )
                for pos, row_idx in enumerate(mention_indices):
                    payload = mention_payloads[pos]
                    metadata, row_kind = mention_meta[pos]
                    projections[row_idx] = _compute_visible_transcript_blocks(
                        batch[row_idx],
                        content=payload["content"],
                        metadata=metadata,
                        row_kind=row_kind,
                        include_harness=include_harness,
                    )

            for row, blocks in zip(batch, projections):
                if not blocks:
                    continue
                count = sum(block.lower().count(needle) for block in blocks)
                if count <= 0:
                    continue
                matched.append({"message_id": row["id"], "count": count})
                total += count
    finally:
        result.close()

    return {"matches": matched, "total": total}


def _message_write_metadata(
    metadata: dict[str, Any] | None,
    *,
    session_id: str | None,
    author: str,
    message_type: str,
) -> dict[str, Any]:
    row_metadata = dict(metadata or {})
    if (
        session_id == WORKSPACE_NOTICE_SESSION_ID
        and author == "agent"
        and message_type == NOTIFY_TYPE
    ):
        row_metadata[WORKSPACE_NOTICE_UNREAD_METADATA_KEY] = True
    return row_metadata


def append(
    conn: Connection,
    *,
    scope_id: Optional[str],
    session_id: Optional[str],
    platform: str,
    author: str,
    message_type: Optional[str] = None,
    text: Optional[str] = None,
    content: Optional[dict[str, Any]] = None,
    metadata: Optional[dict[str, Any]] = None,
    author_id: Optional[str] = None,
    author_name: Optional[str] = None,
    source: Optional[str] = None,
    native_message_id: Optional[str] = None,
    parent_native_message_id: Optional[str] = None,
    delivered_at: Optional[str] = None,
    read_at: Optional[str] = None,
    include_local_error_detail: bool = False,
) -> dict[str, Any]:
    """Insert a new message row and return its payload.

    ``content`` is the rich blob (text + attachments + tool_calls); if
    ``text`` is omitted we project ``content['text']`` into
    ``content_text`` so plain-text search keeps working.
    """

    body: dict[str, Any] = {}
    if content:
        body.update(content)
    if text is not None:
        body.setdefault("text", text)
    plain = text if text is not None else body.get("text") or None

    # Default the type from the author so legacy callers that only set ``author``
    # (e.g. show-page transcript annotations) stay correctly typed — a human row
    # must be ``user`` (not ``assistant``), or the user+result transcript filter
    # would drop it. Typed callers (inbox/IM mirror) pass message_type explicitly.
    resolved_type = message_type or ("user" if author == "user" else "assistant")
    if source == HARNESS_TYPE and author == "user" and resolved_type == "user":
        author = HARNESS_TYPE
        resolved_type = HARNESS_TYPE

    row_metadata = _message_write_metadata(
        metadata, session_id=session_id, author=author, message_type=resolved_type
    )
    now = canonical_message_timestamp(_utc_now_iso())
    assert now is not None
    payload = {
        "id": _new_message_id(),
        "scope_id": scope_id,
        "session_id": session_id,
        "platform": platform,
        "author": author,
        "type": resolved_type,
        "author_id": author_id,
        "author_name": author_name,
        "source": source,
        "native_message_id": native_message_id,
        "parent_native_message_id": parent_native_message_id,
        "content_text": plain,
        "content_json": json.dumps(body),
        "metadata_json": json.dumps(row_metadata),
        "created_at": now,
        "updated_at": now,
        "delivered_at": canonical_message_timestamp(delivered_at),
        "read_at": read_at,
    }
    conn.execute(messages.insert().values(**payload))
    # The live ``message.new`` is this payload: a workspace failure notice names its
    # Session (``failure_source``) here, as a later transcript read does.
    workspace_notice = session_id == WORKSPACE_NOTICE_SESSION_ID and resolved_type == NOTIFY_TYPE
    return _row_to_payload(
        payload,
        include_local_error_detail=include_local_error_detail,
        conn=conn if workspace_notice else None,
    )


def get_message(
    conn: Connection,
    message_id: str,
    *,
    session_id: Optional[str] = None,
    include_local_error_detail: bool = False,
) -> Optional[dict[str, Any]]:
    """Load one message by id, optionally requiring its owning session."""

    query = select(messages).where(messages.c.id == message_id)
    if session_id is not None:
        query = query.where(messages.c.session_id == session_id)
    row = conn.execute(query).mappings().first()
    if not row:
        return None
    # The ``message.new`` publisher loads the live row through here, so the
    # sender resolved on delivery is the one the following reload shows.
    return attach_sender_labels(
        conn, [_row_to_payload(dict(row), conn=conn, include_local_error_detail=include_local_error_detail)]
    )[0]


def native_message_exists(
    conn: Connection,
    *,
    platform: str,
    scope_id: str | None,
    native_message_id: str,
) -> bool:
    """True when a conversation-scoped native message has been recorded."""
    return (
        get_native_message(
            conn,
            platform=platform,
            scope_id=scope_id,
            native_message_id=native_message_id,
        )
        is not None
    )


def get_native_message(
    conn: Connection,
    *,
    platform: str,
    scope_id: str | None,
    native_message_id: str,
    include_local_error_detail: bool = False,
) -> Optional[dict[str, Any]]:
    """Load one accepted Message by its conversation-scoped native identity."""

    platform = str(platform or "").strip()
    native_message_id = str(native_message_id or "").strip()
    if not platform or not native_message_id:
        return None
    scope_predicate = (
        messages.c.scope_id == scope_id
        if scope_id is not None
        else messages.c.scope_id.is_(None)
    )
    row = conn.execute(
        select(messages)
        .where(messages.c.platform == platform)
        .where(scope_predicate)
        .where(messages.c.native_message_id == native_message_id)
        .limit(1)
    ).mappings().first()
    return _row_to_payload(dict(row), include_local_error_detail=include_local_error_detail) if row else None


def promote_suppressed_native_message(
    conn: Connection,
    *,
    platform: str,
    scope_id: str | None,
    session_id: str | None,
    native_message_id: str,
    message_type: str,
    text: str,
    content: Optional[dict[str, Any]] = None,
    metadata: Optional[dict[str, Any]] = None,
    include_local_error_detail: bool = False,
) -> Optional[dict[str, Any]]:
    """Turn local-only history into a receipt after outward delivery succeeds.

    ``suppress_delivery`` deliberately persists the transcript before there is an
    outward receipt. A later visible replay keeps the same native identity, so its
    post-send persistence hits the unique constraint. This guarded update is that
    replay's commit point: it removes the suppression marker only after the caller
    has delivered, rebinds the row to that visible target Session, refreshes the
    accepted body, and returns the now-valid receipt.
    """

    platform = str(platform or "").strip()
    native_message_id = str(native_message_id or "").strip()
    if not platform or not native_message_id:
        return None
    body: dict[str, Any] = {}
    if content:
        body.update(content)
    body.setdefault("text", text)
    now = canonical_message_timestamp(_utc_now_iso())
    assert now is not None
    scope_predicate = (
        messages.c.scope_id == scope_id
        if scope_id is not None
        else messages.c.scope_id.is_(None)
    )
    promoted = conn.execute(
        update(messages)
        .where(messages.c.platform == platform)
        .where(scope_predicate)
        .where(messages.c.native_message_id == native_message_id)
        .where(func.json_valid(messages.c.metadata_json) == 1)
        .where(func.json_extract(messages.c.metadata_json, "$.delivery_suppressed") == 1)
        .values(
            session_id=session_id,
            type=message_type,
            content_text=text,
            content_json=json.dumps(body),
            metadata_json=json.dumps(
                _message_write_metadata(
                    metadata, session_id=session_id, author="agent", message_type=message_type
                )
            ),
            delivered_at=now,
            updated_at=now,
        )
    )
    if not promoted.rowcount:
        return None
    return get_native_message(
        conn,
        platform=platform,
        scope_id=scope_id,
        native_message_id=native_message_id,
        include_local_error_detail=include_local_error_detail,
    )


def get_quick_reply_chosen(conn: Connection, session_id: str, message_id: str) -> Optional[str]:
    """The label already chosen for *message_id*'s quick-reply group, or None.

    The chosen answer is recorded on the AGENT message itself (the question) as
    the single source of truth for the locked/answered state, so this is one
    row lookup — no correlating a separate, mergeable user reply. Scoped to
    *session_id* so a request for one session can't read another's message.
    """
    row = conn.execute(
        select(messages.c.content_json).where(
            messages.c.id == message_id, messages.c.session_id == session_id
        )
    ).first()
    if not row or not row[0]:
        return None
    try:
        content = json.loads(row[0])
    except (TypeError, ValueError):
        return None
    chosen = content.get("quick_reply_chosen")
    return chosen if isinstance(chosen, str) and chosen else None


def set_quick_reply_chosen(conn: Connection, session_id: str, message_id: str, choice: str) -> bool:
    """Record *choice* as the answer to *message_id*'s quick-reply group, once.

    Returns True if newly recorded; False if the message has no such option or was
    already answered (set-once → idempotent). Writing the answer onto the agent
    message is the root of the design: the lock then derives from that one row and
    is immune to how the user reply is queued / merged / removed. Scoped to
    *session_id* so a request for one session can't mutate another's message.
    """
    row = conn.execute(
        select(messages.c.content_json).where(
            messages.c.id == message_id, messages.c.session_id == session_id
        )
    ).first()
    if not row or not row[0]:
        return False
    try:
        content = json.loads(row[0])
    except (TypeError, ValueError):
        return False
    options = content.get("quick_replies")
    if not isinstance(options, list) or choice not in options:
        return False
    if content.get("quick_reply_chosen"):
        return False  # set-once: already answered
    content["quick_reply_chosen"] = choice
    conn.execute(
        messages.update()
        .where(messages.c.id == message_id, messages.c.session_id == session_id)
        .values(content_json=json.dumps(content))
    )
    return True


def list_session_messages(
    conn: Connection,
    *,
    session_id: str,
    after_id: Optional[str] = None,
    before_id: Optional[str] = None,
    around_id: Optional[str] = None,
    around_native_id: Optional[str] = None,
    around_native_platform: Optional[str] = None,
    around_turn_id: Optional[str] = None,
    around_run_id: Optional[str] = None,
    limit: int = 50,
    types: Optional[Iterable[str]] = None,
    include_private_metadata: bool = False,
    authorization_context: AuthorizationContext | Mapping[str, Any] | None = None,
    tail: bool = False,
) -> dict[str, Any]:
    """Return messages for one session in chronological order with cursor pagination.

    ``types`` optionally restricts the rows to a set of message types. The chat
    transcript passes :data:`TRANSCRIPT_TYPES` so intermediate process-log rows
    stay out of the conversation view.

    ``before_id`` returns the page immediately older than that row, still in
    chronological order. This powers upward history loading from the chat page.

    ``around_id`` centers a window on a durable message id (deep-link / search
    jump). ``around_native_id`` provides the equivalent lookup for a platform
    native message id when a legacy caller context has not retained the durable
    row id; ``around_native_platform`` disambiguates native ids reused by another
    platform in the same session. ``around_turn_id`` and ``around_run_id`` resolve the initial accepted
    delivery for a stable Agent turn/run before applying the same window logic.
    Up to ``limit`` rows are returned on either side of the anchor,
    merged chronologically. These modes take precedence over ``after_id`` /
    ``before_id`` / ``tail``. ``next_before_id`` is set when older rows remain,
    ``next_after_id`` when newer rows remain, so the chat can page in both
    directions from the centered window. An unknown anchor returns no messages
    and null cursors.

    ``tail`` returns the most-recent ``limit`` rows (still chronological) instead
    of the oldest page — used by the Chat page's reconnect/visibility gap
    recovery, which needs the RECENT window (a long chat's oldest page would
    never surface a missed latest prompt/reply). ``tail`` ignores ``after_id``
    and returns no forward cursor.
    """

    include_local_error_detail = (
        authorization_context is not None
        and require_instance_role(authorization_context, "viewer").can_manage_instance
    )
    query = select(messages).where(messages.c.session_id == session_id)
    if types is not None:
        query = query.where(messages.c.type.in_(list(types)))
    effective_limit = min(max(int(limit), 1), 500)
    if around_id or around_native_id or around_turn_id or around_run_id:
        # Window centered on a specific message (deep-link / search jump). Resolve
        # the anchor's (created_at, id); an unknown id (or one in another session)
        # yields an empty window. ``query`` already carries the type/metadata
        # filter, so the older/anchor/newer sub-queries inherit it — the anchor
        # only appears if it is itself transcript-visible.
        order_value = transcript_order_value()
        anchor_id = around_id
        anchor = conn.execute(
            select(order_value).where(
                messages.c.id == anchor_id, messages.c.session_id == session_id
            )
        ).scalar_one_or_none()
        if anchor is None and around_native_id:
            native_query = select(messages.c.id).where(
                messages.c.native_message_id == around_native_id,
                messages.c.session_id == session_id,
            )
            if around_native_platform:
                native_query = native_query.where(messages.c.platform == around_native_platform)
            anchor_id = conn.execute(native_query.order_by(messages.c.id.asc()).limit(1)).scalar_one_or_none()
            if anchor_id is not None:
                anchor = conn.execute(
                    select(order_value).where(
                        messages.c.id == anchor_id, messages.c.session_id == session_id
                    )
                ).scalar_one_or_none()
        if anchor is None and around_turn_id:
            anchor_id = conn.execute(
                select(message_deliveries.c.message_id)
                .where(
                    message_deliveries.c.turn_id == around_turn_id,
                    message_deliveries.c.session_id == session_id,
                    message_deliveries.c.message_id.is_not(None),
                )
                .order_by(message_deliveries.c.turn_position.asc(), message_deliveries.c.id.asc())
                .limit(1)
            ).scalar_one_or_none()
            if anchor_id is not None:
                anchor = conn.execute(
                    select(order_value).where(
                        messages.c.id == anchor_id, messages.c.session_id == session_id
                    )
                ).scalar_one_or_none()
        if anchor is None and around_run_id:
            anchor_id = conn.execute(
                select(message_deliveries.c.message_id)
                .select_from(message_deliveries.join(agent_runs, agent_runs.c.delivery_id == message_deliveries.c.id))
                .where(
                    agent_runs.c.id == around_run_id,
                    message_deliveries.c.session_id == session_id,
                    message_deliveries.c.message_id.is_not(None),
                )
                .order_by(message_deliveries.c.turn_position.asc(), message_deliveries.c.id.asc())
                .limit(1)
                ).scalar_one_or_none()
            if anchor_id is None:
                anchor_id = conn.execute(
                    select(messages.c.id)
                    .where(
                        messages.c.native_message_id == f"agent_run:{around_run_id}",
                        messages.c.session_id == session_id,
                    )
                    .order_by(messages.c.id.asc())
                    .limit(1)
                ).scalar_one_or_none()
            if anchor_id is not None:
                anchor = conn.execute(
                    select(order_value).where(
                        messages.c.id == anchor_id, messages.c.session_id == session_id
                    )
                ).scalar_one_or_none()
        if anchor is None:
            return {"messages": [], "next_after_id": None, "next_before_id": None}

        older_q = (
            query.where(
                or_(
                    order_value < anchor,
                    and_(order_value == anchor, messages.c.id < anchor_id),
                )
            )
            .order_by(order_value.desc(), messages.c.id.desc())
            .limit(effective_limit + 1)
        )
        older = [
            _row_to_payload(
                dict(row), include_private_metadata=include_private_metadata,
                include_local_error_detail=include_local_error_detail, conn=conn,
            )
            for row in conn.execute(older_q).mappings().all()
        ]
        has_older = len(older) > effective_limit
        older = older[:effective_limit]
        older.reverse()

        anchor_rows = [
            _row_to_payload(
                dict(row), include_private_metadata=include_private_metadata,
                include_local_error_detail=include_local_error_detail, conn=conn,
            )
            for row in conn.execute(query.where(messages.c.id == anchor_id)).mappings().all()
        ]

        newer_q = (
            query.where(
                or_(
                    order_value > anchor,
                    and_(order_value == anchor, messages.c.id > anchor_id),
                )
            )
            .order_by(order_value.asc(), messages.c.id.asc())
            .limit(effective_limit + 1)
        )
        newer = [
            _row_to_payload(
                dict(row), include_private_metadata=include_private_metadata,
                include_local_error_detail=include_local_error_detail, conn=conn,
            )
            for row in conn.execute(newer_q).mappings().all()
        ]
        has_newer = len(newer) > effective_limit
        newer = newer[:effective_limit]

        merged = _attach_transcript_identity(
            conn,
            older + anchor_rows + newer,
            authorization_context=authorization_context,
        )
        return {
            "messages": merged,
            "next_after_id": newer[-1]["id"] if has_newer and newer else None,
            "next_before_id": older[0]["id"] if has_older and older else None,
            "anchor_id": anchor_id,
        }
    if tail:
        # Newest ``limit`` rows, then flip back to chronological for the caller.
        order_value = transcript_order_value()
        query = query.order_by(order_value.desc(), messages.c.id.desc()).limit(
            effective_limit + 1
        )
        rows = _attach_transcript_identity(
            conn,
            [
                _row_to_payload(
                    dict(row), include_private_metadata=include_private_metadata,
                    include_local_error_detail=include_local_error_detail, conn=conn,
                )
                for row in conn.execute(query).mappings().all()
            ],
            authorization_context=authorization_context,
        )
        has_older = len(rows) > effective_limit
        rows = rows[:effective_limit]
        rows.reverse()
        return {
            "messages": rows,
            "next_after_id": None,
            "next_before_id": rows[0]["id"] if has_older and rows else None,
        }
    if before_id:
        order_value = transcript_order_value()
        anchor = conn.execute(
            select(order_value).where(messages.c.id == before_id)
        ).scalar_one_or_none()
        if anchor is not None:
            query = query.where(
                or_(
                    order_value < anchor,
                    and_(order_value == anchor, messages.c.id < before_id),
                )
            )
        query = query.order_by(order_value.desc(), messages.c.id.desc()).limit(
            effective_limit + 1
        )
        rows = _attach_transcript_identity(
            conn,
            [
                _row_to_payload(
                    dict(row), include_private_metadata=include_private_metadata,
                    include_local_error_detail=include_local_error_detail, conn=conn,
                )
                for row in conn.execute(query).mappings().all()
            ],
            authorization_context=authorization_context,
        )
        has_older = len(rows) > effective_limit
        rows = rows[:effective_limit]
        rows.reverse()
        return {
            "messages": rows,
            "next_after_id": None,
            "next_before_id": rows[0]["id"] if has_older and rows else None,
        }
    if after_id:
        order_value = transcript_order_value()
        anchor = conn.execute(
            select(order_value).where(messages.c.id == after_id)
        ).scalar_one_or_none()
        if anchor is not None:
            query = query.where(
                or_(
                    order_value > anchor,
                    and_(order_value == anchor, messages.c.id > after_id),
                )
            )
    order_value = transcript_order_value()
    query = query.order_by(order_value.asc(), messages.c.id.asc()).limit(
        effective_limit + 1
    )
    rows = _attach_transcript_identity(
        conn,
        [
            _row_to_payload(
                dict(row), include_private_metadata=include_private_metadata,
                include_local_error_detail=include_local_error_detail, conn=conn,
            )
            for row in conn.execute(query).mappings().all()
        ],
        authorization_context=authorization_context,
    )
    # Probe one extra row against the clamped page size: a full page alone does
    # not prove there is another page, but the extra row does.
    has_newer = len(rows) > effective_limit
    rows = rows[:effective_limit]
    next_after = rows[-1]["id"] if has_newer and rows else None
    return {"messages": rows, "next_after_id": next_after, "next_before_id": None}


def first_user_text(conn: Connection, session_id: str) -> str:
    """Return the first visible user text for a session, if any."""

    row = conn.execute(
        select(messages.c.content_text, messages.c.content_json)
        .where(messages.c.session_id == session_id)
        .where(messages.c.type == "user")
        .order_by(messages.c.created_at.asc(), messages.c.id.asc())
        .limit(1)
    ).first()
    if row is None:
        return ""
    text = str(row[0] or "").strip()
    if text:
        return text
    try:
        content = json.loads(row[1] or "{}")
    except json.JSONDecodeError:
        return ""
    return str(content.get("text") or "").strip() if isinstance(content, dict) else ""


ANNOTATION_TYPE = "annotation"
INBOX_ACTIVITY_TYPES = types_with("inboxActivity")

# The transcript-visible types — the SINGLE source of truth shared by the
# history fetch (``list_session_messages``) AND the live ``message.new`` publish
# gate, so what a page loads and what it receives over the stream are identical.
# Excludes hidden ``assistant`` communication; tool calls live in ``agent_events``
# and ``system`` is not persisted. Harness-triggered prompts have their own type
# so they cannot be mistaken for human input. Show Page annotations in either
# direction share one explicit transcript type. ``error`` is a terminal FAILED
# result (turned the dot red): shown in the conversation like any terminal
# message. Ordinary failure notices do not count as unread replies; new workspace
# notices opt in at write time, leaving historical notices unchanged.
TRANSCRIPT_TYPES = types_with("transcript")
_INBOX_PREVIEW_TYPES = types_with("inboxPreview")
_INBOX_SETTLES_REPLY_TYPES = types_with("inboxSettlesReply")
_DETACHED_COMPLETION_TYPES = types_with("detachedCompletion")
_UNREAD_TYPES = types_with("unread")


def unread_message_predicates() -> tuple[Any, ...]:
    """Disjoint branches of the shared unread predicate, for indexed probes.

    Do not combine these with SQL OR: SQLite can choose a platform/history walk.
    Each branch pins type/author/read_at; the notice branch additionally pins the
    reserved Session before inspecting metadata. Consumers sum the branch counts.
    """
    pending_agent = (messages.c.author == "agent", messages.c.read_at.is_(None))
    catalog = and_(*pending_agent, messages.c.type.in_(_UNREAD_TYPES))
    if NOTIFY_TYPE in _UNREAD_TYPES:
        return (catalog,)
    workspace = and_(
        *pending_agent,
        messages.c.type == NOTIFY_TYPE,
        messages.c.session_id == WORKSPACE_NOTICE_SESSION_ID,
        func.json_extract(
            messages.c.metadata_json, f"$.{WORKSPACE_NOTICE_UNREAD_METADATA_KEY}"
        ) == 1,
    )
    return catalog, workspace


def _hidden_ids(session_ids: Optional[Iterable[str]]) -> list[str]:
    return sorted({str(session_id) for session_id in session_ids or () if session_id})


def unread_counts(
    conn: Connection,
    *,
    platform: Optional[str] = None,
    scope_ids: Optional[Iterable[str]] = None,
    hidden_session_ids: Optional[Iterable[str]] = None,
) -> dict[str, int]:
    """Return ``{scope_id: count}`` for unread agent communication.

    Rows without a scope (including workspace notices, Bot and unplaced Session
    replies) cannot be attributed to one and are omitted. They remain in
    ``unread_counts_by_session`` and its category/global totals.
    """

    allowed_scope_ids = list(dict.fromkeys(scope_ids)) if scope_ids is not None else None
    if allowed_scope_ids == []:
        return {}

    query = (
        select(messages.c.scope_id, func.count(messages.c.id))
        .where(messages.c.scope_id.is_not(None))
        # Don't let an archived session's unread results inflate its scope badge
        # (keep null-session rows, which aren't attributable to any session).
        .where(
            or_(
                messages.c.session_id.is_(None),
                messages.c.session_id.not_in(
                    select(agent_sessions.c.id).where(
                        or_(
                            agent_sessions.c.status == "archived",
                            # NEGATIVE form, so it has to name every visibility the
                            # inbox admits or the badge would disagree with the feed
                            # it is supposed to count. Spelling it as "not one of the
                            # admitted values" also keeps a future fourth visibility
                            # hidden by default rather than silently badged.
                            agent_sessions.c.visibility.notin_(INBOX_SESSION_VISIBILITIES),
                        )
                    )
                ),
            )
        )
        .group_by(messages.c.scope_id)
    )
    if platform is not None:
        query = query.where(messages.c.platform == platform)
    if allowed_scope_ids is not None:
        query = query.where(messages.c.scope_id.in_(allowed_scope_ids))
    hidden = _hidden_ids(hidden_session_ids)
    if hidden:
        query = query.where(or_(messages.c.session_id.is_(None), messages.c.session_id.not_in(hidden)))
    # Workspace notices have no scope, so their branch cannot contribute here.
    query = query.where(unread_message_predicates()[0])
    return {scope: int(count) for scope, count in conn.execute(query).all()}


def unread_counts_by_session(
    conn: Connection,
    *,
    platform: Optional[str] = None,
    scope_ids: Optional[Iterable[str]] = None,
    hidden_session_ids: Optional[Iterable[str]] = None,
) -> dict[str, int]:
    """Return ``{session_id: count}`` for unread agent communication.

    ``hidden_session_ids`` are Sessions this reader may not see (another member's
    Bots, a removed Bot's Session). Null-session rows cannot be attributed to a
    Session and are skipped. The predicate matches each Inbox card's count.
    """

    allowed_scope_ids = list(dict.fromkeys(scope_ids)) if scope_ids is not None else None
    if allowed_scope_ids == []:
        return {}

    query = (
        select(messages.c.session_id, func.count(messages.c.id))
        .where(messages.c.session_id.is_not(None))
        # Archived sessions are inert — their unread results must not light the
        # sidebar / global badge.
        .where(
            messages.c.session_id.not_in(
                select(agent_sessions.c.id).where(
                    or_(
                        agent_sessions.c.status == "archived",
                        # See ``unread_counts``: negative form, so it names the
                        # admitted set rather than one value.
                        agent_sessions.c.visibility.notin_(INBOX_SESSION_VISIBILITIES),
                    )
                )
            )
        )
        .group_by(messages.c.session_id)
    )
    if platform is not None:
        query = query.where(messages.c.platform == platform)
    if allowed_scope_ids is not None:
        query = query.where(
            messages.c.session_id.in_(
                select(agent_sessions.c.id).where(
                    agent_sessions.c.scope_id.in_(allowed_scope_ids)
                )
            )
        )
    hidden = _hidden_ids(hidden_session_ids)
    if hidden:
        query = query.where(messages.c.session_id.not_in(hidden))
    counts: dict[str, int] = {}
    for predicate in unread_message_predicates():
        for session_id, count in conn.execute(query.where(predicate)).all():
            counts[session_id] = counts.get(session_id, 0) + int(count)
    return counts


def unread_counts_by_category(
    conn: Connection,
    *,
    platform: Optional[str] = None,
    scope_ids: Optional[Iterable[str]] = None,
    hidden_session_ids: Optional[Iterable[str]] = None,
) -> dict[str, int]:
    """Return unread communication counts split by the current Bot registry."""

    per_session = unread_counts_by_session(
        conn,
        platform=platform,
        scope_ids=scope_ids,
        hidden_session_ids=hidden_session_ids,
    )
    return split_unread_counts(
        per_session,
        bot_session_ids=current_bot_session_ids(conn),
    )


def total_unread(
    conn: Connection,
    *,
    platform: Optional[str] = None,
    scope_ids: Optional[Iterable[str]] = None,
    hidden_session_ids: Optional[Iterable[str]] = None,
) -> int:
    """Global unread agent communication count across non-archived sessions.

    This is the sum of :func:`unread_counts_by_session`, i.e. the exact number
    the Inbox nav badge shows (``ui_server`` returns it as ``unread_total``). It
    is mirrored onto the installed PWA's app-icon badge — page-side while the app
    is open, and from the Web Push payload while it is closed — so the home
    screen icon never disagrees with the in-app count.
    """

    return sum(
        unread_counts_by_session(
            conn,
            platform=platform,
            scope_ids=scope_ids,
            hidden_session_ids=hidden_session_ids,
        ).values()
    )


def list_inbox_sessions(
    conn: Connection,
    *,
    platform: Optional[str] = "avibe",
    unread_only: bool = False,
    limit: int = 30,
    before: Optional[str] = None,
    only_session: Optional[str] = None,
    scope_ids: Optional[Iterable[str]] = None,
    hidden_session_ids: Optional[Iterable[str]] = None,
    category: Optional[str] = None,
    authorization_context: AuthorizationContext | Mapping[str, Any] | None = None,
    resolve_mentions: bool = False,
) -> dict[str, Any]:
    """Per-session ("Slack-like") inbox feed.

    Bot Sessions have no scope and belong in the feed like any other conversation; ``hidden_session_ids`` names
    the ones this reader may not see (``core.bots.hidden_bot_session_ids``).

    One row per session that has at least one agent reply. Sorted by the
    session's most recent message of *any* author (the activity clock),
    descending. The preview text is the session's latest *agent* reply
    (distinct from the sort key). ``replied`` is True when the session is
    *awaiting the agent* — the latest human or harness input is newer than the
    agent's latest reply — so it stays set for the whole time the agent is
    working and survives a reload, clearing only once the agent replies.

    Keyset pagination via ``before`` (an opaque ``"<last_activity_at>|<session_id>"``
    cursor returned as ``next_cursor``, only when a further row exists).
    """

    allowed_scope_ids = list(dict.fromkeys(scope_ids)) if scope_ids is not None else None
    if allowed_scope_ids == []:
        return {"sessions": [], "next_cursor": None}

    normalized_category = normalize_category(category)
    bot_session_predicate = current_bot_session_predicate(agent_sessions.c.id)

    def _latest_message_value(
        column_name: Optional[str],
        types: tuple[str, ...],
        *,
        session_id=agent_sessions.c.id,
        input_only: bool = False,
        settling_only: bool = False,
    ) -> Any:
        msg = messages.alias()
        order_value = transcript_order_value(msg)
        selected_value = order_value if column_name is None else getattr(msg.c, column_name)
        query = (
            select(selected_value)
            .where(msg.c.session_id == session_id)
            .order_by(order_value.desc(), msg.c.id.desc())
            .limit(1)
            # Nested inside another scalar lookup, do not bring the Session
            # table into this FROM and take the latest across every Session.
            .correlate(session_id.table)
        )
        if platform is not None:
            query = query.where(msg.c.platform == platform)
        # Parameterized IN lists don't imply the catalog's literal partial
        # indexes. Render just these code-owned values literally, not caller data.
        query = query.where(msg.c.type.in_(bindparam(
            "type", types, expanding=True, literal_execute=True, unique=True,
        )))
        if input_only:
            query = query.where(or_(*(
                and_(
                    msg.c.author == literal(author, literal_execute=True),
                    msg.c.type == literal(input_type, literal_execute=True),
                )
                for author, input_type in INPUT_TURN_AUTHOR_TYPES
            )))
        if settling_only:
            query = query.where(
                msg.c.type.in_(_INBOX_SETTLES_REPLY_TYPES),
                ~and_(
                    msg.c.type.in_(_DETACHED_COMPLETION_TYPES),
                    func.coalesce(func.json_extract(msg.c.metadata_json, "$.detached"), 0) == 1,
                ),
            )
        return query.scalar_subquery()

    last_activity_at = _latest_message_value(None, INBOX_ACTIVITY_TYPES)
    last_author = _latest_message_value("author", INBOX_ACTIVITY_TYPES)
    preview_id = _latest_message_value("id", _INBOX_PREVIEW_TYPES)
    last_input_id = _latest_message_value("id", INBOX_ACTIVITY_TYPES, input_only=True)
    last_input_turn_state = (
        select(session_turns.c.state)
        .select_from(
            message_deliveries.join(
                session_turns,
                session_turns.c.id == message_deliveries.c.turn_id,
            )
        )
        .where(message_deliveries.c.message_id == last_input_id)
        # Merged Deliveries may share a Message, but belong to the same Turn.
        # Keep the Session fence as well as the indexed Message identity.
        .where(message_deliveries.c.session_id == agent_sessions.c.id)
        .correlate(agent_sessions)
        .limit(1)
        .scalar_subquery()
    )

    # Keep the catalog's grouped query and add one reserved-Session-only probe.
    # Combining the branches with OR can make SQLite walk message history.
    unread_subs = []
    for predicate in unread_message_predicates():
        unread_q = (
            select(messages.c.session_id.label("session_id"), func.count().label("unread_count"))
            .where(messages.c.session_id.is_not(None))
            .where(predicate)
            .group_by(messages.c.session_id)
        )
        if platform is not None:
            unread_q = unread_q.where(messages.c.platform == platform)
        if only_session:
            unread_q = unread_q.where(messages.c.session_id == only_session)
        unread_subs.append(unread_q.subquery())

    unread_count_col = sum(
        func.coalesce(sub.c.unread_count, 0) for sub in unread_subs
    ).label("unread_count")
    inbox_from = agent_sessions.join(scopes, scopes.c.id == agent_sessions.c.scope_id, isouter=True)
    for sub in unread_subs:
        inbox_from = inbox_from.join(sub, sub.c.session_id == agent_sessions.c.id, isouter=True)
    session_rows = (
        select(
            agent_sessions.c.id.label("session_id"),
            last_activity_at.label("last_activity_at"),
            last_author.label("last_author"),
            agent_sessions.c.title,
            agent_sessions.c.scope_id,
            scopes.c.native_id.label("project_id"),
            scopes.c.display_name.label("project_name"),
            category_expression(agent_sessions.c.id).label("category"),
            unread_count_col,
            preview_id.label("preview_id"),
            last_input_id.label("last_input_id"),
            last_input_turn_state.label("last_input_turn_state"),
        )
        .select_from(inbox_from)
    )
    # Archived sessions are hidden everywhere — keep them out of the inbox feed too.
    # Visibility is the ADMISSION list, not "foreground": the runtime's
    # workspace-notifications row is ``system`` — deliberately absent from every
    # ordinary session list — and the inbox is the surface it is delivered on, so
    # excluding it here would hide the notice this session exists to show while the
    # notice was still recorded as sent. ``background`` remains excluded (it also
    # sets ``suppress_delivery``).
    session_rows = session_rows.where(
        agent_sessions.c.status != "archived",
        agent_sessions.c.visibility.in_(INBOX_SESSION_VISIBILITIES),
    )
    if only_session:
        session_rows = session_rows.where(agent_sessions.c.id == only_session)
    if allowed_scope_ids is not None:
        session_rows = session_rows.where(agent_sessions.c.scope_id.in_(allowed_scope_ids))
    if normalized_category == CATEGORY_BOT:
        session_rows = session_rows.where(bot_session_predicate)
    elif normalized_category == CATEGORY_SESSION:
        session_rows = session_rows.where(~bot_session_predicate)

    hidden = _hidden_ids(hidden_session_ids)
    if hidden:
        session_rows = session_rows.where(agent_sessions.c.id.not_in(hidden))

    session_rows_sub = session_rows.subquery()
    query = select(session_rows_sub).where(session_rows_sub.c.preview_id.is_not(None))
    if unread_only:
        query = query.where(session_rows_sub.c.unread_count > 0)
    if before:
        cursor_at, _, cursor_session = before.partition("|")
        if cursor_at and cursor_session:
            query = query.where(
                or_(
                    session_rows_sub.c.last_activity_at < cursor_at,
                    and_(
                        session_rows_sub.c.last_activity_at == cursor_at,
                        session_rows_sub.c.session_id < cursor_session,
                    ),
                )
            )

    effective_limit = min(max(int(limit), 1), 100)
    # One row past the page says whether another page exists. Without it a page the
    # feed fills exactly would carry a cursor to an empty page, and the Inbox would
    # offer a "Load more" that finds nothing.
    query = query.order_by(
        session_rows_sub.c.last_activity_at.desc(), session_rows_sub.c.session_id.desc()
    ).limit(effective_limit + 1)
    limited_sessions = query.subquery()
    preview_msg = messages.alias()
    input_msg = messages.alias()
    terminal_msg = messages.alias()
    terminal_turn = session_turns.alias()
    page = limited_sessions.c
    # A linked input's own Turn decides replied, including a successor already
    # visible after commit. A Session without an input cannot await a reply.
    # Only unlinked (e.g. mirrored) input needs historical terminal evidence;
    # CASE is lazy in SQLite. Fetch each fallback winner once, by primary key.
    needs_evidence = and_(page.last_input_id.is_not(None), page.last_input_turn_state.is_(None))
    # Search the ordered preview subset when it covers every settlement type.
    fallback_types = tuple(dict.fromkeys((*_INBOX_PREVIEW_TYPES, *_INBOX_SETTLES_REPLY_TYPES)))
    fallback_id = _latest_message_value(
        "id", fallback_types, session_id=page.session_id, settling_only=True,
    )
    fallback_turn_id = select(session_turns.c.id).where(
        session_turns.c.session_id == page.session_id,
        session_turns.c.state == "terminal",
        session_turns.c.terminal_outcome != "not_written",
    ).order_by(
        func.julianday(session_turns.c.terminal_at).desc(), session_turns.c.id.desc(),
    ).limit(1).correlate(limited_sessions).scalar_subquery()
    query = (
        select(
            limited_sessions,
            transcript_order_value(preview_msg).label("preview_at"),
            transcript_order_value(input_msg).label("last_input_at"),
            terminal_msg.c.id.label("last_terminal_id"),
            transcript_order_value(terminal_msg).label("last_terminal_at"),
            terminal_turn.c.id.label("last_turn_terminal_id"),
            terminal_turn.c.terminal_at.label("last_turn_terminal_at"),
            preview_msg.c.content_text.label("preview_text"),
            preview_msg.c.content_json.label("preview_json"),
        )
        .select_from(
            limited_sessions.join(preview_msg, preview_msg.c.id == page.preview_id)
            .outerjoin(input_msg, input_msg.c.id == page.last_input_id)
            .outerjoin(terminal_msg, terminal_msg.c.id == case((needs_evidence, fallback_id)))
            .outerjoin(terminal_turn, terminal_turn.c.id == case((needs_evidence, fallback_turn_id)))
        )
        .order_by(limited_sessions.c.last_activity_at.desc(), limited_sessions.c.session_id.desc())
    )

    rows = conn.execute(query).mappings().all()
    has_more = len(rows) > effective_limit
    sessions: list[dict[str, Any]] = []
    for row in rows[:effective_limit]:
        preview = row["preview_text"]
        if not preview and row["preview_json"]:
            try:
                preview = (json.loads(row["preview_json"]) or {}).get("text") or ""
            except json.JSONDecodeError:
                preview = ""
        unread = int(row["unread_count"] or 0)
        # Awaiting the agent: the latest human or harness input is newer than the
        # agent's latest reply. Persistent across a reload and stays set for the whole
        # agent turn, unlike a literal "last author" check. The timestamp values
        # here are the same acceptance-or-creation positions used by the transcript;
        # id remains the stable tie-break for legacy second-resolution rows.
        last_input_at = row["last_input_at"]
        last_input_id = row["last_input_id"]
        # Execution settlement belongs to SessionTurn. A visible result Message
        # can be later (for example after delivery retries), so use the newest
        # semantic terminal evidence without creating an invisible Message marker.
        terminal_candidates = [
            (row["last_terminal_at"], row["last_terminal_id"]),
            (row["last_turn_terminal_at"], row["last_turn_terminal_id"]),
        ]
        terminal_at, terminal_id = max(
            (candidate for candidate in terminal_candidates if candidate[0] is not None),
            key=lambda candidate: _timestamp_key(candidate[0], candidate[1]),
            default=(None, None),
        )
        accepted_turn_state = str(row["last_input_turn_state"] or "")
        if accepted_turn_state:
            awaiting_reply = accepted_turn_state in {"starting", "active"}
        else:
            awaiting_reply = bool(
                last_input_at is not None
                and terminal_at is not None
                and _timestamp_key(last_input_at, last_input_id)
                > _timestamp_key(terminal_at, terminal_id)
            )
        sessions.append(
            {
                "session_id": row["session_id"],
                "scope_id": row["scope_id"],
                "project_id": row["project_id"],
                "project_name": row["project_name"],
                "title": row["title"],
                "last_activity_at": row["last_activity_at"],
                "last_message_author": row["last_author"],
                "replied": awaiting_reply,
                "preview_text": preview or "",
                "preview_at": row["preview_at"],
                "unread_count": unread,
                "unread": unread > 0,
                "category": row["category"],
            }
        )

    if resolve_mentions or authorization_context is not None:
        from core.mention_resolution import enrich_inbox_previews_in_conn

        enrich_inbox_previews_in_conn(
            conn, sessions, authorization_context=authorization_context
        )

    next_cursor = None
    if has_more:
        tail = sessions[-1]
        next_cursor = f"{tail['last_activity_at']}|{tail['session_id']}"
    return {"sessions": sessions, "next_cursor": next_cursor}


def get_inbox_session(
    conn: Connection,
    session_id: str,
    *,
    platform: Optional[str] = "avibe",
) -> Optional[dict[str, Any]]:
    """Return one session's inbox row (or None if it has no agent ``result`` /
    terminal ``notify`` yet). Used to build realtime ``inbox.session.updated``
    payloads."""
    rows = list_inbox_sessions(conn, platform=platform, only_session=session_id, limit=1)["sessions"]
    return rows[0] if rows else None


def mark_session_read(
    conn: Connection,
    session_id: str,
    *,
    until_message_id: Optional[str] = None,
) -> int:
    """Mark unread agent messages in a session as read, up to ``until_message_id``.

    Returns the number of rows updated.
    """

    now = _utc_now_iso()
    base = (
        update(messages)
        .where(messages.c.session_id == session_id)
        .where(messages.c.author == "agent")
        .where(messages.c.read_at.is_(None))
        .values(read_at=now, updated_at=now)
    )
    if until_message_id:
        anchor = conn.execute(
            select(transcript_order_value()).where(messages.c.id == until_message_id)
        ).scalar_one_or_none()
        if anchor is not None:
            order_value = transcript_order_value()
            base = base.where(
                or_(
                    order_value < anchor,
                    and_(
                        order_value == anchor,
                        messages.c.id <= until_message_id,
                    ),
                )
            )
    result = conn.execute(base)
    return result.rowcount or 0


def list_messages_for_inbox_scope(
    conn: Connection,
    scope_id: str,
    *,
    limit: int = 1,
) -> Iterable[dict[str, Any]]:
    """Return the latest N messages for a given scope (for inbox previews)."""

    query = (
        select(messages)
        .where(messages.c.scope_id == scope_id)
        .order_by(transcript_order_value().desc(), messages.c.id.desc())
        .limit(min(max(int(limit), 1), 50))
    )
    return [_row_to_payload(dict(row)) for row in conn.execute(query).mappings().all()]
