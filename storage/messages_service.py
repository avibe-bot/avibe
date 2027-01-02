"""Accepted communication records in the platform-agnostic ``messages`` table.

The workbench Inbox + per-session history both read through this
module so they get a consistent shape regardless of which platform
originated the row. Inbound content materializes here only after a Delivery is
accepted; ``append`` is for communication that is already accepted when written,
such as agent output and mirrored IM records.
"""

from __future__ import annotations

import heapq
import json
import logging
import re
import sqlite3
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping, Optional

from sqlalchemy import and_, bindparam, case, column, delete, func, literal, literal_column, or_, select, text, union_all, update, values
from sqlalchemy.engine import Connection
from sqlalchemy.exc import DatabaseError

from config.json_time import utc_now_iso_z
from core.read_attribution import outside_read_family
from storage import archive_reads
from storage.archive_writes import rehydrate
from storage.session_archive import ArchiveUnavailable
from storage.agent_session_rows import (
    BOT_SESSION_ID_PREFIX,
    INBOX_SESSION_VISIBILITIES,
    WORKSPACE_NOTICE_SESSION_ID,
    WORKSPACE_NOTICE_UNREAD_METADATA_KEY,
    is_partner_topic,
    visible_bot_backends,
    visible_bot_session_ids,
)
from core.agent_input import UNSHOWN_HARNESS_SOURCES
from core.notification_categories import (
    CATEGORY_BOT,
    CATEGORY_SESSION,
    category_expression,
    current_bot_session_ids,
    current_bot_session_predicate,
    normalize_category,
    split_unread_counts,
)
from storage import assistant_history, context_visibility, message_quotes, message_reactions, revision_display, room_numbers, seen_messages
from storage.db import escape_sql_like, try_read_index
from storage.models import (
    MESSAGE_TURN_ID_SQL,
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
from storage.sender_identity import attach_sender_labels, attach_topic_actors
from storage.sessions_service import session_agent_display_label
from vibe.authorization import AuthorizationContext, require_instance_role
from vibe.message_identity import HARNESS_TYPE, NOTIFY_TYPE, VAULT_TYPE
from vibe.message_types import spec_for, types_with


logger = logging.getLogger(__name__)


def _utc_now_iso() -> str:
    return utc_now_iso_z(timespec="microseconds")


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


BOT_PROFILE_EVENT = "bot_profile_changed"
TOPIC_OPENED_EVENT = "topic_opened"
TOPIC_ENDED_EVENT = "topic_ended"
TOPIC_LIFECYCLE_EVENTS = frozenset({TOPIC_OPENED_EVENT, TOPIC_ENDED_EVENT})
# Like transcript-only facts, these rows can be excluded using the
# covering inbox indexes, without parsing message bodies for every Session.
BOT_PROFILE_ID_PREFIX = "bot-profile:"
# The lines a partner's reset or return draws in its topics say something about the partner, never a word of it.
ROOM_LINE_EVENTS = frozenset({"conversation_reset", "context_returned"})


# Stop and resume instructions belong to model context, never to a new Turn.
_CONTEXT_FACT_PATTERNS = ("stop:%", "continue:%")
EXCLUDE_CONTEXT_FACTS_SQL = " AND ".join(f"id NOT LIKE '{pattern}'" for pattern in _CONTEXT_FACT_PATTERNS)


def exclude_context_facts(message_id):
    return and_(*(message_id.not_like(pattern) for pattern in _CONTEXT_FACT_PATTERNS))


def _new_message_id() -> str:
    """Time-sortable message id.

    The durable transcript key uses Message acceptance-or-creation time plus id.
    Legacy and imported rows may still have second-resolution timestamps, so a
    microsecond-clock prefix makes the id tie-break preserve insertion order.
    The random suffix keeps ids unique within the same microsecond.
    """
    return f"msg_{int(time.time() * 1_000_000):015x}{uuid.uuid4().hex[:8]}"


def stored_content(content: Mapping[str, Any] | None, text: str | None) -> dict[str, Any]:
    """Keep distinct rich text, but never duplicate the display column on a Message."""
    body = dict(content or {})
    if isinstance(text, str) and body.get("text") == text:
        del body["text"]
    return body


def _row_to_payload(
    row: dict[str, Any],
    *,
    include_private_metadata: bool = False,
    include_local_error_detail: bool = False,
    conn: Connection | None = None,
    revisions: revision_display.Projection | None = None,
    plain_quota: bool = True,
) -> dict[str, Any]:
    coordinates = {}
    try:
        content = json.loads(row.get("content_json") or "{}")
    except json.JSONDecodeError:
        content = {}
    if isinstance(content, dict):
        # A transcript row's model payload (the Avibe Agent's context) is not display:
        # no reader of a message payload uses it, and it can be large or private.
        content.pop("model", None)
        content.pop("retry_done", None)
        # The public payload (also used for revision receipts) still has both spellings.
        if row.get("content_text") is not None:
            content.setdefault("text", row["content_text"])
        if row.get('type') in ('result', 'output'):
            coordinates = (revisions or revision_display.Projection(conn)).take(content, row.get('session_id'), row['type'])
        if isinstance(content.get("quick_replies"), list) and content["quick_replies"]:
            from core.message_answers import revision

            content["quick_reply_revision"] = revision(content["quick_replies"])
    try:
        metadata = json.loads(row.get("metadata_json") or "{}")
    except json.JSONDecodeError:
        metadata = {}
    text = row.get("content_text") or content.get("text") or ""
    if (conn is not None and row.get("type") == NOTIFY_TYPE and row.get("platform") == "avibe"
            and isinstance(metadata, dict) and metadata.get("event") == "backend_failure" and isinstance(content, dict)):
        from storage import quota_notices

        # Only project live ownership; stored content cannot advertise a wait.
        content.pop("quota_continuation", None)
        content.pop("quota_notice", None)
        try:
            text = quota_notices.project(conn, row, metadata, content, plain=plain_quota) or text
        except Exception:
            logger.warning("Could not project quota ending for Message=%s", row.get("id"))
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
                        {"id": row.get("id"), "type": row.get("type"), "author": row.get("author"),
                         "source": row.get("source"), "metadata": metadata},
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

        if (conn is not None and row.get("type") == NOTIFY_TYPE and metadata.get("event") == "backend_failure"
                and metadata.get("backend") == "claude" and metadata.get("turn_id")):
            from core.backend_failure_retry import claude_retry_available

            if not claude_retry_available(conn, metadata):
                metadata.pop("turn_id")
        metadata = public_message_metadata(metadata, include_local_error_detail=include_local_error_detail)
    unsent = metadata.pop('topic_unsent', False) is True and row.get('author') == 'user' and is_partner_topic(row.get('session_id'))
    return {
        **coordinates,
        **({'unsent': True} if unsent else {}),
        **({'number': row['number']} if row.get('number') else {}),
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
        **({"edited": True} if metadata.get("context_edited") is True else {}),
        "text": text,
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
    so the transcript can label the callback as coming from Vault, and news of a matter
    says whether it is the Agent's own plan or the system's words. Batched: at most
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
                case((
                    func.json_valid(agent_runs.c.metadata_json) == 1,
                    func.json_extract(agent_runs.c.metadata_json, "$.matter.written_at"),
                )).label("own_plan"),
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
    # What a Session waited for has come (``core.handlers.matter_news``, whose ``ACTOR`` this is). No other Agent
    # wrote these: they are the plan it made itself, come back, or a line of the system's.
    matter_by_exec = {
        exec_id: "plan" if run["own_plan"] else "note"
        for exec_id, run in runs.items()
        if run["source_kind"] == "callback" and run["source_actor"] == "matter"
    }
    if not source_by_exec and not vault_by_exec and not matter_by_exec:
        return payloads

    meta_by_session: dict[str, dict[str, Optional[str]]] = {}
    if source_by_exec:
        from storage import project_access_service

        visible_sources = []
        for row in conn.execute(
            select(
                agent_sessions.c.id,
                agent_sessions.c.scope_id,
                agent_sessions.c.title,
                agent_sessions.c.agent_id,
                agent_sessions.c.metadata_json,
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
            visible_sources.append(row)
        names = assistant_history.binding_names(conn, visible_sources)
        for row in visible_sources:
            if assistant_history.assistant_route(row):
                label = assistant_history.session_label(row, _parse_json_dict(row["metadata_json"]), names)["agent_display_name"]
            else:
                label = session_agent_display_label(row)
            meta_by_session[row["id"]] = {"title": row["title"], "agent_name": label}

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
        if exec_id in matter_by_exec:
            payload["metadata"] = {**(payload.get("metadata") or {}), "matter": matter_by_exec[exec_id]}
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


def _marked_trigger(rows):
    """What a partner was woken with is between it and who manages it. An ordinary chat shows everybody who may read it all of it."""
    # Probe the durable acceptance, not today's switch. A merged Delivery and
    # a steer both resolve through ix_message_deliveries_message. In a topic every
    # Turn speaks so, and a mark stands there on its own.
    from storage.rooms import MAIN_CHATS_SQL

    d, t = message_deliveries, session_turns
    return and_(
        rows.c.type.in_((HARNESS_TYPE, 'annotation')),
        or_(
            rows.c.session_id.like('top%'),
            and_(
                rows.c.session_id.op('IN')(literal_column(f'({MAIN_CHATS_SQL})')),
                select(1).select_from(d.join(t, t.c.id == d.c.turn_id)).where(
                    d.c.message_id == rows.c.id,
                    func.json_extract(t.c.terminal_evidence_json, '$.speaks_by_send') == 1,
                ).correlate(rows).exists(),
            ),
            select(1).select_from(d.join(t, t.c.id == d.c.turn_id)).where(
                d.c.message_id == rows.c.id,
                func.json_extract(t.c.terminal_evidence_json, '$.partner_private') == 1,
            ).correlate(rows).exists(),
        ),
    )


def _search_visibility(rows, context):
    from storage.project_access_service import manages

    if manages(context):
        return ()
    return (~_marked_trigger(rows),)


def project_triggers(conn, rows, context):
    """One projection for every history window and both live message frames."""
    from storage.project_access_service import manages

    candidates = [r for r in rows if r.get('type') in (HARNESS_TYPE, 'annotation')]
    if not candidates or manages(context):
        return False
    ids = set(conn.scalars(select(messages.c.id).where(
        messages.c.id.in_([r.get('id') for r in candidates]), _marked_trigger(messages))))
    for row in candidates:
        if row.get('id') in ids:
            kind, _ = _native_harness_provenance(row.get('native_message_id'))
            if not kind:
                label = row.get('author_name')
                kind = label if label in ('watch', 'webhook', 'scheduled', 'hook', 'agent_run',
                                           'quota_continuation', 'annotation') else row['type']
            public = {k: row[k] for k in ('id', 'session_id', 'platform', 'type', 'author', 'source',
                                          'created_at', 'updated_at', 'delivered_at', 'read_at') if k in row}
            row.clear()
            row.update(public, author_name=kind, text='', content={}, metadata={})
    return bool(ids)


def redact_inaccessible_message_scopes(
    conn: Connection,
    rows: list[dict[str, Any]],
    authorization_context: Any,
) -> bool:
    """Clear historical Project ``scope_id`` values a non-manager cannot read (e.g. promoted chat history)."""
    if not rows or not isinstance(authorization_context, AuthorizationContext):
        return False
    from storage.project_access_service import can_read_project, manages, project_id_from_scope_id

    if manages(authorization_context):
        return False

    cache: dict[str, bool] = {}
    changed = False
    for row in rows:
        scope_id = row.get("scope_id")
        if not isinstance(scope_id, str) or not scope_id:
            continue
        pid = project_id_from_scope_id(scope_id)
        if not pid:
            continue
        allowed = cache.get(pid)
        if allowed is None:
            allowed = can_read_project(conn, authorization_context, pid)
            cache[pid] = allowed
        if not allowed:
            row["scope_id"] = None
            changed = True
    return changed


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
    room_numbers.attach(conn, payloads)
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
    attach_topic_actors(conn, enriched, authorization_context=authorization_context)
    message_quotes.project(conn, enriched, authorization_context)
    seen_messages.attach(conn, enriched)
    message_reactions.attach(conn, enriched, authorization_context)
    redact_inaccessible_message_scopes(conn, enriched, authorization_context)
    return assistant_history.present_message_authors(conn, enriched)


def transcript_order_value(table: Any = messages) -> Any:
    """SQLite ordering key for when a Message entered the transcript.

    A queued Delivery may be submitted while another Turn is active. Its Message
    is authored then but enters the transcript only when native start accepts it,
    recorded in ``delivered_at``. Directly accepted rows have no ``delivered_at``
    and keep their microsecond ``created_at`` plus id tie-break.
    """

    return func.coalesce(table.c.delivered_at, table.c.created_at)


def _history_order(mask, session_id):
    value = transcript_order_value()
    if mask and mask.rewrite(session_id):
        return func.transcript_order(messages.c.session_id, messages.c.id, value)
    return value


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
    # SQLite LIKE folds ASCII only. UTF-8 byte lower() leaves every non-ASCII
    # character intact; decode before finding the offset used to slice text.
    if text.isascii() and query.isascii():
        idx = text.lower().find(query.lower())
    elif not re.search("[A-Za-z]", query):
        idx = text.find(query)
    else:
        idx = text.encode().lower().decode().find(query.encode().lower().decode())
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


def _in_chat(table):
    from storage.message_deliveries import TOPIC_INPUT
    return and_(table.c.id.not_like(TOPIC_INPUT + '%'), table.c.type != 'topic_removed')


def _readable_session_filter(conn, scope_ids, include_visible_bots, topics=False):
    if scope_ids is None:
        return None
    in_scope = agent_sessions.c.scope_id.in_(set(scope_ids))
    if topics:
        in_scope = or_(in_scope, agent_sessions.c.visibility == 'topic')
    if include_visible_bots:
        return or_(in_scope, agent_sessions.c.id.in_(visible_bot_session_ids(conn)))
    return in_scope


# probe_candidates treats the selective limit as inclusive.
_SEARCH_FTS_SELECTIVE_LIMIT = 1_499
_SEARCH_KWAY_PAGE_SIZE = 64
_SEARCH_KWAY_MAX_SCAN_ROWS = 25_000
_SEARCH_MAX_AUTHORS = 32
_SEARCH_TYPE_INDEX = "ix_messages_session_type_created_id"
_HISTORY_INDEX = "ix_who_messages_legacy"
_HISTORY_AUTHORS = f"""
    WITH RECURSIVE authors(a) AS (
        SELECT min(author) FROM messages INDEXED BY {_HISTORY_INDEX}
        UNION ALL
        SELECT (SELECT min(author) FROM messages INDEXED BY {_HISTORY_INDEX} WHERE author > a)
        FROM authors WHERE a IS NOT NULL
    )"""


class _ReverseSearchKey:
    """Max-heap wrapper around ``(ts, rank, id)`` tuples for ``heapq``."""

    __slots__ = ("value",)

    def __init__(self, value: tuple[str, int, str]) -> None:
        self.value = value

    def __lt__(self, other: _ReverseSearchKey) -> bool:
        return self.value > other.value

    def __eq__(self, other: object) -> bool:
        return isinstance(other, _ReverseSearchKey) and self.value == other.value


def _search_columns(rows):
    return select(
        rows.c.id,
        rows.c.session_id,
        rows.c.author,
        rows.c.source,
        rows.c.type,
        rows.c.content_text,
        rows.c.created_at,
        agent_sessions.c.title,
        agent_sessions.c.status,
        case((agent_sessions.c.visibility == "topic", agent_sessions.c.metadata_json)).label("topic_metadata"),
        scopes.c.native_id.label("project_id"),
        scopes.c.display_name.label("project_name"),
    ).select_from(
        rows.join(agent_sessions, agent_sessions.c.id == rows.c.session_id)
        .join(scopes, scopes.c.id == agent_sessions.c.scope_id, isouter=True)
    )


def _search_messages_kway(
    conn: Connection,
    *,
    eligible: Any,
    type_list: list[str],
    match: Any,
    effective_limit: int,
) -> list[Mapping[str, Any]] | None:
    """Merge typed transcript pages, or defer to exhaustive SQL on budget/index loss."""
    # Coarse authors are normally user/agent/harness. Bound the seed product
    # even on imported ledgers with high-cardinality author strings.
    seed_rows = None
    with try_read_index(_HISTORY_INDEX):
        authors = conn.exec_driver_sql(
            _HISTORY_AUTHORS + " SELECT a FROM authors WHERE a IS NOT NULL LIMIT ?", (_SEARCH_MAX_AUTHORS + 1,)
        ).all()
        if not authors or len(authors) > _SEARCH_MAX_AUTHORS:
            return None
        writers = values(column("writer")).data(authors).cte("writers")
        kinds = values(column("kind")).data([(kind,) for kind in type_list]).cte("kinds")
        # Only nonempty prefixes cross into Python. Two covering seeks give
        # the newest key in each disjoint run, including empty delivery strings.
        seed = text(f"""
            SELECT eligible.id AS sid, writer, kind,
                   (SELECT created_at FROM messages INDEXED BY {_HISTORY_INDEX}
                    WHERE author=writer AND session_id=eligible.id AND type=kind AND delivered_at IS NULL
                    ORDER BY created_at DESC LIMIT 1) AS created,
                   (SELECT delivered_at FROM messages INDEXED BY {_HISTORY_INDEX}
                    WHERE author=writer AND session_id=eligible.id AND type=kind AND delivered_at IS NOT NULL
                    ORDER BY delivered_at DESC LIMIT 1) AS delivered
            FROM eligible CROSS JOIN writers CROSS JOIN kinds
            WHERE EXISTS (SELECT 1 FROM messages INDEXED BY {_HISTORY_INDEX}
                          WHERE author=writer AND session_id=eligible.id AND type=kind)
        """).columns(column("sid"), column("writer"), column("kind"), column("created"), column("delivered"))
        seed_rows = conn.execute(select(seed.subquery()).add_cte(eligible, writers, kinds)).all()
    if seed_rows is None:
        return None

    streams: dict[str, list[tuple[str, str]]] = {}
    newest: dict[str, str] = {}
    for sid, author, kind, created, delivered in seed_rows:
        streams.setdefault(sid, []).append((author, kind))
        for stamp in (created, delivered):
            if stamp is not None:
                if not isinstance(stamp, str):
                    return None
                newest[sid] = max(newest.get(sid, stamp), stamp)

    # Seeds are upper bounds across platforms and context branches. Rank 1
    # expands every tied seed before terminating on an exact (rank 0) id.
    session_heap = [(_ReverseSearchKey((ts, 1, "")), sid) for sid, ts in newest.items()]
    heapq.heapify(session_heap)
    top_heap: list[tuple[str, int, str]] = []
    # Without a PK hint SQLite can choose the platform index for every
    # page, visiting unrelated messages even with a short IN list.
    page = _history_by_id().columns(*messages.c).subquery()
    page_matches = select(page.c.id.label("matching_id")).where(*match(page))
    scanned_rows = 0
    while session_heap:
        bound, sid = heapq.heappop(session_heap)
        if len(top_heap) >= effective_limit and top_heap[0] >= bound.value:
            break
        if scanned_rows >= _SEARCH_KWAY_MAX_SCAN_ROWS:
            return None
        stamp, seed_rank, mid = bound.value
        keys = _history_page_keys(
            conn, sid, streams[sid], _SEARCH_KWAY_PAGE_SIZE, True, None if seed_rank else stamp, mid
        )
        if not keys:
            continue
        scanned_rows += len(keys)
        if any(not isinstance(ts, str) or not isinstance(key, str) for ts, key in keys):
            return None
        hits = None
        with try_read_index(_MESSAGE_PK):
            hits = set(conn.execute(page_matches, {"ids": [key for _, key in keys]}).scalars().all())
        if hits is None:
            return None
        for ts, key in keys:
            if key in hits:
                item = (ts, 0, key)
                if len(top_heap) < effective_limit:
                    heapq.heappush(top_heap, item)
                elif item > top_heap[0]:
                    heapq.heapreplace(top_heap, item)
        # Always advance by the last raw key, even for a whole page of
        # other-platform, invisible, or nonmatching messages.
        if len(keys) == _SEARCH_KWAY_PAGE_SIZE:
            last_ts, last_id = keys[-1]
            heapq.heappush(session_heap, (_ReverseSearchKey((last_ts, 0, last_id)), sid))

    winning_ids = [mid for (_, _, mid) in sorted(top_heap, reverse=True)]
    return _hydrate_history(conn, winning_ids, _search_columns)


@context_visibility.masked
def search_messages(
    conn: Connection,
    *,
    _mask=None,
    query: str,
    platform: str = "avibe",
    types: Optional[Iterable[str]] = None,
    limit: int = 50,
    include_archived: bool = False,
    scope_ids: Optional[Iterable[str]] = None,
    include_visible_bots: bool = False,
    authorization_context=None,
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
    findable); a topic that was ended is always found. Messages under an archived PROJECT are excluded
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
    type_list = list(dict.fromkeys(types if types is not None else types_with("searchable")))
    if not type_list:
        return {"sessions": [], "total": 0, "session_count": 0}
    readable_sessions = _readable_session_filter(conn, scope_ids, include_visible_bots)
    hidden = _hidden_ids(hidden_session_ids)

    like = escape_sql_like(cleaned)
    like_pattern = f"%{like}%"
    effective_limit = min(max(int(limit), 1), 200)
    # Search is narrower than the inbox. Project archive is independent of
    # session archive; legacy scopes without settings remain enabled.
    from storage import project_access_service
    context = authorization_context
    visibility = project_access_service.chat_visibility_sql(context)
    if context and not project_access_service.manages(context) and scope_ids is None:
        visibility &= agent_sessions.c.visibility != 'topic'
    access = [
        visibility,
        or_(scope_settings.c.enabled.is_(None), scope_settings.c.enabled != 0),
    ]
    if not include_archived:  # An ended topic stays history that everybody who reads it finds.
        access.append((agent_sessions.c.status != "archived") | (agent_sessions.c.visibility == "topic"))
    if readable_sessions is not None:
        access.append(readable_sessions)
    if hidden:
        access.append(agent_sessions.c.id.not_in(hidden))
    settings_join = scope_settings.c.scope_id == agent_sessions.c.scope_id
    eligible = (
        select(agent_sessions.c.id)
        .outerjoin(scope_settings, settings_join)
        .where(*access)
        .cte("eligible")
    )
    from storage import message_search_words
    from storage.message_search_index import probe_candidates

    index_attempt = False

    def match(rows):
        return (
            rows.c.platform == platform,
            _in_chat(rows), *context_visibility.visible(_mask, rows), *_search_visibility(rows, authorization_context),
            rows.c.content_text.is_not(None),
            rows.c.content_text.ilike(like_pattern, escape="\\"),
            # Text the chat never shows is never a search hit.
            or_(
                rows.c.type != HARNESS_TYPE,
                rows.c.author_name.is_(None),
                rows.c.author_name.not_in(UNSHOWN_HARNESS_SOURCES),
            ),
        )

    def run_sql_query(rows: Any, *, session_driven: bool = False) -> list[Mapping[str, Any]]:
        stmt = _search_columns(rows)
        if session_driven:
            stmt = stmt.add_cte(eligible)
        else:
            stmt = stmt.outerjoin(scope_settings, settings_join).where(*access)
        stmt = (
            stmt.where(rows.c.type.in_(type_list), *match(rows))
            .order_by(transcript_order_value(rows).desc(), rows.c.id.desc())
            .limit(effective_limit)
        )
        return list(conn.execute(stmt).mappings().all())

    def exhaustive_search(hint: str) -> list[Mapping[str, Any]]:
        # CROSS JOIN fences eligible sessions ahead of the heap even after
        # ANALYZE. The outer type filter supplies the second equality key.
        source = text(f"""
            SELECT messages.* FROM eligible CROSS JOIN messages {hint}
              ON messages.session_id=eligible.id
        """).columns(*messages.c).subquery()
        return run_sql_query(source, session_driven=True)

    def load_rows(indexed: bool) -> list[Mapping[str, Any]]:
        nonlocal index_attempt
        # Python SQLite does not BEGIN for SELECT in legacy transaction mode.
        # Pin readiness and candidates to one snapshot; preserve caller writes.
        with conn.begin_nested():
            indexed_source = None
            is_selective = False
            if indexed:
                index_attempt = True
                probed = probe_candidates(
                    conn,
                    cleaned,
                    selective_limit=_SEARCH_FTS_SELECTIVE_LIMIT,
                )
                if probed is not None:
                    indexed_source, is_selective = probed
                else:
                    index_attempt = False
            else:
                index_attempt = False

            if indexed_source is not None and is_selective:
                index_attempt = True
                return run_sql_query(indexed_source)

            # High-frequency FTS queries, short (< 3 char) queries, or unindexed
            # databases stream newest-first per eligible session before falling back.
            index_attempt = False
            if 'archive_projection' in conn.info:
                having = message_search_words.messages_with(conn, like_pattern) if '\x00' not in like_pattern else None
                return run_sql_query(having) if having is not None else exhaustive_search('')
            kway_rows = _search_messages_kway(
                conn,
                eligible=eligible,
                type_list=type_list,
                match=match,
                effective_limit=effective_limit,
            )
            if kway_rows is not None:
                return kway_rows

            if indexed_source is not None:
                index_attempt = True
                return run_sql_query(indexed_source)
            index_attempt = False
            # A rare word that the index cannot find, such as one of two letters: read the words, not whole messages.
            # SQLite ends a pattern at a NUL, and then it can match an empty message, which has no words.
            if "\x00" not in like_pattern and (having := message_search_words.messages_with(conn, like_pattern)) is not None:
                return run_sql_query(having)
            with try_read_index(_SEARCH_TYPE_INDEX):
                return exhaustive_search(f"INDEXED BY {_SEARCH_TYPE_INDEX}")
            return exhaustive_search("")

    # FTS5 indexes only types_with("searchable"); custom callers requesting
    # non-searchable types (e.g. assistant/notify) bypass FTS5 for exactness.
    allow_fts_index = set(type_list).issubset(types_with("searchable"))

    failed = set()
    try:
        with archive_reads.eligible(conn, select(eligible.c.id), pattern=None if _mask else like_pattern,
                                    kinds={'messages', 'agent_events'}, failed=failed) as projected:
            if projected:
                with context_visibility.scope(conn) as projected_mask:
                    _mask = projected_mask
                    rows = load_rows(False)
            else:
                rows = load_rows(allow_fts_index)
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
    # Keep the indexed lookup page-wide, even if every hit belongs to a different room.
    hits = [dict(row) for row in rows]
    room_numbers.attach(conn, hits)
    topic_meta = {
        row["session_id"]: _parse_json_dict(row["topic_metadata"])
        for row in hits
        if row.get("topic_metadata")
    }
    partner_by_session: dict[str, str] = {}
    if topic_meta:
        from storage.workbench_sessions_service import partner_handles

        agent_ids = {
            agent
            for meta in topic_meta.values()
            if isinstance(agent := meta.get("partner_agent_id"), str) and agent
        }
        handles = partner_handles(conn, agent_ids) if agent_ids else {}
        for sid, meta in topic_meta.items():
            handle = handles.get(meta.get("partner_agent_id")) or meta.get("partner")
            if isinstance(handle, str) and handle.strip():
                partner_by_session[sid] = handle.strip()
    grouped: dict[str, dict[str, Any]] = {}
    total = 0
    for row in hits:
        session_id = row["session_id"]
        bucket = grouped.get(session_id)
        if bucket is None:
            partner = partner_by_session.get(session_id)
            bucket = {
                "session_id": session_id,
                "title": row["title"],
                "project_id": row["project_id"],
                "project_name": row["project_name"],
                "archived": row["status"] == "archived",
                **({"partner": partner} if partner else {}),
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
                **({'number': row['number']} if 'number' in row else {}),
                "snippet": build_snippet(row["content_text"], cleaned),
            }
        )
        total += 1

    sessions = list(grouped.values())
    # Quote expansion can need a different frame (or an older revision).
    # A failure there must not invalidate the other sessions' search hits.
    pending = set(grouped) - failed
    while pending:
        try:
            message_quotes.saved(conn, ((sid, hit) for sid, b in grouped.items() if sid in pending for hit in b['matches']),
                                 authorization_context)
            break
        except ArchiveUnavailable as exc:
            affected = pending.intersection(exc.affected_session_ids)
            if not affected:
                raise
            failed.update(affected)
            pending -= affected
    if failed:
        for sid, title, status in conn.execute(select(agent_sessions.c.id, agent_sessions.c.title, agent_sessions.c.status)
                                              .where(agent_sessions.c.id.in_(failed)).order_by(agent_sessions.c.id)):
            if sid in grouped:
                grouped[sid]['archive_unavailable'] = True
            else:
                sessions.append(dict(session_id=sid, title=title, archived=status == 'archived', project_id=None,
                                     project_name=None, matches=[], archive_unavailable=True))
    return archive_reads.report({'sessions': sessions, 'total': total, 'session_count': len(grouped)}, failed)


_FIND_BATCH_SIZE = 256
_FIND_PROXY_IMG_RE = re.compile(r"!\[[^\[\]\n]*\]\(/api/media/[^()\s]+\)")
_FIND_MD_IMG_RE = re.compile(r"!\[([^\[\]\n]*)\]\([^()\n]+\)")
_FIND_MD_LINK_RE = re.compile(r"\[([^\[\]\n]+)\]\([^()\n]+\)")
_FIND_MD_REF_LINK_RE = re.compile(r"\[([^\[\]\n]+)\]\[[^\[\]\n]*\]")
_FIND_MD_REF_DEF_RE = re.compile(r"(?m)^ {0,3}\[[^\[\]\n]+\]:[ \t]+\S[^\n]*$")
_FIND_MD_FENCE_RE = re.compile(r"(?m)^ {0,3}(?:`{3,}|~{3,})[^\n]*$")
_FIND_MD_PREFIX_RE = re.compile(r"(?m)^ {0,3}(?:> ?|#{1,6}[ \t]+)")
_FIND_MD_MARKUP_RE = re.compile(r"\*\*|__|~~|`+|\*")
_FIND_SECRET_REQ_RE = re.compile(r"\$<[A-Za-z_][A-Za-z0-9_]*>")
_FIND_MENTION_RE = re.compile(r"([@#])<([^<>\n]+)>")


def _parse_json_dict(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str) or not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except (TypeError, ValueError):
        return {}


def _strip_find_result_footer(text: str, content: Mapping[str, Any]) -> str:
    footer = content.get("result_footer")
    if isinstance(footer, str) and footer:
        for sep in ("\n\n", "\n"):
            suffix = f"{sep}{footer}"
            if text.endswith(suffix):
                return text[: -len(suffix)]
        if text == footer:
            return ""
    return text


def _replace_find_mentions(text: str, references: list[Mapping[str, Any]]) -> str:
    if not references or ("@<" not in text and "#<" not in text):
        return text
    bot_names: dict[str, str] = {}
    agent_names: dict[str, str] = {}
    mail_names_map: dict[str, str] = {}
    session_titles: dict[str, str] = {}
    for ref in references:
        kind = ref.get("kind")
        if (
            kind == "bot"
            and isinstance(ref.get("handle"), str)
            and isinstance(ref.get("display_name"), str)
            and ref["display_name"]
        ):
            bot_names[ref["handle"]] = ref["display_name"]
        elif kind == "agent" and isinstance(ref.get("name"), str):
            name = ref["name"]
            agent_names[name] = name
            agent_names[name.lower()] = name
        elif kind == "mail" and isinstance(ref.get("address"), str) and ref["address"]:
            addr = ref["address"]
            shown = ref.get("display_name")
            mail_names_map[addr] = shown if isinstance(shown, str) and shown else addr
        elif (
            kind == "session"
            and isinstance(ref.get("session_id"), str)
            and ref.get("openable") is True
        ):
            sid = ref["session_id"]
            session_titles[sid] = str(ref.get("title") or sid)

    def _sub(match: re.Match[str]) -> str:
        trigger, raw_inner = match.group(1), match.group(2).strip()
        if trigger == "#":
            title = session_titles.get(raw_inner)
            return f"#{title}" if title else match.group(0)
        if raw_inner.startswith("bot:"):
            handle = raw_inner[4:].strip()
            name = bot_names.get(handle)
            return f"@{name}" if name else match.group(0)
        if raw_inner.startswith("mail:"):
            addr = raw_inner[5:].strip()
            shown = mail_names_map.get(addr)
            return f"@{shown}" if shown else match.group(0)
        if raw_inner.startswith("agent:"):
            raw_agent = raw_inner[6:].strip()
            name = agent_names.get(raw_agent) or agent_names.get(raw_agent.lower())
            return f"@{name}" if name else match.group(0)
        name = agent_names.get(raw_inner) or agent_names.get(raw_inner.lower())
        return f"@{name}" if name else match.group(0)

    return _FIND_MENTION_RE.sub(_sub, text)


def normalize_transcript_text(text: str, content: Mapping[str, Any], *, render_link_labels: bool = False) -> str:
    """Lightly normalize stored transcript text: strip result footer, drop Markdown
    markup characters and link URLs, and replace mention tokens with resolved names."""
    out = _strip_find_result_footer(text, content)
    raw_refs = content.get("references")
    refs = [r for r in raw_refs if isinstance(r, Mapping)] if isinstance(raw_refs, list) else []
    out = _replace_find_mentions(out, refs)
    out = _FIND_SECRET_REQ_RE.sub("", out)
    out = _FIND_PROXY_IMG_RE.sub("", out)
    # Only the bounded roster projection needs nested Markdown labels. Find
    # runs over every message in a Session and retains its lightweight rules.
    if render_link_labels:
        from core.reply_enhancer import markdown_display_labels

        out = markdown_display_labels(out)
    out = _FIND_MD_IMG_RE.sub(r"\1", out)
    out = _FIND_MD_LINK_RE.sub(r"\1", out)
    out = _FIND_MD_REF_LINK_RE.sub(r"\1", out)
    out = _FIND_MD_REF_DEF_RE.sub("", out)
    out = _FIND_MD_FENCE_RE.sub("", out)
    out = _FIND_MD_PREFIX_RE.sub("", out)
    out = _FIND_MD_MARKUP_RE.sub("", out)
    return out


def details_hidden(conn: Connection, session_id: str, context) -> bool:
    """Whether this reader sees a partner's chat, main or topic, as a talk between two, without what woke the partner in between.

    That is "Hide details" (docs/plans/bots.md D5): on unless who manages the instance turned it off, and always on for
    who only reads. Any other chat shows everything.
    """
    from storage import rooms
    from storage.agent_session_rows import is_partner_topic, visible_bot_session_agent_id
    from storage.models import agents

    topic = is_partner_topic(session_id)
    person = rooms.person_of(conn, session_id) if topic else session_id
    if (agent_id := visible_bot_session_agent_id(conn, person)) is None:
        return topic  # Its partner was removed, and what was said there stays to read.
    if context is None or not context.can_manage_instance:
        return True
    return conn.scalar(select(func.json_extract(agents.c.metadata_json, '$.bot.hide_details')).where(agents.c.id == agent_id)) != 0


def shown_types(details_hidden: bool) -> tuple[str, ...]:
    """What a transcript draws. A page is counted in these, or it shows less than a page."""
    return tuple(t for t in TRANSCRIPT_TYPES if t not in DETAIL_TYPES) if details_hidden else TRANSCRIPT_TYPES


def left_out(conn: Connection, session_id: str, message_type: str, context) -> bool:
    return message_type in DETAIL_TYPES and details_hidden(conn, session_id, context)


def counted(conn: Connection, session_id: str, details_hidden: bool, context) -> dict[str, Any]:
    """What a page says of the rows it leaves out: that it does, and when the last of them came. Nothing older can be
    retried."""
    last = list_session_messages(
        conn, session_id=session_id, limit=1, tail=True, types=DETAIL_TYPES, authorization_context=context,
    )["messages"] if details_hidden else []
    return {"details_hidden": details_hidden, "last_detail_at": last[0]["delivered_at"] or last[0]["created_at"] if last else None}


def _is_searchable_transcript_row(
    row: Mapping[str, Any],
    metadata: Mapping[str, Any],
    *,
    include_harness: bool,
) -> bool:
    msg_type = str(row.get("type") or "")
    if not include_harness and msg_type in DETAIL_TYPES:
        return False
    if msg_type == HARNESS_TYPE and row.get("author_name") in UNSHOWN_HARNESS_SOURCES:
        return False
    if (
        msg_type == NOTIFY_TYPE
        and row.get("author") == HARNESS_TYPE
        and isinstance(metadata.get("mobile_request"), Mapping)
    ):
        return False
    # The page draws these lifecycle lines in its own words and leaves them out of find (``ui/src/lib/chatFind.ts``).
    return metadata.get("event") not in TOPIC_LIFECYCLE_EVENTS


@archive_reads.session
@context_visibility.masked
def find_in_session(
    conn: Connection,
    *,
    _mask=None,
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

    order_value = _history_order(_mask, session_id)
    stmt = (
        select(
            messages.c.id,
            messages.c.author,
            messages.c.author_name,
            messages.c.source,
            messages.c.type,
            messages.c.content_text,
            messages.c.content_json,
            messages.c.metadata_json,
        )
        .where(messages.c.session_id == session_id)
        .where(_in_chat(messages), messages.c.type.in_(type_list), *context_visibility.visible(_mask, messages))
        .where(*_search_visibility(messages, authorization_context))
        .order_by(order_value.asc(), messages.c.id.asc())
    )

    needle = raw_query.lower()
    projected: dict[str, str] | None = None
    revisions = revision_display.Projection(conn, authorization_context)
    matched: list[dict[str, Any]] = []
    numbered_hits = []
    total = 0

    result = conn.execute(stmt).mappings()
    try:
        while True:
            batch = result.fetchmany(_FIND_BATCH_SIZE)
            if not batch:
                break

            candidates: list[dict[str, Any]] = []
            mention_candidates: list[dict[str, Any]] = []
            for row in batch:
                metadata = _parse_json_dict(row.get("metadata_json"))
                if not _is_searchable_transcript_row(row, metadata, include_harness=include_harness):
                    continue
                content = _parse_json_dict(row.get("content_json"))
                fallback = content.get("text") if isinstance(content.get("text"), str) else ""
                text = row.get("content_text") or fallback or ""
                if row["type"] == NOTIFY_TYPE and metadata.get("event") == "backend_failure":
                    from storage import quota_notices

                    if projected is None:
                        projected = quota_notices.display_wait(conn, session_id, timed=False)
                    if projected is not None:
                        text = projected.get(row["id"]) or quota_notices.plain_text(conn, session_id, row["id"], metadata) or text
                if not text:
                    continue
                # Never trust persisted mention display names or openable flags before live
                # caller-scoped enrichment: agent/harness rows resolve solely from live DB
                # state, and user rows strip stored titles/bot display names until re-verified.
                author = str(row.get("author") or "").strip()
                had_stored_refs = isinstance(content.get("references"), list)
                if author in {"agent", "harness"}:
                    content.pop("references", None)
                elif had_stored_refs:
                    content["references"] = [
                        {k: v for k, v in ref.items() if k not in ("openable", "display_name")}
                        if isinstance(ref, dict)
                        else ref
                        for ref in content["references"]
                    ]
                entry = {
                    "id": row["id"],
                    "author": row.get("author"),
                    "source": row.get("source"),
                    "type": row.get("type"),
                    "text": text,
                    "content": content,
                    "metadata": metadata,
                }
                candidates.append(entry)
                if "@<" in text or "#<" in text or had_stored_refs:
                    mention_candidates.append(entry)

            if mention_candidates:
                from core.mention_resolution import enrich_message_rows_in_conn

                enrich_message_rows_in_conn(
                    conn,
                    mention_candidates,
                    authorization_context=authorization_context,
                )

            hits = []
            for entry in candidates:
                normalized = normalize_transcript_text(entry["text"], entry["content"])
                count = normalized.lower().count(needle)
                if count > 0:
                    entry.update(session_id=session_id, count=count)
                    hits.append(entry)
                    total += count
            for entry in message_quotes.project(conn, hits, authorization_context):
                matched.append({'message_id': entry['id'], 'count': entry['count'],
                                **({'quote': entry['quote']} if 'quote' in entry else {}),
                                **revisions.take(entry['content'], session_id, entry['type'])})
                if entry['type'] in room_numbers.WORD_TYPES:
                    numbered_hits.append(matched[-1])
    finally:
        result.close()

    room_numbers.attach(conn, numbered_hits, session_id)
    return {"matches": matched, "total": total}

def _message_write_metadata(
    metadata: dict[str, Any] | None,
    *,
    session_id: str | None,
    author: str,
    message_type: str,
) -> dict[str, Any]:
    from storage.quota_episode import UNREAD

    row_metadata = dict(metadata or {})
    # Only the winning Turn writer may mark a first Bot quota ending.
    row_metadata.pop(UNREAD, None)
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
    read_on_insert: bool = False,
    private_topic: bool = False,
    authorization_context=None,
    context_seq: Optional[int] = None,
    include_local_error_detail: bool = False,
) -> dict[str, Any]:
    """Insert a new message row and return its payload.

    ``content`` is the rich blob (text + attachments + tool_calls); if
    ``text`` is omitted we project ``content['text']`` into
    ``content_text`` so plain-text search keeps working. ``read_on_insert``
    uses the creation timestamp when no explicit read time was supplied.
    """

    rehydrate(conn, session_id)
    plain = text if text is not None else (content or {}).get("text") or None
    body = stored_content(content, plain)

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
    from storage.message_deliveries import TOPIC_INPUT
    if author == 'agent' and row_metadata.get('event') == 'backend_failure':
        from storage.turn_speech import private_retry

        if private_retry(conn, row_metadata.get('turn_id')):
            from storage.quota_episode import UNREAD
            from storage.turn_speech import private_question

            # He asked in a topic and this line is all he hears. Tell him, not an earlier main-chat author.
            row_metadata.update({'retry_owner_only': True, UNREAD: True,
                                 '_web_push_topic_input': private_question(conn, row_metadata['turn_id'])})
    payload = {
        "id": (TOPIC_INPUT if private_topic else "") + _new_message_id(),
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
        "read_at": now if read_on_insert and read_at is None else read_at,
    }
    if author == "system" and resolved_type == NOTIFY_TYPE and (
        row_metadata.get("event") in (BOT_PROFILE_EVENT, TOPIC_OPENED_EVENT, TOPIC_ENDED_EVENT)
        or (row_metadata.get("event") in ROOM_LINE_EVENTS and is_partner_topic(session_id))
    ):
        payload["id"] = BOT_PROFILE_ID_PREFIX + payload["id"]
    # Generic appends also run on older schemas without the context column.
    if context_seq is not None:
        payload["context_seq"] = context_seq
    from storage.context_boundary import stamp_message

    conn.execute(messages.insert().values(**payload))
    stamp_message(conn, session_id, payload["id"])
    if not row_metadata.get('delivery_suppressed'):
        room_numbers.record(conn, payload)
    # The live ``message.new`` is this payload: a workspace failure notice names its
    # Session (``failure_source``) here, as a later transcript read does.
    linked_notice = resolved_type == NOTIFY_TYPE and (
        session_id == WORKSPACE_NOTICE_SESSION_ID or (metadata or {}).get("event") == "backend_failure"
    )
    row = _row_to_payload(
        payload,
        include_local_error_detail=include_local_error_detail,
        conn=conn if linked_notice else None,
    )
    return message_quotes.project(conn, [row], authorization_context)[0]


@archive_reads.by_id
@outside_read_family("message_get")
def get_message(
    conn: Connection,
    message_id: str,
    *,
    session_id: Optional[str] = None,
    include_local_error_detail: bool = False,
    plain_quota: bool = True,
    authorization_context=None,
) -> Optional[dict[str, Any]]:
    """Load one message by id, optionally requiring its owning session."""

    query = select(messages).where(messages.c.id == message_id, messages.c.type != 'topic_removed')
    if session_id is not None:
        query = query.where(messages.c.session_id == session_id)
    row = conn.execute(query).mappings().first()
    if not row:
        return None
    # The ``message.new`` publisher loads the live row through here, so the
    # sender resolved on delivery is the one the following reload shows.
    row = _row_to_payload(dict(row), conn=conn, include_local_error_detail=include_local_error_detail, plain_quota=plain_quota)
    room_numbers.attach(conn, [row])
    message_quotes.project(conn, [row], authorization_context)
    seen_messages.attach(conn, [row])
    message_reactions.attach(conn, [row], authorization_context)
    attach_topic_actors(conn, [row], authorization_context=authorization_context)
    return assistant_history.present_message_authors(conn, attach_sender_labels(conn, [row]))[0]


def native_message_exists(
    conn: Connection,
    *,
    platform: str,
    scope_id: str | None,
    native_message_id: str,
) -> bool:
    """True when a conversation-scoped native message has been recorded."""
    with archive_reads.snapshot(conn) as db:
        return _native_row(conn, db, platform, scope_id, native_message_id) is not None


def _native_row(conn, db, platform, scope_id, native_message_id):
    from storage.session_archive import native_key

    platform = str(platform or '').strip()
    native_message_id = str(native_message_id or '').strip()
    if not platform or not native_message_id:
        return None
    row = conn.execute(select(messages).where(
        messages.c.platform == platform, messages.c.scope_id == scope_id,
        messages.c.native_message_id == native_message_id,
    ).limit(1)).mappings().first()
    if row is None:
        row = archive_reads.native_row(db, 'msg_native', native_key(platform, scope_id, native_message_id))
    return row if row and row['type'] != 'topic_removed' else None


def get_native_message(
    conn: Connection,
    *,
    platform: str,
    scope_id: str | None,
    native_message_id: str,
    include_local_error_detail: bool = False,
    authorization_context=None,
) -> Optional[dict[str, Any]]:
    """Load one accepted Message by its conversation-scoped native identity."""

    with archive_reads.snapshot(conn) as db:
        row = _native_row(conn, db, platform, scope_id, native_message_id)
        if row is None:
            return None
        payload = _row_to_payload(dict(row), revisions=revision_display.Projection(conn), include_local_error_detail=include_local_error_detail)
        room_numbers.attach(conn, [payload])
        message_quotes.project(conn, [payload], authorization_context)
        return assistant_history.present_message_authors(conn, [payload])[0]


def reset_read_on_promotion(previous_type: str, message_type: str, session_id: str | None) -> bool:
    """An internal step's read stamp cannot acknowledge a newly visible reply."""
    if previous_type == message_type or previous_type in _UNREAD_TYPES:
        return False
    # Errors start unstamped like fresh finals, but don't contribute to badges.
    return (
        message_type in _UNREAD_TYPES
        or (previous_type == "assistant" and message_type == "error")
        or (session_id == WORKSPACE_NOTICE_SESSION_ID and message_type == NOTIFY_TYPE)
    )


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

    rehydrate(conn, session_id)
    platform = str(platform or "").strip()
    native_message_id = str(native_message_id or "").strip()
    if not platform or not native_message_id:
        return None
    body = stored_content(content, text)
    now = canonical_message_timestamp(_utc_now_iso())
    assert now is not None
    scope_predicate = (
        messages.c.scope_id == scope_id
        if scope_id is not None
        else messages.c.scope_id.is_(None)
    )
    from storage.context_boundary import bump_display, stamp_message

    previous = conn.execute(select(messages.c.session_id, messages.c.type).where(
        messages.c.platform == platform, scope_predicate, messages.c.native_message_id == native_message_id,
    )).first()
    if previous is None:
        return None
    reset_read = reset_read_on_promotion(previous.type, message_type, session_id)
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
            **({"read_at": None} if reset_read else {}),
        )
        .returning(messages.c.id)
    ).first()
    if not promoted:
        return None
    if previous.session_id != session_id:
        bump_display(conn, previous.session_id)
    stamp_message(conn, session_id, promoted.id)
    room_numbers.promoted(conn, promoted.id)
    return get_native_message(
        conn,
        platform=platform,
        scope_id=scope_id,
        native_message_id=native_message_id,
        include_local_error_detail=include_local_error_detail,
    )


@archive_reads.session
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
    rehydrate(conn, session_id)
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
    content["quick_reply_chosen_at"] = datetime.now(timezone.utc).isoformat()
    conn.execute(
        messages.update()
        .where(messages.c.id == message_id, messages.c.session_id == session_id)
        .values(content_json=json.dumps(content))
    )
    return True


_HISTORY_STREAM_BATCH = 32  # two SELECTs per prefix, well below SQLite's compound limit


def _history_streams(conn, session_id, allowed):
    # Seek the next distinct prefix, as in _unread_platform_filter. Author and
    # type are NOT NULL; include imported values without a hard-coded catalog.
    sql = f"""
        {_HISTORY_AUTHORS}, streams(a, t) AS (
            SELECT a, (SELECT min(type) FROM messages INDEXED BY {_HISTORY_INDEX}
                       WHERE author = a AND session_id = :sid)
            FROM authors WHERE a IS NOT NULL
            UNION ALL
            SELECT a, (SELECT min(type) FROM messages INDEXED BY {_HISTORY_INDEX}
                       WHERE author = a AND session_id = :sid AND type > t)
            FROM streams WHERE t IS NOT NULL
        ) SELECT a, t FROM streams WHERE t IS NOT NULL AND t != 'topic_removed'
    """
    stmt = text(sql) if allowed is None else text(sql + " AND t IN :types").bindparams(
        bindparam("types", value=allowed, expanding=True)
    )
    with try_read_index(_HISTORY_INDEX):
        return conn.execute(stmt, {"sid": session_id}).all()
    return None


def _history_keys(conn, session_id, streams, limit, older, anchor, anchor_id, topics=False, *, exclude_bot_profile=False):
    # Split coalesce into disjoint ordered runs. SQLite can merge to LIMIT
    # instead of sorting the Session. Only equal non-null delivery timestamps
    # need a local id sort (created_at precedes id in the covering index).
    order, op = ("DESC", "<") if older else ("ASC", ">")
    from storage.message_deliveries import TOPIC_INPUT
    params = {"sid": session_id, "limit": limit, "topic": "" if topics else TOPIC_INPUT + "%"}
    extra_id_filter = ""
    if exclude_bot_profile:
        params["bot_profile"] = BOT_PROFILE_ID_PREFIX + "%"
        extra_id_filter = f" AND id NOT LIKE :bot_profile AND {EXCLUDE_CONTEXT_FACTS_SQL}"
    parts = []
    for i, (author, kind) in enumerate(streams):
        params[f"a{i}"] = author
        params[f"t{i}"] = kind
        for stamp, null_test in (("created_at", "IS NULL"), ("delivered_at", "IS NOT NULL")):
            part = f"""SELECT {stamp} AS stamp, id FROM messages INDEXED BY {_HISTORY_INDEX}
                       WHERE author = :a{i} AND session_id = :sid AND type = :t{i}
                         AND delivered_at {null_test} AND id NOT LIKE :topic{extra_id_filter}"""
            if anchor is not None:
                part += f" AND ({stamp}, id) {op} (:anchor, :mid)"
            parts.append(part)
    if anchor is not None:
        params.update(anchor=anchor, mid=anchor_id)
    sql = " UNION ALL ".join(parts) + f" ORDER BY stamp {order}, id {order} LIMIT :limit"
    return conn.exec_driver_sql(sql, params).all()


def _history_page_keys(conn, session_id, streams, limit, older, anchor, anchor_id, topics=False, *, exclude_bot_profile=False):
    # Normally one batch. Imported prefixes may need more; only each batch's
    # best limit keys can enter the final page.
    best = []
    for start in range(0, len(streams), _HISTORY_STREAM_BATCH):
        batch = streams[start:start + _HISTORY_STREAM_BATCH]
        keys = _history_keys(
            conn, session_id, batch, limit, older, anchor, anchor_id, topics,
            exclude_bot_profile=exclude_bot_profile,
        )
        best = sorted(best + keys, reverse=older)[:limit] if best else keys
    return best


_MESSAGE_PK = "sqlite_autoindex_messages_1"


def _history_by_id():
    return text(f"SELECT * FROM messages INDEXED BY {_MESSAGE_PK} WHERE id IN :ids").bindparams(
        bindparam("ids", expanding=True)
    )


def _hydrate_history(conn, ids, project=None):
    # context_visibility.masked pins one read snapshot across selection and
    # hydration. IN does not retain the selected order, and ids are global PKs.
    if not ids:
        return []
    stmt = _history_by_id()
    if project is not None:
        stmt = project(stmt.columns(*messages.c).subquery())
    rows = None
    with try_read_index(_MESSAGE_PK):
        rows = conn.execute(stmt, {"ids": ids}).mappings().all()
    if rows is None:
        query = project(messages) if project is not None else select(messages)
        rows = conn.execute(query.where(messages.c.id.in_(ids))).mappings().all()
    by_id = {row["id"]: row for row in rows}
    return [by_id[mid] for mid in ids if project is None or mid in by_id]


def _transcript_payloads(conn, records, context, *, revisions, include_private_metadata=False,
                         include_local_error_detail=False):
    """The reader's display rows, before adding transcript-only decorations."""
    payloads = [
        _row_to_payload(dict(row), include_private_metadata=include_private_metadata,
                        include_local_error_detail=include_local_error_detail, conn=conn, revisions=revisions)
        for row in records
    ]
    project_triggers(conn, payloads, context)
    return payloads


def _tail_page(conn, records, limit, include_private_metadata, include_local_error_detail, authorization_context):
    # Newest rows first, then flip back to chronological for the caller.
    payloads = _transcript_payloads(conn, records, authorization_context,
                                    revisions=revision_display.Projection(conn, authorization_context),
                                    include_private_metadata=include_private_metadata,
                                    include_local_error_detail=include_local_error_detail)
    rows = _attach_transcript_identity(conn, payloads, authorization_context=authorization_context)
    has_older = len(rows) > limit
    rows = rows[:limit]
    rows.reverse()
    return {
        "messages": rows,
        "next_after_id": None,
        "next_before_id": rows[0]["id"] if has_older and rows else None,
    }


def activity_message_filter(types, table=messages, topics=False):
    """Exclude private room mirrors before the shared summary/detail scan limit.

    ``topics``: also what words from a topic began. The partner's steps stand in its main chat, for its Owner.
    """
    c = table.c
    stamp = case((func.json_valid(c.metadata_json), func.json_type(c.metadata_json, '$.reply_tool_envelope')))
    return and_(topics or _in_chat(table), c.type.in_(types), exclude_context_facts(c.id),
                c.id.not_like(BOT_PROFILE_ID_PREFIX + "%"),
                or_(c.type != 'assistant', stamp.is_distinct_from('true')))


def activity_rows(conn, session_id, types, limit, mask, projection=select, topics=False):
    """Newest qualifying rows inside Activity's pinned read snapshot."""
    def project(table):
        return projection(table).where(activity_message_filter(types, table, topics))

    streams = _history_streams(conn, session_id, types) if mask is None else None
    if streams is None:
        query = project(messages).where(messages.c.session_id == session_id,
                                        *context_visibility.visible_activity(mask, messages))
        query = query.order_by(transcript_order_value().desc(), messages.c.id.desc()).limit(limit)
        return list(conn.execute(query).mappings().all())

    rows = []
    anchor = anchor_id = None
    while len(rows) < limit:
        # Advance by the last candidate, even if the entire batch was private.
        size = min(limit, max(32, limit - len(rows)))
        keys = _history_page_keys(
            conn, session_id, streams, size, True, anchor, anchor_id, topics,
            exclude_bot_profile=True,
        )
        rows.extend(_hydrate_history(conn, [key.id for key in keys], project))
        if len(keys) < size:
            break
        anchor, anchor_id = keys[-1]
    return rows[:limit]


def activity_tail(conn, session_id, types, limit, authorization_context, mask, topics=False):
    """Inside Activity's pinned snapshot. No change to Chat, search or SQL recall."""
    local = authorization_context is not None and require_instance_role(authorization_context, "viewer").can_manage_instance
    limit = min(max(int(limit), 1), 500)
    records = activity_rows(conn, session_id, types, limit + 1, mask, topics=topics)
    return _tail_page(conn, records, limit, False, local, authorization_context)["messages"]


def _history_membership(mask, *, context=False):
    return (_in_chat(messages), *context_visibility.visible(mask, messages, context=context))


@archive_reads.session
@context_visibility.masked
def message_versions(conn: Connection, session_id: str, message_id: str, *, authorization_context, _mask=None) -> dict | None:
    """Read only the history behind a visible rewrite, never the partner's edit authority."""
    row = conn.execute(select(messages).where(
        messages.c.session_id == session_id, messages.c.id == message_id,
        messages.c.type.in_(TRANSCRIPT_TYPES), *_history_membership(_mask),
    )).mappings().first()
    if row is None:
        return None
    projection = revision_display.Projection(conn, authorization_context)
    current = _row_to_payload(row, conn=conn, revisions=projection)
    number = current.get('revision', 0)
    if number <= 1 or current.get('withdrawn') or current.get('revision_restored'):
        return None

    from core.mention_resolution import enrich_message_rows_in_conn
    from storage import revision_replies

    saved, total = revision_replies.wordings(conn, session_id, message_id, number, limit=50)
    if total < 2:
        return None

    rows = []
    for revision, at, display in reversed(saved):
        # If a retry brought the latest wording back, keep its original time but the live revision.
        if revision == saved[0].revision:
            item = current
        else:
            item = _row_to_payload(
                dict(id=message_id, session_id=session_id, author='agent', type='result', content_json=display),
                revisions=projection,
            )
            if item.get('revision') != revision:
                return None
        # Resolve names afresh for this reader. Never serve a saved title or openable flag.
        item['content'].pop('references', None)
        item['at'] = at
        rows.append(item)
    enrich_message_rows_in_conn(conn, rows, authorization_context=authorization_context)
    versions = []
    for item in rows:
        content = {k: item['content'][k] for k in ('quick_replies', 'references', 'citations') if k in item['content']}
        versions.append(dict(revision=item['revision'], at=item['at'], text=item['text'], content=content))
    return dict(message_id=message_id, versions=versions, total=total)


@archive_reads.session
@context_visibility.masked
@outside_read_family("message_list")
def list_session_messages(
    conn: Connection,
    *,
    _mask=None,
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
    allowed = list(types) if types is not None else None
    # A kept hidden Turn input may still center the window on its reply.
    context = bool(allowed and not set(allowed).issubset(TRANSCRIPT_TYPES))
    membership = _history_membership(_mask, context=context)
    anchor_membership = (messages.c.type != 'topic_removed', *context_visibility.visible(_mask, messages, context=True))
    order_value = _history_order(None if context else _mask, session_id)
    revisions = revision_display.Projection(conn, authorization_context)
    query = select(messages).where(messages.c.session_id == session_id, *membership)
    if allowed is not None:
        query = query.where(messages.c.type.in_(allowed))
    effective_limit = min(max(int(limit), 1), 500)
    streams = _history_streams(conn, session_id, allowed) if _mask is None else None

    def window(*, older, anchor=None, anchor_id=None):
        if streams is not None:
            best = _history_page_keys(conn, session_id, streams, effective_limit + 1, older, anchor, anchor_id)
            ids = [row.id for row in best]
        else:
            # Returned Sessions need context_seq for membership and may have
            # a rewritten order. Keep those predicates, not bodies, in the sort.
            keys = query.with_only_columns(messages.c.id)
            if anchor is not None:
                if older:
                    keys = keys.where(or_(order_value < anchor,
                                          and_(order_value == anchor, messages.c.id < anchor_id)))
                else:
                    keys = keys.where(or_(order_value > anchor,
                                          and_(order_value == anchor, messages.c.id > anchor_id)))
            if older:
                keys = keys.order_by(order_value.desc(), messages.c.id.desc())
            else:
                keys = keys.order_by(order_value, messages.c.id)
            ids = conn.execute(keys.limit(effective_limit + 1)).scalars().all()
        return _hydrate_history(conn, ids)

    def payloads(records):
        return _transcript_payloads(conn, records, authorization_context, revisions=revisions,
                                    include_private_metadata=include_private_metadata,
                                    include_local_error_detail=include_local_error_detail)

    if around_id or around_native_id or around_turn_id or around_run_id:
        # Window centered on a specific message (deep-link / search jump). Resolve
        # the anchor's (created_at, id); an unknown id (or one in another session)
        # yields an empty window. ``query`` already carries the type/metadata
        # filter, so the older/anchor/newer sub-queries inherit it — the anchor
        # only appears if it is itself transcript-visible.
        anchor_id = around_id
        anchor = conn.execute(
            select(order_value).where(
                messages.c.id == anchor_id, messages.c.session_id == session_id, *membership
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
                        messages.c.id == anchor_id, messages.c.session_id == session_id, *anchor_membership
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
                        messages.c.id == anchor_id, messages.c.session_id == session_id, *anchor_membership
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
                        messages.c.id == anchor_id, messages.c.session_id == session_id, *anchor_membership
                    )
                ).scalar_one_or_none()
        if anchor is None:
            return {"messages": [], "next_after_id": None, "next_before_id": None}

        older = window(older=True, anchor=anchor, anchor_id=anchor_id)
        has_older = len(older) > effective_limit
        older = older[:effective_limit]
        older.reverse()

        anchor_rows = conn.execute(query.where(messages.c.id == anchor_id)).mappings().all()
        newer = window(older=False, anchor=anchor, anchor_id=anchor_id)
        has_newer = len(newer) > effective_limit
        newer = newer[:effective_limit]

        merged = _attach_transcript_identity(
            conn,
            payloads(older + anchor_rows + newer),
            authorization_context=authorization_context,
        )
        return {
            "messages": merged,
            "next_after_id": newer[-1]["id"] if has_newer and newer else None,
            "next_before_id": older[0]["id"] if has_older and older else None,
            "anchor_id": anchor_id,
        }
    cursor = None if tail else before_id or after_id
    anchor = None
    if cursor:
        anchor = conn.execute(
            select(order_value).where(messages.c.id == cursor, messages.c.session_id == session_id, *membership)
        ).scalar_one_or_none()
    records = window(older=bool(tail or before_id), anchor=anchor, anchor_id=cursor)
    if tail or before_id:
        return _tail_page(conn, records, effective_limit, include_private_metadata, include_local_error_detail,
                          authorization_context)
    rows = _attach_transcript_identity(conn, payloads(records), authorization_context=authorization_context)
    # Probe one extra row against the clamped page size: a full page alone does
    # not prove there is another page, but the extra row does.
    has_newer = len(rows) > effective_limit
    rows = rows[:effective_limit]
    next_after = rows[-1]["id"] if has_newer and rows else None
    return {"messages": rows, "next_after_id": next_after, "next_before_id": None}


@archive_reads.session
def first_user_text(conn: Connection, session_id: str) -> str:
    """Return the first visible user text for a session, if any."""

    row = conn.execute(
        select(messages.c.content_text, messages.c.content_json)
        .where(messages.c.session_id == session_id)
        .where(messages.c.type == "user", _in_chat(messages))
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
# What woke an Agent, drawn as its trigger: left out where a chat hides its details. The page reads the same catalog.
DETAIL_TYPES = tuple(t for t in TRANSCRIPT_TYPES if spec_for(t)["render"] == "harness")
_INBOX_PREVIEW_TYPES = types_with("inboxPreview")
_UNREAD_TYPES = types_with("unread")


def _open_unread_predicate(kind: str, *, table=messages, literal_kind: bool = False):
    """Match ``ix_messages_unread_{session,scope}_open`` without ``INDEXED BY``.

    SQLite matches a partial index only when the query's ``WHERE`` clause
    implies the index's literal predicate (``author = 'agent' AND read_at IS
    NULL AND type <> 'assistant'``). Using ``literal_execute=True`` lets
    SQLite pick the much smaller open-unread partial indexes on post-0129
    databases while falling back cleanly to the full indexes on older schemas.
    """
    kind_expr = (
        bindparam("bulk_unread_kind", kind, literal_execute=True, unique=True)
        if literal_kind
        else kind
    )
    clauses = [
        table.c.author == bindparam("unread_author", "agent", literal_execute=True, unique=True),
        table.c.read_at.is_(None),
        table.c.type == kind_expr,
    ]
    if kind != "assistant":
        clauses.append(
            table.c.type != bindparam("unread_not_assistant", "assistant", literal_execute=True, unique=True)
        )
    return and_(*clauses)


def _unread_catalog_predicates() -> tuple[Any, ...]:
    # Each probe pins every key before session_id to a single value, so SQLite
    # can group in index order even when the catalog gains another unread type.
    return tuple(_open_unread_predicate(kind) for kind in _UNREAD_TYPES)


_UNREAD_BULK_EXCLUSION_MIN_ROWS = 64
_UNREAD_EXCLUDED_SESSIONS_CAP = 16384


def _unread_bulk_guard(platform: str | None, kind: str, *, order_by_session: bool = False) -> Any:
    """True only when an unread arm has >64 open rows (covering index probe)."""
    probe = messages.alias()
    stmt = select(literal(1)).where(
        _unread_platform_filter(platform, table=probe),
        _open_unread_predicate(kind, table=probe, literal_kind=True),
    )
    if order_by_session:
        stmt = stmt.where(probe.c.session_id.is_not(None)).order_by(probe.c.session_id)
    return stmt.offset(_UNREAD_BULK_EXCLUSION_MIN_ROWS).limit(1).exists()


def _workspace_notice_unread_predicate() -> Any | None:
    if NOTIFY_TYPE in _UNREAD_TYPES:
        return None
    return and_(
        _open_unread_predicate(NOTIFY_TYPE),
        messages.c.session_id == WORKSPACE_NOTICE_SESSION_ID,
        func.json_extract(
            messages.c.metadata_json, f"$.{WORKSPACE_NOTICE_UNREAD_METADATA_KEY}"
        ) == 1,
    )


def _bot_ending_predicate():
    from storage.quota_episode import UNREAD

    # Pin the unread index by Bot Session before inspecting the private marker.
    return and_(_open_unread_predicate(NOTIFY_TYPE),
                current_bot_session_predicate(messages.c.session_id, topics=False),
                func.json_extract(messages.c.metadata_json, f"$.{UNREAD}") == 1)


def unread_message_predicates(
    only_session: str | None = None,
    *,
    only_session_is_bot: bool | None = None,
) -> tuple[Any, ...]:
    """Disjoint branches of the shared unread predicate, for indexed probes.

    Do not combine these with SQL OR: SQLite can choose a platform/history walk.
    Each branch pins type/author/read_at; the notice branch additionally pins the
    reserved Session before inspecting metadata. Consumers sum the branch counts.
    """
    catalog = _unread_catalog_predicates()
    workspace = _workspace_notice_unread_predicate()
    if workspace is None:
        return catalog
    if only_session:
        from storage.agent_session_rows import is_bot_session_id

        if only_session == WORKSPACE_NOTICE_SESSION_ID:
            return (*catalog, workspace)
        is_bot = only_session_is_bot if only_session_is_bot is not None else is_bot_session_id(only_session)
        return (*catalog, _bot_ending_predicate()) if is_bot else catalog
    return (*catalog, workspace, _bot_ending_predicate())


def _unread_platform_filter(platform: str | None, *, table=messages):
    if platform is not None:
        return table.c.platform == platform
    # The unread index begins with platform. Discover its actual keys (including
    # legacy platforms) by seeking the next one, not by reading every message
    # for SELECT DISTINCT. Keep discovery and counting in the same statement.
    return table.c.platform.in_(text("""
        WITH RECURSIVE platforms(p) AS (
            SELECT min(platform) FROM messages
            UNION ALL
            SELECT (SELECT min(platform) FROM messages WHERE platform > p)
            FROM platforms WHERE p IS NOT NULL
        ) SELECT p FROM platforms WHERE p IS NOT NULL
    """))


def _visibilities(topics):
    return (*INBOX_SESSION_VISIBILITIES, 'topic') if topics else INBOX_SESSION_VISIBILITIES


def _session_not_excluded(
    topics=False,
    *,
    targeted: bool = False,
    bulk_guard: Any | None = None,
):
    # Keep unplaced and legacy orphan messages (including NULL session_id in
    # unread_summary). For sparse unread sets or targeted lookups, probe each
    # unread Session by primary key so unrelated archived history is never
    # touched; only when an unread arm carries >64 rows AND archived history is
    # bounded (<=16,384 rows) build a covering bloom-filtered set from
    # ``ix_agent_sessions_status_visibility_activity`` via bounded status seeks
    # to avoid thousands of random ``agent_sessions`` table lookups.
    visibilities = _visibilities(topics)
    pk_probe = ~select(agent_sessions.c.id).where(
        agent_sessions.c.id == messages.c.session_id,
        or_(
            agent_sessions.c.status == "archived",
            agent_sessions.c.visibility.not_in(visibilities),
        ),
    ).exists()
    if targeted or bulk_guard is None:
        return pk_probe
    archived_probe = agent_sessions.alias()
    archived_under_cap = ~select(literal(1)).where(
        archived_probe.c.status == "archived",
    ).offset(_UNREAD_EXCLUDED_SESSIONS_CAP).limit(1).exists()
    # The same admission gate guards all three ranges and the HAVING branch.
    # Share one row rather than walking up to 16,385 archived keys four times.
    gate = select(literal(1).label("ok")).where(bulk_guard, archived_under_cap).limit(1).cte()
    use_bulk = select(gate.c.ok).exists()
    excluded = union_all(
        select(agent_sessions.c.id)
        .select_from(gate.join(agent_sessions, literal(True)))
        .where(
            agent_sessions.c.id.is_not(None),
            agent_sessions.c.status == "archived",
        ),
        select(agent_sessions.c.id)
        .select_from(gate.join(agent_sessions, literal(True)))
        .where(
            agent_sessions.c.id.is_not(None),
            agent_sessions.c.status < "archived",
            agent_sessions.c.visibility.not_in(visibilities),
        ),
        select(agent_sessions.c.id)
        .select_from(gate.join(agent_sessions, literal(True)))
        .where(
            agent_sessions.c.id.is_not(None),
            agent_sessions.c.status > "archived",
            agent_sessions.c.visibility.not_in(visibilities),
        ),
    )
    return case(
        (use_bulk, or_(messages.c.session_id.is_(None), messages.c.session_id.not_in(excluded))),
        else_=pk_probe,
    )


def _hidden_ids(session_ids: Optional[Iterable[str]]) -> list[str]:
    return sorted({str(session_id) for session_id in session_ids or () if session_id})


def _unread_scope_group_cols(platform: str | None) -> tuple[Any, ...]:
    # Follow ix_messages_unread_scope so exclusion runs once per Session
    # group without sorting, even when probing multiple platforms.
    cols = (messages.c.scope_id, messages.c.session_id)
    return cols if platform is not None else (messages.c.platform, *cols)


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

    return unread_summary(conn, platform=platform, scope_ids=scope_ids, hidden_session_ids=hidden_session_ids, scope_only=True)[0]


def _marks(*columns, topics, hidden):
    c = agent_sessions.c
    # Do not let the visibility index turn sparse reminders into a walk of every foreground chat.
    return select(*columns).where(c.marked_unread_at.is_not(None), c.status != "archived", c.id.not_in(hidden),
                                  literal_column('+agent_sessions.visibility').in_(_visibilities(topics)))


@outside_read_family("unread")
def unread_counts_by_session(
    conn: Connection,
    *,
    topics=False,
    platform: Optional[str] = None,
    scope_ids: Optional[Iterable[str]] = None,
    include_visible_bots: bool = False,
    hidden_session_ids: Optional[Iterable[str]] = None,
    only_session: str | None = None,
    only_session_is_bot: bool | None = None,
    session_ids: Iterable[str] | None = None,
    include_marks: bool = False,
    marked_unread: list[str] | None = None,
) -> dict[str, int]:
    """Return ``{session_id: count}`` for unread agent communication.

    ``hidden_session_ids`` are Sessions this reader may not see (another member's
    Bots, a removed Bot's Session). Null-session rows cannot be attributed to a
    Session and are skipped. Only people count reminders; a partner sees real unread messages.
    """

    readable_sessions = _readable_session_filter(conn, scope_ids, include_visible_bots, topics)
    query = (
        select(messages.c.session_id, func.count())
        .where(messages.c.session_id.is_not(None), _unread_platform_filter(platform))
        .group_by(messages.c.platform, messages.c.session_id)
    )
    if only_session:
        query = query.where(messages.c.session_id == only_session)
    if session_ids is not None:
        session_ids = list(session_ids)
        query = query.where(messages.c.session_id.in_(session_ids))
    if readable_sessions is not None:
        query = query.where(
            messages.c.session_id.in_(
                select(agent_sessions.c.id).where(
                    readable_sessions,
                    agent_sessions.c.status != "archived",
                    agent_sessions.c.visibility.in_(_visibilities(topics)),
                )
            )
        )
    hidden = _hidden_ids(hidden_session_ids)
    if hidden:
        query = query.where(messages.c.session_id.not_in(hidden))
    # The branches are disjoint: one statement, and each arm still seeks its own index.
    targeted_lookup = bool(only_session or session_ids is not None)
    predicates = unread_message_predicates(only_session, only_session_is_bot=only_session_is_bot)
    arms = []
    for idx, predicate in enumerate(predicates):
        arm = query.where(predicate)
        if readable_sessions is None:
            # Filter excluded (archived / background) Sessions once per grouped
            # session_id rather than once per unread message row; keeps legacy
            # orphan messages that have no agent_sessions row.
            is_catalog = idx < len(_UNREAD_TYPES)
            arm = arm.having(
                _session_not_excluded(
                    topics,
                    targeted=targeted_lookup or not is_catalog,
                    bulk_guard=None
                    if (targeted_lookup or not is_catalog)
                    else _unread_bulk_guard(platform, _UNREAD_TYPES[idx]),
                )
            )
        arms.append(arm)
    if include_marks and platform in (None, "avibe"):
        sid = agent_sessions.c.id
        marks = _marks(sid, literal(0), topics=topics, hidden=hidden)
        if readable_sessions is not None:
            marks = marks.where(readable_sessions)
        if session_ids is not None:
            marks = marks.where(sid.in_(session_ids))
        arms.append(marks.where(sid == only_session) if only_session else marks)
    counts: dict[str, int] = {}
    for session_id, count in conn.execute(union_all(*arms)).all():
        # Only the final arm returns zero: a floor, not an extra message.
        if not count and marked_unread is not None:
            marked_unread.append(session_id)
        counts[session_id] = max(1, counts.get(session_id, 0) + int(count))
    return counts


def seen_by_session(
    conn: Connection,
    *,
    topics=False,
    scope_ids: Optional[Iterable[str]] = None,
    include_visible_bots: bool = False,
    hidden_session_ids: Optional[Iterable[str]] = None,
) -> dict[str, dict]:
    """``{session_id: pointer}`` for the chats of this reader whose eyes stand (``seen_messages.standing``), beside
    :func:`unread_counts_by_session` and for the same chats."""
    stand = seen_messages.standing(conn)
    if not stand:
        return {}
    query = select(agent_sessions.c.id).where(
        agent_sessions.c.id.in_(stand), agent_sessions.c.status != "archived",
        agent_sessions.c.visibility.in_(_visibilities(topics)), agent_sessions.c.id.not_in(_hidden_ids(hidden_session_ids)))
    if (readable := _readable_session_filter(conn, scope_ids, include_visible_bots, topics)) is not None:
        query = query.where(readable)
    return {session_id: stand[session_id] for session_id in conn.scalars(query)}


_READABLE_SESSION_CHUNK_SIZE = 500


@outside_read_family("unread")
def unread_summary(
    conn: Connection,
    *,
    marked_unread: list[str] | None = None,
    scope_only: bool = False,
    topics=False,
    platform: Optional[str] = None,
    scope_ids: Optional[Iterable[str]] = None,
    include_visible_bots: bool = False,
    hidden_session_ids: Optional[Iterable[str]] = None,
) -> tuple[dict[str, int], dict[str, int]]:
    """Return ``(unread_counts, unread_counts_by_session)`` from one unread scan.

    Projects both maps with the exact same inclusion semantics as calling
    :func:`unread_counts` and :func:`unread_counts_by_session` back-to-back:

    - Catalog unread rows scan ``COVERING INDEX ix_messages_unread_scope`` once
      grouped by ``(scope_id, session_id)`` (or ``(platform, scope_id, session_id)``
      when ``platform is None``) with ``HAVING _session_not_excluded()`` — zero
      table heap lookups and zero ``TEMP B-TREE``.
    - Workspace notices (when ``notify`` is not in ``_UNREAD_TYPES``) are
      appended via ``UNION ALL`` pinned on ``ix_messages_unread_session`` and
      contribute only to ``unread_by_session``, matching :func:`unread_counts`.
    - When ``scope_ids`` is restricted, ``by_scope`` filters on
      ``messages.scope_id`` (preserving null-session and legacy orphan rows)
      while ``by_session`` filters the candidate unread session ids against
      ``agent_sessions`` via primary-key seeks (preserving ``include_visible_bots``
      and null-scope rows belonging to readable sessions).
    """

    allowed_scope_ids = list(dict.fromkeys(scope_ids)) if scope_ids is not None else None
    allowed_scope_set = set(allowed_scope_ids) if allowed_scope_ids is not None else None
    if allowed_scope_ids == [] and not include_visible_bots:
        return {}, {}

    hidden = _hidden_ids(hidden_session_ids)
    hidden_set = set(hidden)
    hidden_filters = (
        (or_(messages.c.session_id.is_(None), messages.c.session_id.not_in(hidden)),)
        if hidden
        else ()
    )
    catalog_group_cols = _unread_scope_group_cols(platform)
    if scope_only:
        hidden_filters += (messages.c.scope_id.is_not(None),)

    arms = [
        select(
            literal(1).label("is_catalog"),
            messages.c.scope_id.label("scope_id"),
            messages.c.session_id.label("session_id"),
            func.count().label("cnt"),
        )
        .where(_unread_platform_filter(platform), predicate, *hidden_filters)
        .group_by(*catalog_group_cols)
        .having(
            _session_not_excluded(
                topics,
                bulk_guard=_unread_bulk_guard(platform, kind, order_by_session=True),
            )
        )
        for kind, predicate in zip(_UNREAD_TYPES, _unread_catalog_predicates())
    ]
    workspace_predicate = None if scope_only else _workspace_notice_unread_predicate()
    special = [_bot_ending_predicate()] if workspace_predicate is not None else []
    for predicate in special:
        arms.append(
            select(literal(0).label("is_catalog"), literal(None).label("scope_id"),
                   messages.c.session_id.label("session_id"), func.count().label("cnt"))
            .where(_unread_platform_filter(platform), predicate, *hidden_filters)
            .group_by(messages.c.platform, messages.c.session_id)
            .having(_session_not_excluded(topics, targeted=True))
        )
    if workspace_predicate is not None and WORKSPACE_NOTICE_SESSION_ID not in hidden_set:
        arms.append(
            select(
                literal(0).label("is_catalog"),
                literal(None).label("scope_id"),
                messages.c.session_id.label("session_id"),
                func.count().label("cnt"),
            )
            .where(_unread_platform_filter(platform), workspace_predicate)
            .group_by(messages.c.platform, messages.c.session_id)
            .having(_session_not_excluded(topics, targeted=True))
        )
    if platform in (None, "avibe"):
        arms.append(_marks(literal(1), agent_sessions.c.scope_id, agent_sessions.c.id, literal(0),
                           topics=topics, hidden=hidden))
    if not arms:
        return {}, {}

    stmt = arms[0] if len(arms) == 1 else union_all(*arms)
    by_scope: dict[str, int] = {}
    raw_by_session: dict[str, int] = {}
    for is_catalog, scope_id, session_id, count in conn.execute(stmt).all():
        if not count and marked_unread is not None:
            marked_unread.append(session_id)
        if not count and session_id in raw_by_session:
            continue
        cnt = int(count or 1)
        if is_catalog and scope_id is not None and (
            allowed_scope_set is None or scope_id in allowed_scope_set
        ):
            by_scope[scope_id] = by_scope.get(scope_id, 0) + cnt
        if session_id is not None:
            raw_by_session[session_id] = raw_by_session.get(session_id, 0) + cnt

    if allowed_scope_ids is None or not raw_by_session:
        return by_scope, raw_by_session

    assert allowed_scope_set is not None
    visible_bots = visible_bot_session_ids(conn) if include_visible_bots else set()
    candidate_ids = sorted(raw_by_session)
    readable_ids: set[str] = set()
    for offset in range(0, len(candidate_ids), _READABLE_SESSION_CHUNK_SIZE):
        chunk = candidate_ids[offset : offset + _READABLE_SESSION_CHUNK_SIZE]
        for row in conn.execute(
            select(
                agent_sessions.c.id,
                agent_sessions.c.scope_id,
                agent_sessions.c.status,
                agent_sessions.c.visibility,
            ).where(agent_sessions.c.id.in_(chunk))
        ):
            if (
                row.status is not None
                and row.status != "archived"
                and row.visibility in _visibilities(topics)
                and (
                    (row.scope_id is not None and row.scope_id in allowed_scope_set)
                    or row.id in visible_bots or (topics and row.visibility == "topic")
                )
            ):
                readable_ids.add(row.id)
    by_session = {
        session_id: count
        for session_id, count in raw_by_session.items()
        if session_id in readable_ids
    }
    if marked_unread is not None:
        marked_unread[:] = [sid for sid in marked_unread if sid in by_session]
    return by_scope, by_session


@archive_reads.session
@context_visibility.masked
def session_unread_summary(
    conn: Connection,
    session_id: str,
    *,
    _mask=None,
    topics=False,
    platform: Optional[str] = None,
    scope_ids: Optional[Iterable[str]] = None,
    include_visible_bots: bool = False,
    hidden_session_ids: Optional[Iterable[str]] = None,
) -> dict[str, Any]:
    """Return ``{"unread_count": int, "first_unread_message_id": str | None}`` for one Session.

    Uses the same unread predicates, platform filter, archive/visibility
    exclusions and reader rules as the Session badge. Restrict the jump
    target and its count to the current conversation, not Inbox history.
    ``first_unread_message_id`` is the earliest unread message in transcript
    order (``(transcript_order_value(), id)``), even when it lies outside the
    loaded tail window.
    """

    empty = {"unread_count": 0, "first_unread_message_id": None}
    if not session_id or session_id in _hidden_ids(hidden_session_ids):
        return empty

    # Check this Session once in the masked snapshot. An unrestricted reader
    # can see legacy orphans, but restricted reads require a matching Session.
    from storage.agent_session_rows import (
        BOT_SESSION_METADATA_VALUE,
        MAIN_SESSION_METADATA_KEY,
        decode_metadata_object,
        is_bot_session,
        is_bot_session_id,
    )

    readable_sessions = _readable_session_filter(conn, scope_ids, include_visible_bots, topics)
    lookup = select(
        agent_sessions.c.status,
        agent_sessions.c.visibility,
        agent_sessions.c.metadata_json,
    ).where(agent_sessions.c.id == session_id)
    if readable_sessions is not None:
        lookup = lookup.where(readable_sessions)
    session = conn.execute(lookup).one_or_none()
    if session is None:
        if readable_sessions is not None:
            return empty
    elif session.status == "archived" or session.visibility not in _visibilities(topics):
        return empty

    only_session_is_bot = is_bot_session_id(session_id) or (
        session is not None
        and decode_metadata_object(session.metadata_json).get(MAIN_SESSION_METADATA_KEY)
        == BOT_SESSION_METADATA_VALUE
        and is_bot_session(conn, session_id)
    )

    base_filters = [
        messages.c.session_id == session_id,
        *context_visibility.visible(_mask, messages),
        _unread_platform_filter(platform),
    ]

    order_value = _history_order(_mask, session_id)
    total = 0
    first_key: tuple[str, str] | None = None
    first_id: str | None = None

    for predicate in unread_message_predicates(session_id, only_session_is_bot=only_session_is_bot):
        count = int(
            conn.execute(
                select(func.count()).select_from(messages).where(*base_filters, predicate)
            ).scalar_one()
        )
        if count <= 0:
            continue
        total += count
        row = conn.execute(
            select(messages.c.id, order_value.label("order_value"))
            .where(*base_filters, predicate)
            .order_by(order_value.asc(), messages.c.id.asc())
            .limit(1)
        ).first()
        if row is not None:
            candidate_key = (str(row.order_value or ""), str(row.id))
            if first_key is None or candidate_key < first_key:
                first_key = candidate_key
                first_id = str(row.id)

    return {
        "unread_count": total,
        "first_unread_message_id": first_id if total > 0 else None,
    }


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
        platform=platform, include_marks=True,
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
            platform=platform, include_marks=True,
            scope_ids=scope_ids,
            hidden_session_ids=hidden_session_ids,
        ).values()
    )


def _supports_materialized_cte(conn: Any) -> bool:
    """True when the connected SQLite library supports ``WITH ... AS MATERIALIZED`` (3.35+)."""
    dialect = getattr(conn, "dialect", None)
    if dialect is not None and getattr(dialect, "name", None) != "sqlite":
        return False
    version = getattr(dialect, "server_version_info", None)
    if isinstance(version, tuple) and version:
        return version >= (3, 35, 0)
    return sqlite3.sqlite_version_info >= (3, 35, 0)


def _staged_cte(stmt: Any, name: str, *, materialized: bool) -> Any:
    cte = stmt.cte(name)
    return cte.prefix_with("MATERIALIZED") if materialized else cte


# inboxActivity is also the predicate of a shipped index that includes
# machine work. Keep that index for resolving the message at an exact stamp.
_VISIBLE_REPLY_TYPES = tuple(t for t in _INBOX_PREVIEW_TYPES if spec_for(t)['render'] != 'harness')
_VISIBLE_INPUT_TYPES = tuple(t for t in TRANSCRIPT_TYPES if spec_for(t)['render'] in ('user', 'annotation'))
# Maximum platform-wide rows of a sparse type (vault detail or annotation) for
# which list_inbox_sessions materializes a one-pass CTE instead of session-keyed
# probes; above this bound (checked via a covering OFFSET probe) it stays
# session-keyed so unrelated archived history cannot slow inbox loading.
_INBOX_TYPE_CTE_CAP = 1024


def _inbox_message(msg, session_id, platform):
    from storage.message_deliveries import TOPIC_INPUT

    # Every caller restricts type to catalog sets excluding topic_removed.
    # Repeating that test here would fault in each message's table page.
    where = and_(msg.c.session_id == session_id, msg.c.id.not_like(TOPIC_INPUT + '%'),
                 msg.c.id.not_like(BOT_PROFILE_ID_PREFIX + '%'), exclude_context_facts(msg.c.id))
    return where if platform is None else and_(where, msg.c.platform == platform)


def _latest_message_value(session_id, platform, column_name=None, *, at=None, detail_rooms=None):
    msg = messages.alias()
    stamp = transcript_order_value(msg)
    types = _INBOX_PREVIEW_TYPES if at is None else INBOX_ACTIVITY_TYPES
    # Only code-owned catalog values are literal: parameterized IN lists
    # don't imply SQLite's partial indexes.
    query = select(stamp if column_name is None else msg.c[column_name]).where(
        _inbox_message(msg, session_id, platform),
        msg.c.type.in_(bindparam('type', types, expanding=True, literal_execute=True, unique=True)),
    ).order_by(stamp.desc(), msg.c.id.desc()).limit(1).correlate(session_id.table)
    if column_name is None:
        details = tuple(t for t in _INBOX_PREVIEW_TYPES if t in DETAIL_TYPES)
        if details:
            # The reply index stores stamp and id but not type. One covering
            # existence probe by Session and type, independent of platform history.
            # CASE is lazy: on a miss no message table page is needed.
            other = messages.alias('detail_rooms')
            session_has_detail = select(1).where(
                other.c.session_id == session_id, other.c.type.in_(details)
            ).correlate(session_id.table).exists()
            if detail_rooms is not None:
                rooms_cte, rooms_under_cap = detail_rooms
                has_detail = case(
                    (rooms_under_cap, session_id.in_(select(rooms_cte.c.session_id))),
                    else_=session_has_detail,
                )
            else:
                has_detail = session_has_detail
            query = query.where(case((has_detail, msg.c.type.not_in(details)), else_=True))
    if at is not None:
        # Stamp is fixed. Ordering by it again makes SQLite sort ties in a temp tree.
        query = query.where(stamp == at, msg.c.type.in_(_VISIBLE_REPLY_TYPES + _VISIBLE_INPUT_TYPES))
        query = query.order_by(None).order_by(msg.c.id.desc())
    return query.scalar_subquery()


def visible_message_at(session_id, platform='avibe', *, preview_at=None, annotations=None):
    """Transcript acceptance of the last word in this room, or NULL."""
    msg = messages.alias('clock_input')
    stamp = transcript_order_value(msg)
    # Keep platform as a filter, not a seek key: after ANALYZE SQLite
    # otherwise reads every annotation on the platform once per Session.
    where = _inbox_message(msg, session_id, None)
    if platform is not None:
        where = and_(where, literal_column('+clock_input.platform') == platform)
    # Ordinary user input has no read stamp. Pin the three leading keys of
    # ix_messages_mark_read, skipping steps and machine input altogether.
    user = and_(where, msg.c.author == 'user', literal_column('+clock_input.type').in_(_VISIBLE_INPUT_TYPES))
    latest = select(stamp).where(user, msg.c.read_at.is_(None))
    if preview_at is None:
        preview_at = _latest_message_value(session_id, platform)
    else:
        # Inbox already admitted this Session by a non-null preview.
        latest = latest.where(stamp > preview_at)
    latest = latest.order_by(stamp.desc()).limit(1)
    # The generic append and delivery snapshot paths can carry read_at.
    # Annotations are two-way and may also be authored by the harness.
    # Don't let SQLite optimize MAX into a walk of the full transcript index.
    # Aggregate only the Session's stamped user rows or its annotations.
    newest = func.max(func.nullif(stamp, ''))
    stamped = select(newest).where(user, msg.c.read_at.is_not(None))
    session_notes = select(newest).where(where, msg.c.type == ANNOTATION_TYPE).correlate(session_id.table).scalar_subquery()
    if annotations is not None:
        notes_cte, notes_under_cap = annotations
        notes_expr = case(
            (
                notes_under_cap,
                select(func.max(notes_cte.c.note_at))
                .where(notes_cte.c.session_id == session_id)
                .correlate(session_id.table)
                .scalar_subquery(),
            ),
            else_=session_notes,
        )
    else:
        notes_expr = session_notes
    clocks = [
        preview_at,
        *(q.correlate(session_id.table).scalar_subquery() for q in (latest, stamped)),
        notes_expr,
    ]
    return func.nullif(func.max(*(func.coalesce(value, '') for value in clocks)), '')


def _previous_preview(session_id, preview_msg, platform, *, visible=False):
    # Only a withdrawn winner needs a second index seek. LIMIT before the JSON
    # filter: even an arbitrarily long run of withdrawals costs at most 20 rows.
    older = messages.alias()
    stamp = transcript_order_value(older)
    candidates = select(older, stamp.label('at')).where(
        older.c.session_id == session_id,
        older.c.id.not_like(BOT_PROFILE_ID_PREFIX + "%"),
        _in_chat(older), older.c.type.in_(bindparam('preview_types', _INBOX_PREVIEW_TYPES, expanding=True, literal_execute=True)),
    ).correlate(session_id.table)
    if platform is not None:
        candidates = candidates.where(older.c.platform == platform)
    if visible:
        candidates = candidates.where(older.c.type.not_in(DETAIL_TYPES))
    prior = candidates.order_by(stamp.desc(), older.c.id.desc()).offset(1).limit(20).subquery()

    def withdrawn(body):
        return case((func.json_valid(body), func.json_extract(body, '$.withdrawn')))

    if visible:
        value = func.json_object(*(item for col in messages.c for item in (col.name, prior.c[col.name])))
    else:
        value = func.json_array(prior.c.id, prior.c.type, prior.c.content_text, prior.c.content_json,
                                prior.c.at, prior.c.metadata_json)
    predecessor = select(value).where(withdrawn(prior.c.content_json).is_not(1)).limit(1).scalar_subquery()
    # Distinguish a skipped probe (NULL) from an exhausted window (empty array).
    return case((preview_msg.c.content_text == '', case((withdrawn(preview_msg.c.content_json) == 1,
                                                             func.coalesce(predecessor, '[]')))))


def with_last_message(query, session_id, at, *, platform='avibe'):
    """Break ties once at the visible clock, only for page winners."""
    last = messages.alias('last_word')
    mid = _latest_message_value(session_id, platform, 'id', at=at)
    c = last.c
    return query.outerjoin_from(session_id.table, last, c.id == mid).add_columns(
        _previous_preview(session_id, last, platform, visible=True).label('previous_word'),
        *(col.label('word_' + col.name) for col in c),
        c.author.label('last_author'),
    )


def _notice_text(conn, sid, mid, metadata, text):
    from storage import quota_notices

    live = quota_notices.display_wait(conn, sid, timed=False)
    if live is None:
        return text
    return live.get(mid) or quota_notices.plain_text(conn, sid, mid, _parse_json_dict(metadata)) or text


def row_sentences(conn, rows, context, *, cards=None, resolve_mentions=True, revisions=None):
    """Project only display fields. A broker card has no reader and no speaker."""
    from core.mention_resolution import render_mentions_as_text
    from storage import sender_identity, topic_summary
    from vibe.authorization import manages

    lines, writers, coordinates = {}, {}, {}
    previews = {card['session_id']: card for card in cards or ()}
    # The joined winners and bounded withdrawal predecessors already form
    # one transcript window. No second message lookup per chat.
    records = []
    for row in rows:
        if row['previous_word'] is not None:
            previous = json.loads(row['previous_word'])
            if previous:
                records.append(previous)
        elif row['word_id']:
            records.append({col.name: row['word_' + col.name] for col in messages.c})
    if records:
        with context_visibility.scope(conn) as mask:
            # The same membership check as visible_message in a history
            # window. Never fall back to the independent Inbox preview.
            if mask:
                records = [r for r in records if mask.message(r['session_id'], r['id'], r['context_seq'])]
    payloads = _transcript_payloads(conn, records, context, revisions=revisions or revision_display.Projection(conn, context),
                                    include_local_error_detail=manages(context))
    for record, message in zip(records, payloads):
        mid, sid, kind = message['id'], message['session_id'], message['type']
        text = message['text']
        body = message['content'] if isinstance(message['content'], dict) else {}
        words = _strip_find_result_footer(text, body) if isinstance(text, str) else ''
        lines[sid] = topic_summary.message_lines(words, kind, body)
        annotation = body.get('annotation')
        person = (isinstance(annotation, dict) and annotation.get('direction') == 'user'
                  if kind == ANNOTATION_TYPE else kind == 'user' and message['author'] == 'user')
        if context and person:
            metadata = _parse_json_dict(record['metadata_json'])
            key = message.get('author_id')
            if kind == ANNOTATION_TYPE:
                from storage.resource_access_service import RESOURCE_USER_CONTEXT_METADATA_KEY

                # Show stamps every remote writer, including public editors.
                # Its harness author id is the event, not a person's subject.
                if (RESOURCE_USER_CONTEXT_METADATA_KEY not in metadata and metadata.get('show_event_id')
                        and metadata.get('author') == {'kind': 'local'}):
                    key = 'local'
            writers[sid] = key, metadata
        coordinates[sid] = {'message_id': mid, 'at': message['delivered_at'] or message['created_at']}
        revision = _parse_json_dict(record['content_json']).get('revision') if manages(context) else None
        if type(revision) is int and revision > 0:
            coordinates[sid]['revision'] = revision

    known = topic_summary.resolve_names(conn if resolve_mentions else None, lines.values(), context,
                                        previews=[v['preview_text'] for v in previews.values() if isinstance(v['preview_text'], str)])
    speakers = sender_identity.row_speakers(conn, writers, context)
    sentences = {}
    for sid, candidates in lines.items():
        summary = topic_summary.for_reader(candidates, known)
        if summary and sid in speakers:
            summary['speaker'] = speakers[sid]
        if summary:
            sentences[sid] = {**summary, **coordinates[sid]}
        if sid in previews:
            previews[sid]['summary'] = summary
    for card in previews.values():
        card.setdefault('summary', None)
        if card['preview_text'] and not known.is_empty():
            card['preview_text'] = render_mentions_as_text(card['preview_text'], known)
    return sentences


def list_inbox_sessions(
    conn: Connection,
    *,
    topics=False,
    platform: Optional[str] = "avibe",
    unread_only: bool = False,
    limit: int = 30,
    before: Optional[str] = None,
    only_session: Optional[str] = None,
    scope_ids: Optional[Iterable[str]] = None,
    include_visible_bots: bool = False,
    hidden_session_ids: Optional[Iterable[str]] = None,
    category: Optional[str] = None,
    authorization_context: AuthorizationContext | Mapping[str, Any] | None = None,
    resolve_mentions: bool = False,
    include_sentence: bool = False,
    unread_by_session: Mapping[str, int] | None = None,
) -> dict[str, Any]:
    """Per-session ("Slack-like") inbox feed.

    Bot Sessions have no scope and belong in the feed like any other conversation; ``hidden_session_ids`` names
    the ones this reader may not see (``core.bots.hidden_bot_session_ids``).

    One row per session that has at least one agent reply. Sorted by the
    session's last visible message, descending. The preview text is the
    session's latest *agent* reply (distinct from the sort key).

    Keyset pagination via ``before`` (an opaque ``"<last_activity_at>|<session_id>"``
    cursor returned as ``next_cursor``, only when a further row exists).
    """

    readable_sessions = _readable_session_filter(conn, scope_ids, include_visible_bots)

    normalized_category = normalize_category(category)
    bot_session_predicate = current_bot_session_predicate(agent_sessions.c.id)

    def _unread_count_expr(session_id_column) -> Any:
        # A post-commit card publisher may be on an autocommit connection. Its
        # preview and count must come from one statement, not two snapshots.
        probes = []
        for predicate in unread_message_predicates():
            probe = select(func.count()).where(messages.c.session_id == session_id_column, predicate)
            if platform is not None:
                probe = probe.where(messages.c.platform == platform)
            probes.append(probe.correlate(session_id_column.table).scalar_subquery())
        count = sum(probes, literal(0))
        return func.max(count, agent_sessions.c.marked_unread_at.is_not(None)) if platform in (None, "avibe") else count

    hidden = _hidden_ids(hidden_session_ids)
    if unread_by_session is not None and unread_only and not unread_by_session:
        return {"sessions": [], "next_cursor": None}

    effective_limit = min(max(int(limit), 1), 100)
    cursor_at, _, cursor_session = before.partition("|") if before else ("", "", "")
    has_cursor = bool(cursor_at and cursor_session)
    use_materialized = _supports_materialized_cte(conn)

    # Archived sessions are hidden everywhere — keep them out of the inbox feed too.
    # Visibility is the ADMISSION list, not "foreground": the runtime's
    # workspace-notifications row is ``system`` — deliberately absent from every
    # ordinary session list — and the inbox is the surface it is delivered on, so
    # excluding it here would hide the notice this session exists to show while the
    # notice was still recorded as sent. ``background`` remains excluded (it also
    # sets ``suppress_delivery``).
    #
    # Stage 1 (candidates): probe only the small preview partial index (index-only,
    # zero messages-table lookups) so sessions without a preview are eliminated
    # before touching the much larger activity index or per-row display fields.
    # For multi-session platform feeds, pre-compute the tiny sets of detail rooms
    # (vault) and annotations once via ``(platform, type)`` instead of probing
    # ``ix_messages_session_type_created_id`` once per visible Session.
    detail_rooms_guard = None
    annotations_guard = None
    narrow_session_set = only_session is not None or (unread_only and unread_by_session is not None)
    # Only materialize platform-wide detail-room / annotation CTEs on unscoped
    # multi-session feeds when the platform-wide row count for that type is
    # bounded, guarded inside the same single SQL statement by a covering
    # ``OFFSET _INBOX_TYPE_CTE_CAP LIMIT 1`` non-correlated existence probe.
    # Scoped feeds and databases exceeding the cap stay session-keyed so
    # unrelated archived or out-of-scope rows never slow down inbox loading.
    allow_type_ctes = not narrow_session_set and readable_sessions is None and platform is not None

    def _under_type_cap(msg_types: tuple[str, ...]):
        probe_msg = messages.alias()
        type_filter = (
            probe_msg.c.type.in_(msg_types)
            if len(msg_types) > 1 or msg_types != (ANNOTATION_TYPE,)
            else probe_msg.c.type == ANNOTATION_TYPE
        )
        return ~select(literal(1)).where(
            probe_msg.c.platform == platform,
            type_filter,
        ).offset(_INBOX_TYPE_CTE_CAP).limit(1).exists()

    if allow_type_ctes:
        details = tuple(t for t in _INBOX_PREVIEW_TYPES if t in DETAIL_TYPES)
        if details:
            detail_under_cap = _under_type_cap(details)
            detail_guard = (
                select(literal(1).label("ok"))
                .where(detail_under_cap)
                .limit(1)
                .subquery("inbox_detail_guard")
            )
            detail_msg = messages.alias("inbox_detail_rooms")
            detail_rooms_cte = _staged_cte(
                select(detail_msg.c.session_id.label("session_id"))
                .select_from(detail_guard.join(detail_msg, literal(True)))
                .where(
                    detail_msg.c.platform == platform,
                    detail_msg.c.type.in_(details),
                    literal_column("+inbox_detail_rooms.session_id").is_not(None),
                ),
                "inbox_detail_rooms",
                materialized=use_materialized,
            )
            detail_rooms_guard = (detail_rooms_cte, detail_under_cap)

    filter_unread_in_sql = unread_only and unread_by_session is None
    candidate_columns: list[Any] = [
        agent_sessions.c.id.label("session_id"),
        _latest_message_value(
            agent_sessions.c.id, platform, detail_rooms=detail_rooms_guard
        ).label("preview_stamp"),
    ]
    if filter_unread_in_sql:
        candidate_columns.append(_unread_count_expr(agent_sessions.c.id).label("unread_count"))

    # Keeping Stage 1 to covering columns (id, status, visibility, scope_id)
    # lets SQLite scan ``ix_agent_sessions_scope_status_visibility_activity``
    # without fetching full ``agent_sessions`` rows for sessions that miss the
    # page; Stage 3 already joins ``agent_sessions`` by primary key for winners.
    visibility_filter = (
        literal_column("+agent_sessions.visibility").in_(_visibilities(topics))
        if not narrow_session_set
        else agent_sessions.c.visibility.in_(_visibilities(topics))
    )
    candidates_stmt = select(*candidate_columns).where(
        agent_sessions.c.status != "archived",
        visibility_filter,
    )
    if only_session:
        candidates_stmt = candidates_stmt.where(agent_sessions.c.id == only_session)
    if readable_sessions is not None:
        candidates_stmt = candidates_stmt.where(readable_sessions)
    if normalized_category == CATEGORY_BOT:
        candidates_stmt = candidates_stmt.where(bot_session_predicate)
    elif normalized_category == CATEGORY_SESSION:
        candidates_stmt = candidates_stmt.where(~bot_session_predicate)
    if hidden:
        candidates_stmt = candidates_stmt.where(agent_sessions.c.id.not_in(hidden))
    if unread_only and unread_by_session is not None:
        # One binding even when there are more unread Sessions than SQLite's
        # variable limit. Filter before preview/activity probes and LIMIT so the
        # cursor remains exact and only unread sessions are probed.
        ids = func.json_each(json.dumps(list(unread_by_session))).table_valued("value")
        candidates_stmt = candidates_stmt.where(agent_sessions.c.id.in_(select(ids.c.value)))

    candidates_cte = _staged_cte(
        candidates_stmt, "inbox_candidates", materialized=use_materialized
    )

    # Stage 2 (ranking): only sessions with a preview compute last_activity_at
    # and take the top limit + 1 rows.
    # One row past the page says whether another page exists. Without it a page the
    # feed fills exactly would carry a cursor to an empty page, and the Inbox would
    # offer a "Load more" that finds nothing.
    eligible_where = [candidates_cte.c.preview_stamp.is_not(None)]
    if filter_unread_in_sql:
        eligible_where.append(candidates_cte.c.unread_count > 0)

    if allow_type_ctes:
        from storage.message_deliveries import TOPIC_INPUT

        annot_under_cap = _under_type_cap((ANNOTATION_TYPE,))
        annot_guard = (
            select(literal(1).label("ok"))
            .where(annot_under_cap)
            .limit(1)
            .subquery("inbox_notes_guard")
        )
        annot_msg = messages.alias("inbox_notes")
        annot_stamp = transcript_order_value(annot_msg)
        eligible_session_ids = select(candidates_cte.c.session_id).where(*eligible_where)
        annotations_cte = _staged_cte(
            select(
                annot_msg.c.session_id.label("session_id"),
                func.nullif(annot_stamp, "").label("note_at"),
            )
            .select_from(annot_guard.join(annot_msg, literal(True)))
            .where(
                annot_msg.c.platform == platform,
                annot_msg.c.type == ANNOTATION_TYPE,
                literal_column("+inbox_notes.session_id").is_not(None),
                literal_column("+inbox_notes.session_id").in_(eligible_session_ids),
                annot_msg.c.id.not_like(TOPIC_INPUT + "%"),
                annot_msg.c.id.not_like(BOT_PROFILE_ID_PREFIX + "%"),
                exclude_context_facts(annot_msg.c.id),
            ),
            "inbox_annotations",
            materialized=use_materialized,
        )
        annotations_guard = (annotations_cte, annot_under_cap)

    last_activity_col = visible_message_at(
        candidates_cte.c.session_id,
        platform,
        preview_at=candidates_cte.c.preview_stamp,
        annotations=annotations_guard,
    ).label("last_activity_at")
    ranked_columns: list[Any] = [
        candidates_cte.c.session_id,
        last_activity_col,
    ]
    if filter_unread_in_sql:
        ranked_columns.append(candidates_cte.c.unread_count)

    activity_stmt = select(*ranked_columns).where(*eligible_where)
    if has_cursor:
        activity_cte = _staged_cte(
            activity_stmt, "inbox_activity", materialized=use_materialized
        )
        ranked_stmt = (
            select(activity_cte)
            .where(
                or_(
                    activity_cte.c.last_activity_at < cursor_at,
                    and_(
                        activity_cte.c.last_activity_at == cursor_at,
                        activity_cte.c.session_id < cursor_session,
                    ),
                )
            )
            .order_by(activity_cte.c.last_activity_at.desc(), activity_cte.c.session_id.desc())
            .limit(effective_limit + 1)
        )
    else:
        ranked_stmt = (
            activity_stmt.order_by(
                last_activity_col.desc(), candidates_cte.c.session_id.desc()
            )
            .limit(effective_limit + 1)
        )
    ranked_cte = _staged_cte(ranked_stmt, "inbox_ranked", materialized=use_materialized)

    # Stage 3: only page winners need the Session's identity, scope, author and unread count.
    page = ranked_cte.c
    page_category_expr = (
        literal(normalized_category)
        if normalized_category is not None
        else category_expression(ranked_cte.c.session_id)
    )
    page_columns = [
        ranked_cte,
        agent_sessions.c.title,
        agent_sessions.c.scope_id,
        scopes.c.native_id.label("project_id"),
        scopes.c.display_name.label("project_name"),
        page_category_expr.label("category"),
        agent_sessions.c.agent_backend,
        case((agent_sessions.c.visibility == "topic", agent_sessions.c.metadata_json)).label("topic_metadata"),
    ]
    if not filter_unread_in_sql and unread_by_session is None:
        page_columns.append(_unread_count_expr(page.session_id).label("unread_count"))

    preview_msg = messages.alias()
    fallback = _previous_preview(page.session_id, preview_msg, platform)
    query = (
        select(
            *page_columns,
            preview_msg.c.id.label('preview_id'),
            fallback.label('previous_preview'),
            transcript_order_value(preview_msg).label("preview_at"),
            preview_msg.c.type.label("preview_type"),
            preview_msg.c.content_text.label("preview_text"),
            preview_msg.c.content_json.label("preview_json"),
            case((preview_msg.c.type == NOTIFY_TYPE, preview_msg.c.metadata_json)).label("preview_meta"),
        )
        .select_from(
            ranked_cte.join(preview_msg, preview_msg.c.id == _latest_message_value(page.session_id, platform, 'id'))
            .join(agent_sessions, agent_sessions.c.id == page.session_id)
            .outerjoin(scopes, scopes.c.id == agent_sessions.c.scope_id)
        )
        .order_by(page.last_activity_at.desc(), page.session_id.desc())
    )

    query = with_last_message(query, page.session_id, page.last_activity_at, platform=platform)
    # Reuse Stage 1 itself: scope, visibility, category, hidden and explicit
    # targets must all be enforced before opening a generation or naming it.
    owners = candidates_stmt.with_only_columns(agent_sessions.c.id)
    failed = set()
    with archive_reads.inbox_page(conn, owners, ranked_stmt, effective_limit + 1, only_session, failed):
        result = _inbox_page(conn, query, effective_limit, unread_by_session, authorization_context, resolve_mentions, include_sentence)
        if failed:
            _inbox_unavailable(conn, result, failed, effective_limit, (cursor_at, cursor_session) if has_cursor else None,
                               unread_by_session, unread_only, include_sentence, platform)
        return result


def _inbox_unavailable(conn, result, failed, limit, before, unread, unread_only, include_sentence, platform):
    """A missing preview never removes the authorized room from pagination."""
    s = agent_sessions.c
    missing = select(s.id, s.title, s.scope_id, s.agent_backend, s.last_active_at, s.marked_unread_at,
                     category_expression(s.id), scopes.c.native_id, scopes.c.display_name).select_from(
                         agent_sessions.outerjoin(scopes, scopes.c.id == s.scope_id)).where(s.id.in_(failed))
    # No preview is available to apply the normal Message predicate. Only
    # show cards belonging to this platform, including unscoped Web chats.
    if platform is not None:
        missing = missing.where(func.coalesce(scopes.c.platform, 'avibe') == platform)
    cards = [card for card in result['sessions'] if card['session_id'] not in failed]
    for sid, title, scope, backend, stamp, marked, category, project, name in conn.execute(missing):
        count = unread.get(sid, 0) if unread is not None else int(bool(marked))
        if (before and (stamp, sid) >= before) or (unread_only and not count):
            continue
        cards.append(dict(session_id=sid, title=title, scope_id=scope, project_id=project, project_name=name,
                          agent_backend=backend, category=category, last_activity_at=stamp, last_message_author=None,
                          partner=None, preview_message_id=None, preview_text=None, preview_at=None,
                          unread_count=count, unread=bool(count), archive_unavailable=True,
                          **({'sentence': None} if include_sentence else {})))
    cards.sort(key=lambda card: (card['last_activity_at'], card['session_id']), reverse=True)
    result['sessions'] = cards[:limit]
    if len(cards) > limit or (result['next_cursor'] and cards):
        tail = result['sessions'][-1]
        result['next_cursor'] = f"{tail['last_activity_at']}|{tail['session_id']}"
    archive_reads.report(result, {r['session_id'] for r in result['sessions'] if r.get('archive_unavailable')})


def _inbox_page(conn, query, effective_limit, unread_by_session, authorization_context, resolve_mentions, include_sentence):
    rows = conn.execute(query).mappings().all()
    has_more = len(rows) > effective_limit
    sessions: list[dict[str, Any]] = []
    revisions = revision_display.Projection(conn, authorization_context)
    rows = rows[:effective_limit]
    # Topics inherit their partner's backend, not the inert topic row's placeholder.
    # Resolve only partners on this page, in batches, including for a single live card.
    partners = {row['session_id']: _parse_json_dict(row['topic_metadata']) for row in rows if row['topic_metadata']}
    handles, backends = {}, {}
    if partners:
        from storage.workbench_sessions_service import partner_handles

        agent_ids = {agent for meta in partners.values() if isinstance(agent := meta.get('partner_agent_id'), str)}
        handles = partner_handles(conn, agent_ids)
        backends = visible_bot_backends(conn, agent_ids)
    for row in rows:
        if row['previous_preview'] is not None:
            previous = json.loads(row['previous_preview']) or [None] * 6
            fields = ('preview_id', 'preview_type', 'preview_text', 'preview_json', 'preview_at', 'preview_meta')
            row = dict(row, **dict(zip(fields, previous)))
        preview = row["preview_text"]
        raw_body = row['preview_json'] or ''
        body = _parse_json_dict(raw_body) if not preview or '"result_footer"' in raw_body or '"revision"' in raw_body else {}
        coordinates = {}
        if row['preview_type'] == 'result' and '"revision"' in raw_body:
            coordinates = revisions.take(body, row['session_id'], 'result')
        if row["preview_type"] == NOTIFY_TYPE:
            preview = _notice_text(conn, row['session_id'], row['preview_id'], row['preview_meta'], preview)
        preview = preview or body.get("text") or ""
        unread = unread_by_session.get(row["session_id"], 0) if unread_by_session is not None else row["unread_count"]
        partner = None
        backend = row['agent_backend']
        if meta := partners.get(row['session_id']):
            partner = meta.get('partner')
            if isinstance(agent := meta.get('partner_agent_id'), str):
                partner = handles.get(agent) or partner
                backend = backends.get(agent, backend)
        sessions.append(
            {
                "session_id": row["session_id"],
                "scope_id": row["scope_id"],
                "project_id": row["project_id"],
                "project_name": row["project_name"],
                "title": row["title"],
                "last_activity_at": row["last_activity_at"],
                "last_message_author": row["last_author"],
                "partner": partner,
                "agent_backend": backend,
                **({'message_id': row['preview_id'], **coordinates} if coordinates else {}),
                "preview_message_id": row["preview_id"],
                "preview_text": preview,
                "preview_at": row["preview_at"],
                "unread_count": unread,
                "unread": unread > 0,
                "category": row["category"],
            }
        )

    sentences = row_sentences(conn, rows, authorization_context, cards=sessions, revisions=revisions,
                              resolve_mentions=resolve_mentions or authorization_context is not None)
    if include_sentence:
        for card in sessions:
            card['sentence'] = sentences.get(card['session_id'])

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
    authorization_context=None,
    include_sentence=False,
) -> Optional[dict[str, Any]]:
    """Return one session's inbox row (or None if it has no agent ``result`` /
    terminal ``notify`` yet). Used to build realtime ``inbox.session.updated``
    payloads."""
    topics = is_partner_topic(session_id)
    options = dict(platform=platform, topics=topics, only_session=session_id, limit=1,
                   authorization_context=authorization_context, include_sentence=include_sentence)
    try:
        rows = list_inbox_sessions(conn, **options)["sessions"]
    except DatabaseError as exc:
        # A delivery on a pre-cut registry must still commit. Such registries have no reminders.
        if str(exc.orig) != "no such column: agent_sessions.marked_unread_at":
            raise
        real = unread_counts_by_session(conn, platform=platform, topics=topics, only_session=session_id)
        rows = list_inbox_sessions(conn, **options, unread_by_session=real)["sessions"]
    return rows[0] if rows else None


def mark_session_unread(conn: Connection, session_id: str, *, topics: bool) -> int:
    """After checking the real count under the same write lock, admit only an Inbox card."""
    c = agent_sessions.c
    return conn.execute(update(agent_sessions).where(
        c.id == session_id, c.marked_unread_at.is_(None), c.status != "archived",
        c.visibility.in_(_visibilities(topics)), _latest_message_value(c.id, "avibe").is_not(None),
    ).values(marked_unread_at=_utc_now_iso())).rowcount


def _mark_session_read_filters(
    conn: Connection,
    session_id: str,
    *,
    until_message_id: Optional[str] = None,
) -> tuple[Any, ...]:
    filters: list[Any] = [
        messages.c.session_id == session_id,
        messages.c.author == "agent",
        messages.c.read_at.is_(None),
    ]
    if until_message_id:
        anchor = conn.execute(
            select(transcript_order_value()).where(messages.c.id == until_message_id)
        ).scalar_one_or_none()
        if anchor is not None:
            order_value = transcript_order_value()
            # Explicit <= bound lets SQLite range-seek on the expression key of
            # ix_messages_mark_read before tie-breaking on id <= until_message_id.
            filters.append(order_value <= anchor)
            filters.append(
                or_(
                    order_value < anchor,
                    and_(
                        order_value == anchor,
                        messages.c.id <= until_message_id,
                    ),
                )
            )
    return tuple(filters)


@archive_reads.session
def has_unread_for_mark_read(
    conn: Connection,
    session_id: str,
    *,
    until_message_id: Optional[str] = None,
) -> bool:
    """Return True when :func:`mark_session_read` would update at least one row.

    Shares the exact ``WHERE`` predicate with :func:`mark_session_read` (all
    platforms, all agent message types, and ``until_message_id`` cutoff) via
    covering index ``ix_messages_mark_read`` so callers can skip acquiring a
    SQLite write lock on no-op mark-read requests with identical semantics.
    """

    filters = _mark_session_read_filters(
        conn,
        session_id,
        until_message_id=until_message_id,
    )
    row = conn.execute(
        select(literal(1)).select_from(messages).where(*filters).limit(1)
    ).first()
    return row is not None or conn.scalar(select(agent_sessions.c.marked_unread_at).where(agent_sessions.c.id == session_id)) is not None


_MARK_READ_BATCH_SIZE = 500


def mark_session_read(
    conn: Connection,
    session_id: str,
    *,
    until_message_id: Optional[str] = None,
) -> int:
    """Mark unread agent messages in a session as read, up to ``until_message_id``.

    Returns the number of rows updated. Concurrent writers require a write
    transaction covering both ID selection and stamping (including promotion
    to a different Session or transcript position).
    """

    rehydrate(conn, session_id)
    now = _utc_now_iso()
    filters = _mark_session_read_filters(
        conn,
        session_id,
        until_message_id=until_message_id,
    )
    # A direct UPDATE can walk the whole Session because it changes an
    # indexed key. Seek matching IDs in ix_messages_mark_read, then update
    # by primary key only. Stamped rows drop out of the next batch.
    batch = select(messages.c.id).where(*filters).limit(_MARK_READ_BATCH_SIZE)
    total = 0
    while True:
        ids = conn.execute(batch).scalars().all()
        if not ids:
            break
        result = conn.execute(
            update(messages)
            .where(messages.c.id.in_(ids), messages.c.read_at.is_(None))
            .values(read_at=now, updated_at=now)
        )
        updated = int(result.rowcount or 0)
        total += updated
        if len(ids) < _MARK_READ_BATCH_SIZE or updated == 0:
            break
    if conn.scalar(select(agent_sessions.c.marked_unread_at).where(agent_sessions.c.id == session_id)) is not None:
        conn.execute(update(agent_sessions).where(agent_sessions.c.id == session_id).values(marked_unread_at=None))
        return max(1, total)
    return total


@archive_reads.by_scope
def list_messages_for_inbox_scope(
    conn: Connection,
    scope_id: str,
    *,
    limit: int = 1,
) -> Iterable[dict[str, Any]]:
    """Return the latest N messages for a given scope (for inbox previews)."""

    query = (
        select(messages)
        .where(messages.c.scope_id == scope_id, messages.c.type != 'topic_removed')
        .order_by(transcript_order_value().desc(), messages.c.id.desc())
        .limit(min(max(int(limit), 1), 50))
    )
    revisions = revision_display.Projection(conn)
    rows = [_row_to_payload(dict(row), revisions=revisions) for row in conn.execute(query).mappings().all()]
    room_numbers.attach(conn, rows)
    message_quotes.project(conn, rows)
    return assistant_history.present_message_authors(conn, rows)
