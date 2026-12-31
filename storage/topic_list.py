"""One placement, one unread count per chat. No separate topic index."""
from __future__ import annotations

import base64
from collections import defaultdict
from collections.abc import Collection
import json
from pathlib import Path
import re

from sqlalchemy import and_, case, exists, func, literal, or_, select
from sqlalchemy.engine import Connection

from core.first_prompt import first_prompt_title
from storage import empty_topic, messages_service, project_access_service as access, projects_service
from storage import workbench_sessions_service as sessions
from storage.agent_session_rows import (
    MAIN_BOT_SESSION_ID,
    WORKSPACE_NOTICE_SESSION_ID,
    _bot_handle_column,
    _bot_session_id_column,
    bot_session_id_for_handle,
    is_partner_topic,
    reserve_write_lock,
    visible_bot_session_agent_id,
)
from storage.db import escape_sql_like
from storage.models import agent_sessions, agents, remote_access_authorizations, scopes, scope_settings
from storage.revision_display import Projection
from storage.rooms import person_of
from vibe.authorization import AuthorizationContext


class ListError(Exception):
    def __init__(self, status: int, code: str):
        self.status = status
        self.code = code
        super().__init__(code)


def create(
    conn: Connection,
    context,
    handle: str,
    project_id: str | None,
    *,
    opened_empty: bool = False,
    reuse_empty: bool = False,
    exclude_ids: Collection[str] = (),
) -> dict:
    """An empty topic with a partner. The first words said in it name it."""
    from core.bots import is_valid_handle

    if not access.manages(context):
        raise ListError(403, "forbidden")
    reserve_write_lock(conn)
    partner = bot_session_id_for_handle(conn, handle) if is_valid_handle(handle) else None
    agent = partner and visible_bot_session_agent_id(conn, partner)
    if not agent:
        known = partner and conn.scalar(select(agent_sessions.c.id).where(agent_sessions.c.id == partner))
        raise ListError(409, "bot_unavailable" if known else "unknown_bot")
    if project_id is not None and not access.is_active_project(conn, project_id):
        raise LookupError("project_not_found")
    scope_id = access.project_scope_id(project_id) if project_id is not None else None
    if reuse_empty:
        reused = empty_topic.find_reusable(
            conn, context, scope_id=scope_id, partner_agent_id=agent,
            exclude_ids=exclude_ids, now_iso=sessions._utc_now_iso(),
        )
        if reused is not None:
            return sessions.get_session(conn, reused, authorization_context=context)
    sid = sessions.create_partner_topic(
        conn,
        agent_id=agent,
        title="",
        project_id=project_id,
        opened_from=None,
        opened_empty_by=empty_topic.creator_key(context) if (opened_empty or reuse_empty) else None,
    )
    session = sessions.get_session(conn, sid, authorization_context=context)
    if opened_empty or reuse_empty:
        empty_topic.record_opened_empty(conn, context, session, partner_agent_id=agent)
    return session


#: A file named by a camera, a scanner or a screenshot says nothing about the subject.
_UNTELLING_FILE = re.compile(r"(?i)(?:image|img|photo|file|screenshot|screen shot|dsc)?[0-9_. ()-]*")


def given_title(conn: Connection, topic: str) -> str | None:
    """The title somebody gave it, the owner or the partner. Not the first words that stand for one until then."""
    title, source = conn.exec_driver_sql("SELECT title, json_extract(metadata_json,'$.title_source') FROM agent_sessions WHERE id=?",
                                         (topic,)).first() or (None, None)
    return title if source in sessions.DELIBERATE_TITLE_SOURCES else None


def put_away(conn: Connection, topics: list[str]) -> list[dict]:
    """Those of these topics that are archived: by whom and when, as far as it was written down.

    ``restorable``: its partner can bring it back now. In an archived Project it cannot.
    """
    c = agent_sessions.c
    rows = conn.execute(select(c.id, c.metadata_json).where(
        c.id.in_(topics), c.visibility == "topic", c.status == "archived")).all() if topics else []
    facts = {sid: (sessions._load_metadata(raw), sessions._load_metadata(raw).get("archived") or {}) for sid, raw in rows}
    handles = sessions.partner_handles(conn, {meta.get("partner_agent_id") for meta, _ in facts.values()})
    projects = {sid: access.get_session_project_id(conn, sid) for sid in facts}
    shut = {sid: bool(pid) and not access.is_active_project(conn, pid) for sid, pid in projects.items()}
    return [{"address": sid, "at": fact.get("at"),
             "by": handles.get(meta.get("partner_agent_id")) if fact.get("by") == "partner" else fact.get("by"),
             "restorable": not shut[sid], "project_archived": shut[sid]}
            for sid, (meta, fact) in sorted(facts.items(), key=lambda item: topics.index(item[0]))]


def put_away_for(conn: Connection, context, topics: list[str]) -> list[dict]:
    """The same, only while topics are on, and to a Turn of somebody who can bring one back."""
    return put_away(conn, topics) if access.can_read_partner_topic(conn, context) else []


def named_put_away(conn: Connection, context, sender: str | None, text: str) -> list[dict]:
    """The archived topics a message links to. He may have put one away since its partner last looked."""
    from core.mention_resolution import extract_mention_candidates

    named = extract_mention_candidates(text, include_bare_sessions=False)[0]
    return [{**topic, "restorable": topic["restorable"] and bool(sender) and person_of(conn, topic["address"]) == sender}
            for topic in put_away_for(conn, context, [sid for sid in named if is_partner_topic(sid)])]


def title_from_first_words(conn: Connection, session: dict, text: str, files: list[dict]) -> bool:
    """Show its first words, or a telling file, for an untitled topic. The partner is asked for a name until it has one."""
    if session["title"] or (session.get("metadata") or {}).get("title_source"):
        return False
    from core.mention_resolution import (
        extract_mail_mention_addresses,
        extract_mention_candidates,
        omit_mention_markers,
        render_mentions_as_text,
        resolve_mentions_in_conn,
    )

    # ``@<bot:x>`` by its name; ``@<mail:x>`` by its address alone. Never a private friend
    # nickname or the title of another chat: this name is kept, and read by a whole Project,
    # while that chat or Contact may be closed to it, now or later.
    handles = extract_mention_candidates(text)[1]
    mail_addrs = extract_mail_mention_addresses(text)
    anybody = AuthorizationContext(instance_role="viewer", is_remote=True)
    text = omit_mention_markers(render_mentions_as_text(
        text,
        resolve_mentions_in_conn(
            conn,
            bot_handles=handles,
            mail_addresses=mail_addrs,
            authorization_context=anybody,
        ),
    ))
    lines = [text.strip(), *(stem for item in files if (stem := Path(str(item.get("name") or "")).stem.strip())
                             and not _UNTELLING_FILE.fullmatch(stem))]
    title = next((first_prompt_title(line.splitlines()[0].strip()) for line in lines if line), "")
    c = agent_sessions.c
    conn.execute(agent_sessions.update().where(c.id == session["id"]).values(
        {"title": title} if title else {"metadata_json": func.json_set(c.metadata_json, "$.title_source", "derived_first_prompt")}))
    return bool(title)


def _limit(raw: str) -> int:
    if not raw.isascii() or not raw.isdigit() or len(raw) > 3 or int(raw) < 1:
        raise ListError(400, "invalid_limit")
    return min(int(raw), 200)


def _cursor(place: str, raw: str | None) -> tuple | None:
    if raw is None:
        return None
    try:
        if len(raw) > 2048:
            raise ValueError
        stored_place, pin, at, sid = json.loads(base64.b64decode(raw, altchars=b"-_", validate=True))
        if (stored_place == place and type(pin) is int and pin in (0, 1)
                and isinstance(at, str) and isinstance(sid, str)):
            return pin, at, sid
    except (ValueError, TypeError, RecursionError):
        pass
    raise ListError(400, "invalid_cursor")


def _page(keys: list[tuple], counts: dict, place: str, limit: int, cursor: tuple | None = None) -> dict:
    # The cursor is the key as returned. Never resolve a moved, repinned or
    # deleted boundary again. Count only the tail, not the preceding pages.
    remaining = sorted((k for k in keys if cursor is None or k < cursor), reverse=True)
    next_key = None
    if len(remaining) > limit:
        data = json.dumps([place, *remaining[limit - 1]]).encode()
        next_key = base64.urlsafe_b64encode(data).decode()
    return {"rows": [key[-1] for key in remaining[:limit]], "next": next_key,
            "unread_rest": sum(counts.get(key[-1], 0) for key in remaining[limit:])}


def _sorted_at():
    # Rows are ranked by these texts, and by the page as times: a chat's whole second and a message's fraction of it must
    # agree, or an empty chat stands in the first page here and at the end of the list there.
    created = agent_sessions.c.created_at
    created = func.replace(created, 'Z', case((created.like('%.%'), 'Z'), else_='.000000Z'))
    return func.coalesce(messages_service.visible_message_at(agent_sessions.c.id), created).label('sorted_at')


def _rows(conn: Connection, ids: list[str], counts: dict, context: AuthorizationContext, stamps: dict) -> dict:
    """Hydrate only winners, including the ordinary Workbench assistant and quota projections."""
    if not ids:
        return {}
    page = func.json_each(json.dumps({sid: stamps[sid] for sid in ids})).table_valued('key', 'value')
    query = select(agent_sessions).select_from(page.join(agent_sessions, agent_sessions.c.id == page.c.key))
    rows = conn.execute(messages_service.with_last_message(query, page.c.key, page.c.value)).mappings().all()
    payloads = sessions._session_payloads(conn, rows, include_local_details=context.has_role("member"), context=context)
    sentences = messages_service.row_sentences(conn, rows, context)
    for payload, row in zip(payloads, rows):
        editable = context.has_role("member")
        payload.update(partner=payload.get("partner"), sentence=sentences.get(row["id"]), sorted_at=stamps[row['id']],
                       unread=counts.get(row["id"], 0),
                       capabilities={"can_chat": editable,
                                     "can_move": editable, "can_edit": editable})
    return {p["id"]: p for p in payloads}


def _eligible(conn, context=None):
    c = agent_sessions.c
    return (c.status == "active", access.chat_visibility_sql(context, archived=False),
            c.id != WORKSPACE_NOTICE_SESSION_ID, sessions._not_bot_session(conn))


def _places(context, project_ids):
    places = [access.project_scope_id(pid) for pid in project_ids]
    test = agent_sessions.c.scope_id.in_(places)
    if context.can_manage_instance:
        test = or_(test, agent_sessions.c.scope_id.is_(None))
    return test


def listed_topics(conn: Connection, context: AuthorizationContext):
    """Active partner rooms visible on this reader's topic list, before pagination."""
    projects = projects_service.list_projects(conn, authorization_context=context)
    return (agent_sessions.c.visibility == "topic") & _places(context, [p["id"] for p in projects]) & and_(*_eligible(conn, context))


#: Default row count returned for root topics when ``open=root:...`` is omitted.
DEFAULT_ROOT_ROWS = 8


def snapshot(conn: Connection, context: AuthorizationContext, *, opened=(), place=None, limit="30", cursor=None) -> dict:
    projects = projects_service.list_projects(conn, navigation_order=True, authorization_context=context)
    available = {p["id"] for p in projects}
    if place is None:
        wanted = {"root": DEFAULT_ROOT_ROWS}
        for spec in opened:
            pid, _, raw = spec.rpartition(":")
            if not pid:
                raise ListError(400, "invalid_open")
            if pid in available or pid == "root":
                wanted[pid] = _limit(raw)
    else:
        if place not in available and not (place == "root" and context.can_manage_instance):
            raise ListError(404, "not_found")
        wanted = {place: _limit(limit)}
    # Keep only cheap sort keys for counts and unread placement; never fetch
    # closed chats' metadata, message bodies or assistant details.
    c = agent_sessions.c
    eligible = _places(context, available) if place is None else (
        c.scope_id.is_(None) if place == "root" else c.scope_id == access.project_scope_id(place)
    )
    keys = defaultdict(list)
    counts = messages_service.unread_counts_by_session(conn, platform="avibe", include_marks=True, topics=access.manages(context))
    unread_projects = {}
    totals = defaultdict(int)
    stamps = {}
    for sid, scope, pin, at in conn.execute(select(c.id, c.scope_id, c.pinned, _sorted_at()).where(
        eligible, *_eligible(conn, context),
    )):
        pid = access.project_id_from_scope_id(scope)
        group = pid or "root"
        stamps[sid] = at
        keys[group].append((int(pin), at, sid))
        if sid in counts:
            unread_projects[sid] = pid
            totals[group] += counts[sid]
    pages = {pid: _page(keys[pid], counts, pid, size, _cursor(pid, cursor)) for pid, size in wanted.items()}
    rows = _rows(conn, [sid for p in pages.values() for sid in p["rows"]], counts, context, stamps)
    for page in pages.values():
        page["rows"] = [rows[sid] for sid in page["rows"]]
    if place is not None:
        return dict(pages[place], total=len(keys[place]), unread=totals[place])
    for project in projects:
        pid = project["id"]
        project.update(total=len(keys[pid]), unread=totals[pid])
    root = dict(pages.pop("root"), total=len(keys["root"]), unread=totals["root"])
    return {"root": root, "projects": projects, "open": pages, "unread_projects": unread_projects}


def partner_page(conn: Connection, context: AuthorizationContext, handle: str, *, limit="3", cursor=None) -> dict:
    """One partner's newest readable topics, across places. Pins belong to the places."""
    from core.bots import is_valid_handle

    size = _limit(limit)
    place = f"partner:{handle}"
    boundary = _cursor(place, cursor)
    agent = visible_bot_session_agent_id(conn, bot_session_id_for_handle(conn, handle)) if is_valid_handle(handle) else None
    if not agent:
        return {"rows": [], "next": None}

    c = agent_sessions.c
    partner = case((func.json_valid(c.metadata_json), func.json_extract(c.metadata_json, "$.partner_agent_id")))
    query = select(c.id, _sorted_at()).where(listed_topics(conn, context), partner == agent)
    stamps = {sid: at for sid, at in conn.execute(query)}
    if not stamps:
        return {"rows": [], "next": None}

    keys = [(0, at, sid) for sid, at in stamps.items()]
    page = _page(keys, {}, place, size, boundary)
    ids = page["rows"]
    counts = messages_service.unread_counts_by_session(
        conn, platform="avibe", include_marks=True, topics=access.manages(context), session_ids=ids,
    )
    rows = _rows(conn, ids, counts, context, stamps)
    return {"rows": [rows[sid] for sid in ids], "next": page["next"], "total": len(stamps)}


def search(
    conn: Connection,
    context: AuthorizationContext,
    *,
    q: str = "",
    limit: str = "12",
    exclude: str | None = None,
) -> dict:
    """Active chats and topics from this reader's topic list, ordered like the list."""
    size = _limit(limit)
    projects = projects_service.list_projects(conn, navigation_order=True, authorization_context=context)
    available = {p["id"] for p in projects}
    c = agent_sessions.c
    filters = [_places(context, available), *_eligible(conn, context)]
    excluded = str(exclude or "").strip()
    if excluded:
        filters.append(c.id != excluded)
    query_text = str(q or "").strip()
    if query_text:
        like = escape_sql_like(query_text)
        if like:
            filters.append(c.title.ilike(f"%{like}%", escape="\\"))
    rows = conn.execute(
        select(c.id, c.title, c.pinned, _sorted_at(), c.visibility, c.agent_backend).where(*filters)
    ).all()
    ranked = sorted(rows, key=lambda row: (int(row.pinned or 0), row.sorted_at or "", row.id), reverse=True)[:size]
    topic_ids = [row.id for row in ranked if row.visibility == "topic"]
    partners: dict[str, str | None] = {}
    if topic_ids:
        metas = {
            sid: sessions._load_metadata(raw)
            for sid, raw in conn.execute(select(c.id, c.metadata_json).where(c.id.in_(topic_ids))).all()
        }
        handles = sessions.partner_handles(
            conn,
            {aid for meta in metas.values() if isinstance((aid := meta.get("partner_agent_id")), str) and aid},
        )
        for sid, meta in metas.items():
            aid = meta.get("partner_agent_id")
            live = handles.get(aid) if isinstance(aid, str) and aid else None
            fallback = meta.get("partner")
            partners[sid] = live or (fallback if isinstance(fallback, str) and fallback else None)
    return {
        "rows": [
            {
                "id": row.id,
                "title": row.title,
                "pinned": bool(row.pinned),
                "sorted_at": row.sorted_at,
                "partner": partners.get(row.id) if row.visibility == "topic" else None,
                "agent_backend": None if row.visibility == "topic" else row.agent_backend,
            }
            for row in ranked
        ]
    }


def _ensure_unicode_casefold(conn: Connection) -> None:
    raw = getattr(conn.connection, "dbapi_connection", conn.connection)
    raw.create_function(
        "unicode_casefold",
        1,
        lambda val: "" if val is None else str(val).casefold(),
        deterministic=True,
    )


def _archived_search_filters(conn: Connection, query: str) -> list:
    """Unicode case-insensitive multi-term predicates over title, partner, and shown Project name."""
    terms = query[:200].split()[:12]
    if not terms:
        return []
    from core.bots import list_visible_bots_in

    _ensure_unicode_casefold(conn)
    c = agent_sessions.c
    live_bots = list_visible_bots_in(conn)
    live_agent_ids = {bot.agent.id for bot in live_bots}
    bot_haystacks: list[tuple[str, str | None, str]] = [
        (
            bot.agent.id,
            bot.handle,
            " ".join(
                part
                for part in (
                    bot.handle,
                    bot.display_name,
                    "vibey 歪比" if bot.builtin and not bot.display_name else "",
                )
                if part
            ).casefold(),
        )
        for bot in live_bots
    ]
    # Removed partners whose display name is still known in `agents` render that quiet name
    # on their archived rows (without face) and stay findable by that known display name.
    valid_agent_meta = case((func.json_valid(agents.c.metadata_json), agents.c.metadata_json))
    for agent_id, display_name in conn.execute(
        select(
            agents.c.id,
            func.json_extract(valid_agent_meta, "$.bot.display_name"),
        ).where(
            func.json_extract(valid_agent_meta, "$.bot.removed_at").is_not(None),
            func.json_extract(valid_agent_meta, "$.bot.display_name").is_not(None),
        )
    ):
        if agent_id in live_agent_ids:
            continue
        cleaned = str(display_name or "").strip()
        if cleaned:
            bot_haystacks.append((agent_id, None, cleaned.casefold()))

    valid_meta = case((func.json_valid(c.metadata_json), c.metadata_json))
    partner_agent_col = func.json_extract(valid_meta, "$.partner_agent_id")
    partner_handle_col = func.json_extract(valid_meta, "$.partner")
    shown_project = func.coalesce(func.nullif(func.trim(scopes.c.display_name), ""), scopes.c.native_id)

    predicates = []
    for term in terms:
        needle = term.casefold()
        like_pat = f"%{escape_sql_like(needle)}%"
        arms = [
            func.unicode_casefold(func.coalesce(c.title, "")).like(like_pat, escape="\\"),
            and_(
                scopes.c.native_id.is_not(None),
                func.unicode_casefold(shown_project).like(like_pat, escape="\\"),
            ),
        ]
        matched_ids = [agent_id for agent_id, _handle, hay in bot_haystacks if needle in hay]
        matched_handles = [handle for _agent_id, handle, hay in bot_haystacks if handle and needle in hay]
        if matched_ids:
            partner_match = partner_agent_col.in_(matched_ids)
            if matched_handles:
                partner_match = or_(
                    partner_match,
                    and_(partner_agent_col.is_(None), partner_handle_col.in_(matched_handles)),
                )
            arms.append(and_(c.visibility == "topic", partner_match))
        predicates.append(or_(*arms))
    return predicates


def archived_chats(
    conn: Connection,
    context: AuthorizationContext,
    *,
    limit="30",
    cursor=None,
    q: str | None = None,
) -> dict:
    """Ordinary chats with either navigation setting; partner topics only for their Owner with topics on."""
    size = 0 if limit == "0" else _limit(limit)
    boundary = _cursor("archive", cursor or None)
    query = (q or "").strip()
    c = agent_sessions.c
    # Archive has no timestamp of its own. updated_at is the archive write's
    # stamp unless a later write has touched the archived row. Break ties by id.
    # Project read access to a live topic does not grant access to its archive.
    filters = [c.status == "archived", access.chat_visibility_sql(context, archived=True),
               c.id != WORKSPACE_NOTICE_SESSION_ID, sessions._not_bot_session(conn)]
    if context.can_manage_instance:
        filters.append(or_(c.scope_id.is_(None), c.scope_id.startswith(access.PROJECT_SCOPE_PREFIX)))
    else:
        project_ids = list(conn.scalars(
            select(scopes.c.native_id).outerjoin(scope_settings, scope_settings.c.scope_id == scopes.c.id)
            .where(scopes.c.platform == "avibe", scopes.c.scope_type == "project", func.coalesce(scope_settings.c.enabled, 1) == 1)
        ))
        roles = access.active_project_roles(conn, context, project_ids)
        filters.append(_places(context, [pid for pid, role in roles.items() if access.role_allows(role, "viewer")]))
    search_filters = _archived_search_filters(conn, query) if query else []
    from_clause = agent_sessions.outerjoin(scopes, scopes.c.id == c.scope_id) if search_filters else agent_sessions
    all_filters = [*filters, *search_filters]
    total = int(conn.scalar(select(func.count()).select_from(from_clause).where(*all_filters)) or 0)
    if not size or total == 0:
        return {"total": total, "rows": [], "next": None}
    page_filters = list(all_filters)
    if boundary is not None:
        boundary_pin, boundary_at, boundary_sid = boundary
        if boundary_pin == 0:
            page_filters.append(
                or_(c.updated_at < boundary_at, and_(c.updated_at == boundary_at, c.id < boundary_sid))
            )
    page_keys = list(conn.execute(
        select(c.id, c.updated_at)
        .select_from(from_clause)
        .where(*page_filters)
        .order_by(c.updated_at.desc(), c.id.desc())
        .limit(size + 1)
    ))
    has_next = len(page_keys) > size
    winners = page_keys[:size]
    winner_ids = [row.id for row in winners]
    if not winner_ids:
        return {"total": total, "rows": [], "next": None}
    next_cursor = None
    if has_next:
        last = winners[-1]
        next_cursor = base64.urlsafe_b64encode(json.dumps(["archive", 0, last.updated_at, last.id]).encode()).decode()
    rows, partners = {}, {}
    for row in conn.execute(
        select(c.id, c.title, c.updated_at, scopes.c.native_id, scopes.c.display_name, scope_settings.c.enabled,
               case((c.visibility == "topic", c.metadata_json)).label("topic_metadata"),
               sessions.archive_unfinished().label("unfinished"))
        .select_from(agent_sessions.outerjoin(scopes, scopes.c.id == c.scope_id)
                     .outerjoin(scope_settings, scope_settings.c.scope_id == scopes.c.id))
        .where(c.id.in_(winner_ids))
    ):
        code = sessions.restore_blocker(conn, context, row.id, project_archived=row.enabled == 0, unfinished=row.unfinished)
        rows[row.id] = dict(id=row.id, title=row.title, archived_at=row.updated_at, project_id=row.native_id,
                            project_name=row.display_name or row.native_id, restorable=code is None, code=code, partner=None)
        if row.topic_metadata:
            partners[row.id] = sessions._load_metadata(row.topic_metadata)
    partner_ids = {meta.get("partner_agent_id") for meta in partners.values() if meta.get("partner_agent_id")}
    agent_info: dict[str, tuple[str | None, str | None]] = {}
    if partner_ids:
        valid_agent_meta = case((func.json_valid(agents.c.metadata_json), agents.c.metadata_json))
        agent_info = {
            row.id: (row.handle, row.display_name)
            for row in conn.execute(
                select(
                    agents.c.id,
                    func.json_extract(valid_agent_meta, "$.bot.handle").label("handle"),
                    func.json_extract(valid_agent_meta, "$.bot.display_name").label("display_name"),
                ).where(agents.c.id.in_(partner_ids))
            )
        }
    for sid, meta in partners.items():
        handle, known_name = agent_info.get(meta.get("partner_agent_id"), (None, None))
        rows[sid]["partner"] = handle or meta.get("partner")
        if isinstance(known_name, str) and known_name.strip():
            rows[sid]["partner_name"] = known_name.strip()
    return {"total": total, "rows": [rows[sid] for sid in winner_ids], "next": next_cursor}


def _live_placement(context=None, *, include_archived=False):
    from storage.models import agents

    c = agent_sessions.c
    not_bot = ~exists(
        select(1).select_from(agents).where(_bot_handle_column().is_not(None), _bot_session_id_column() == c.id)
    )
    query = select(c.id, c.scope_id, scopes.c.native_id).select_from(
        agent_sessions.outerjoin(scopes, scopes.c.id == c.scope_id)
        .outerjoin(scope_settings, scope_settings.c.scope_id == c.scope_id)
    ).where(
        access.chat_visibility_sql(context, archived=False),
        c.id != WORKSPACE_NOTICE_SESSION_ID,
        c.id != MAIN_BOT_SESSION_ID,
        not_bot,
        or_(
            c.scope_id.is_(None),
            (scopes.c.platform == "avibe") & (scopes.c.scope_type == "project") & (func.coalesce(scope_settings.c.enabled, 1) == 1),
        ),
    )
    return query if include_archived else query.where(c.status == "active")


def placement(conn: Connection, context: AuthorizationContext, sid: str, *, answer=False, archived=False, at=None):
    if not isinstance(sid, str) or not sid or sid == MAIN_BOT_SESSION_ID:
        return None
    clock = _sorted_at() if at is None else literal(at).label('sorted_at')
    query = _live_placement(context, include_archived=archived).add_columns(clock).where(agent_sessions.c.id == sid)
    if answer:
        place = messages_service._staged_cte(query, 'placed', materialized=messages_service._supports_materialized_cte(conn))
        query = messages_service.with_last_message(select(place), place.c.id, place.c.sorted_at)
    row = conn.execute(query).first()
    if row is None:
        return None
    if row.scope_id is None:
        return row if context.can_manage_instance else None
    if access.project_id_from_scope_id(row.scope_id) != row.native_id:
        return None
    return row if context.can_manage_instance or access.can_read_project(conn, context, row.native_id) else None


def unread_places(conn: Connection, counts: dict, *, context=None) -> dict:
    """Input is the recipient's Inbox map, on this same read snapshot."""
    if not counts:
        return {}
    query = _live_placement(context).where(agent_sessions.c.id.in_(counts.keys()), sessions._not_bot_session(conn))
    return {r.id: r.native_id for r in conn.execute(query) if access.project_id_from_scope_id(r.scope_id) == r.native_id}


def activity_fields(conn: Connection, context: AuthorizationContext, sid: str, *, answer=False, archived=False, card=None) -> dict:
    # A projected Inbox card already has this reader's clock and words. Check
    # list placement independently without selecting the winner a second time.
    row = placement(conn, context, sid, answer=answer and card is None, archived=archived,
                    at=card['last_activity_at'] if card is not None else None)
    if row is None:
        return {}
    fields = {"project_id": row.native_id, "sorted_at": row.sorted_at}
    if is_partner_topic(sid):
        fields["partner"] = sessions.get_session(conn, sid, authorization_context=context)["partner"]
    if card is not None:
        fields['sentence'] = card['sentence']
    elif answer:
        fields["sentence"] = messages_service.row_sentences(
            conn, [row._mapping], context, revisions=Projection(conn, context)).get(sid)
    return fields


def read_row(conn: Connection, context: AuthorizationContext, sid: str) -> dict:
    place = placement(conn, context, sid)
    if place is None:
        raise ListError(404, "not_found")
    counts = messages_service.unread_counts_by_session(conn, platform="avibe", include_marks=True, only_session=sid, topics=access.manages(context))
    return {"row": _rows(conn, [sid], counts, context, {sid: place.sorted_at})[sid]}


def readers(conn: Connection, pid: str, binding) -> int | None:
    """How many people besides the owner can read this Project. None: there may be some, but their number is not known here."""
    import time
    from vibe.network_position import BindingState

    config, state = binding
    if state is BindingState.UNBOUND:
        return 0
    if state is not BindingState.BOUND:
        raise ListError(503, "unavailable")
    cloud = config.remote_access.vibe_cloud
    if cloud.instance_kind == "organization" or (access.get_project_policy(conn, pid) or {}).get("bindings"):
        return None
    # The instance has no upstream roster. Count only current local grants,
    # not a second login by the actual owner or an expired invitation.
    auth = remote_access_authorizations.c
    return conn.scalar(select(func.count(auth.subject.distinct())).where(
        auth.instance_id == cloud.instance_id, auth.authorization_state == "current", auth.scope_kind == "instance",
        or_(auth.expires_at.is_(None), auth.expires_at > int(time.time())),
        func.coalesce(func.json_extract(auth.claims_json, "$.vibe_instance_access_source"),
                      func.json_extract(auth.claims_json, "$.instance_access_source")).is_not("owner"),
    ))


def shared(conn: Connection, pid: str, binding) -> bool:
    return readers(conn, pid, binding) != 0


def move(conn: Connection, context: AuthorizationContext, sid: str, payload: dict, binding,
         *, actor: str = "person") -> tuple[dict, dict | None]:
    reserve_write_lock(conn)
    if not context or not context.has_role("member"):
        raise ListError(403, "forbidden")
    if (set(payload) - {"project_id", "confirm_shared"} or type(payload.get("confirm_shared", False)) is not bool):
        raise ListError(400, "invalid_payload")
    pid = payload["project_id"]
    if pid is not None and (not isinstance(pid, str) or not pid.strip()):
        raise ListError(400, "invalid_payload")
    old = placement(conn, context, sid)
    if not old:
        status = conn.scalar(select(agent_sessions.c.status).where(agent_sessions.c.id == sid))
        if not status:
            raise ListError(404, "not_found")
        raise ListError(409, "not_in_list")
    if pid == old.native_id:
        return read_row(conn, context, sid), None
    target = access.project_scope_id(pid) if pid is not None else None
    if target:
        project = conn.execute(select(scope_settings.c.enabled).select_from(scopes.outerjoin(
            scope_settings, scope_settings.c.scope_id == scopes.c.id
        )).where(scopes.c.id == target, scopes.c.platform == "avibe", scopes.c.scope_type == "project",
                 scopes.c.native_id == pid)).first()
        if not project:
            raise ListError(404, "not_found")
        if project.enabled == 0:
            raise ListError(409, "project_archived")
        if not access.can_chat_project(conn, context, pid):
            raise ListError(403, "forbidden")
        if not payload.get("confirm_shared") and shared(conn, pid, binding):
            raise ListError(409, "project_shared")
        # Legacy custom anchors can collide. Never change a live client key
        # to make room; refuse before any writes under this same writer lock.
        c = agent_sessions.c
        anchor = select(c.session_anchor).where(c.id == sid).scalar_subquery()
        if conn.scalar(select(c.id).where(c.scope_id == target, c.session_anchor == anchor)):
            raise ListError(409, "anchor_conflict")
    sessions.update_session(conn, sid, scope_id=target, move_actor=actor, authorization_context=context)
    return read_row(conn, context, sid), {
        "event": "moved", "session_id": sid, "previous_project_id": old.native_id, "project_id": pid,
    }
