"""Bounded, read-through projection for the local Harness roster; no per-Turn writer."""

from __future__ import annotations

import json
import logging
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from heapq import nlargest
import os
import re
import stat
from pathlib import Path

from sqlalchemy.engine import Connection

from core import contact_labels
from core.read_attribution import track_read_op
from core.bots import bot_display_name, list_bots_in
from vibe.message_identity import INPUT_TURN_AUTHOR_TYPES
from storage import quota_waits
from storage.agent_session_rows import hidden_bot_session_ids, is_bot_session_id, is_partner_topic
from storage.rooms import TOPIC_INPUT
from storage.messages_service import normalize_transcript_text

ROW_LIMIT = 12
ALL_LIMIT = 100
QUERY_LIMIT = 50
LINE_LIMIT = 280
# A count past the inspection window is a lower bound, never a history scan.
COUNT_WINDOW = 1000
MEMORY_BYTES = 64 * 1024
# Keep batched IN lists, scalar-subquery IN lists, and compound UNION ALL
# batches well below SQLite's portable parameter (999) and compound (500) limits.
_IN_BATCH_SIZE = 200
_SCALAR_SUBQUERY_BATCH_SIZE = 96
_UNION_BATCH_SIZE = 64
# Cap the covering-index scan window for busy coordinators; sessions with fewer
# delegations go straight to PK lookups, and any coordinator whose newest
# delegation sits past this window falls back to its exact delegation rows so
# cost stays bounded by O(delegations) even with 10k+ unrelated Harness inputs.
_ASSIGNMENT_SMALL_DELEGATION_LIMIT = 8
_ASSIGNMENT_RECENT_HARNESS_WINDOW = 128


def _chunks(items, size: int):
    for i in range(0, len(items), size):
        yield items[i : i + size]


def _placeholders(count: int) -> str:
    return ",".join("?" * count)


def _instant(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return dt.replace(tzinfo=dt.tzinfo or timezone.utc)
    except ValueError:
        return None


def _stamp(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _seconds(now: datetime, at: str | None) -> int:
    return max(0, int((now - (_instant(at) or now)).total_seconds()))


def _single(text: str) -> str:
    if text.isprintable():
        return " ".join(text.split())
    cleaned = text.replace("\n", " ").replace("\r", " ").replace("\t", " ")
    if not cleaned.isprintable():
        cleaned = "".join(c if c.isprintable() else " " for c in cleaned)
    return " ".join(cleaned.split())


def _cut(text: str, size: int = 100) -> str:
    if len(text) <= size:
        return text
    ends = [m.start() for m in re.finditer(r"\s|(?<=[。！？；，、])", text[:size])]
    return (text[: ends[-1]].rstrip() if ends else "") + "…"


def _snippet(row, *, sentence: bool = False) -> str:
    if not row:
        return ""
    try:
        content = json.loads(row.get("content_json") or "{}")
    except (TypeError, ValueError):
        content = {}
    content = content if isinstance(content, dict) else {}
    text = row["content_text"] or content.get("text")
    # Keep roster references as markers rather than trusting stored display names.
    clean = normalize_transcript_text(
        text if isinstance(text, str) else "", {"result_footer": content.get("result_footer")}, render_link_labels=True
    ).strip()
    if not clean:
        return ""
    line = _single(clean if sentence else clean.splitlines()[0])
    if sentence:
        line = re.split(r"(?<=[。！？])|(?<=[.!?])(?=\s)", line, maxsplit=1)[0]
    return _cut(line)


def _matters(directory: Path) -> list[str]:
    # An index is local prose, not permission to follow links or open a FIFO.
    if directory.is_symlink():
        return []
    try:
        with os.fdopen(
            os.open(
                directory / "AGENTS.md",
                os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0),
            ),
            "rb",
        ) as f:
            if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
                return []
            data = f.read(MEMORY_BYTES + 1)
    except OSError:
        return []
    lines = data[:MEMORY_BYTES].decode("utf-8", "replace").splitlines()
    if len(data) > MEMORY_BYTES:
        lines = lines[:-1]
    names = []
    inside = False
    for line in lines:
        if re.match(r"^#{1,6}\s", line):
            if inside:
                break
            inside = bool(re.match(r"^#{1,6}\s+(?:open matters\b|未结事项|在办事项|进行中的事项)", line, re.I))
        elif inside and (m := re.match(r"^[-*+]\s+(.+)", line)):
            # A compact index can put several label: `target` entries on one bullet.
            # A semicolon in a description is not itself another matter.
            entries = re.split(r"(?<=[`)])\s*[;；]\s*(?=\[[^\]]+\]\(|[^;；]+?[:：]\s*`)", m[1])
            for entry in entries:
                label = re.split(r"[:：](?=\s|`)", entry, maxsplit=1)[0]
                name = _cut(_single(normalize_transcript_text(label, {}, render_link_labels=True)), 80)
                if name:
                    names.append(name)
    return names


class WhoNotFound(ValueError):
    """No visible Bot or Session for this lookup."""


def set_when(conn: Connection, session_id: str, line: str) -> None:
    from storage.message_when import set_when as store_when

    _check_line_owner(conn, session_id)
    store_when(conn, session_id, line)


def _check_line_owner(conn: Connection, session_id: str) -> None:
    if is_partner_topic(session_id):
        raise WhoNotFound(session_id)
    if is_bot_session_id(session_id) and session_id in hidden_bot_session_ids(conn, can_read=True):
        raise WhoNotFound(f"No Session {session_id}.")


def set_line(conn: Connection, session_id: str, line: str | None, now: datetime) -> None:
    _check_line_owner(conn, session_id)
    if line is not None:
        if not line.strip():
            raise ValueError("Write the line, or pass --clear to remove it.")
        if len(line) > LINE_LIMIT or not line.isprintable():
            detail = f" (got {len(line)})" if len(line) > LINE_LIMIT else ""
            raise ValueError(
                f"Keep it to one line of at most {LINE_LIMIT} characters{detail}; it is what others see about you."
            )
        line = line.strip()
    if line is None:
        conn.exec_driver_sql("DELETE FROM session_who_lines WHERE session_id=?", (session_id,))
        if not conn.exec_driver_sql("SELECT 1 FROM agent_sessions WHERE id=?", (session_id,)).scalar():
            raise WhoNotFound(f"No Session {session_id}.")
        return
    result = conn.exec_driver_sql(
        "INSERT INTO session_who_lines(session_id,line,set_at) SELECT id,?,? "
        "FROM agent_sessions WHERE id=? ON CONFLICT(session_id) DO UPDATE SET line=excluded.line,set_at=excluded.set_at",
        (line, _stamp(now), session_id),
    )
    if not result.rowcount:
        raise WhoNotFound(f"No Session {session_id}.")


_SESSION_PREFIX = """SELECT s.id, s.status, s.agent_status, s.agent_backend backend, s.scope_id, substr(s.title,1,200) title, s.created_at,
 s.last_active_at, CASE WHEN json_valid(s.metadata_json) THEN json_extract(s.metadata_json,'$.opened_empty_by') END opened_empty_by,
 w.line who_line, w.set_at who_set_at, p.display_name project, p.id project_id
 FROM agent_sessions s LEFT JOIN session_who_lines w ON w.session_id=s.id
 LEFT JOIN scopes p ON p.id=s.scope_id AND p.platform='avibe' AND p.scope_type='project'"""
_SESSION = f"{_SESSION_PREFIX} WHERE s.id=?"
_LIVE_STATUSES = ("running", "processing", "queued", "pending")
_LIVE_STATUSES_SQL = ",".join(f"'{s}'" for s in _LIVE_STATUSES)
_TURN_RUN = """run_type in ('agent_run','scheduled','task_run','watch','hook_send','webhook','task_escalation')
AND NOT (run_type in ('scheduled','task_run') AND CASE WHEN json_valid(metadata_json)
 THEN coalesce(json_type(metadata_json,'$.command')='object',0) ELSE 0 END)"""
# Read the same wait edge from either end: a request that is still on its way. Once it is
# accepted the pair says so; an ordinary reply or informational send is not a new delegation.
_DISPATCH_WAIT = """r.source_kind='agent' AND r.run_type='agent_run' AND r.session_id!=r.source_actor
 AND NOT EXISTS (SELECT 1 FROM message_deliveries d WHERE d.id=r.delivery_id AND d.state='accepted')
 AND NOT EXISTS (SELECT 1 FROM session_delegations p WHERE p.sender_session_id=r.session_id
 AND p.recipient_session_id=r.source_actor AND p.state IN ('open','notified')) AND NOT EXISTS (SELECT 1 FROM session_delegations p
 WHERE p.sender_session_id=r.source_actor AND p.recipient_session_id=r.session_id AND p.run_id=r.id)
 AND CASE WHEN json_valid(r.metadata_json) THEN coalesce(json_extract(r.metadata_json,'$.no_reply'),0)=0
 AND json_extract(r.metadata_json,'$.answers') IS NULL ELSE 1 END"""
_PROVENANCE = """CASE WHEN json_valid(metadata_json) THEN coalesce(json_extract(metadata_json,
 '$.scheduled_provenance.platform_specific.task_execution_id'),json_extract(metadata_json,
 '$.merged_harness_sources[0].task_execution_id')) END run_id"""
_LATEST_INPUT_SPECS = (("user", "user"), ("harness", "annotation"))


class _DetailBatch:
    """Per-operation prefetched rows for a batch of Sessions; never retained across calls."""

    def __init__(self) -> None:
        self.quota_waits: dict[str, dict] = {}
        self.live_states: dict[str, tuple[str, str] | None] = {}
        self.latest_turns: dict[str, str | None] = {}
        self.messages: dict[tuple[str, str, str, bool], object] = {}
        self.parents: dict[str, str | None] = {}
        self.arrivals: dict[str, object] = {}
        self.assignments: dict[str, object] = {}
        self.own_turns: dict[str, tuple[object, list[object]]] = {}
        self.own_lines: dict[str, dict | None] = {}
        self.watches: dict[str, list[tuple[str, str]]] = {}
        self.tasks: dict[str, list[str]] = {}
        self.children: dict[str, tuple[list[str], bool]] = {}
        self.in_hand: dict[str, list[dict]] = {}


class Roster:
    def __init__(self, conn: Connection, caller: str | None, now: datetime):
        self.conn, self.caller, self.now = conn, caller, now
        self.bots = {b.session_id: b for b in list_bots_in(conn)}
        self._sessions = {}
        self._shared_snapshot = False
        self._labels: dict[str, dict[str, str]] | None = None
        self._task_owners: dict[str, list[str]] | None = None
        self._bodies: dict[str, dict] = {}
        self._hidden_bots = None
        self._hidden_empty: set[str] | None = None
        self._dispatch_peers_cache: dict[tuple[str, str | None], list] = {}
        self._recent_active_cache: dict[str, dict[str, object]] = {}
        self._live_ids_cache: set[str] | None = None
        self._activity_sets_cache: dict[str, tuple[dict, set, set]] = {}
        self._children_cache: dict[str, tuple[list[str], bool]] = {}

    @staticmethod
    def _viewer_empty_key() -> str:
        from storage import empty_topic
        from vibe.authorization import default_authorization_context

        return empty_topic.creator_key(default_authorization_context())

    def hidden(self, sid):
        if is_partner_topic(sid):
            from storage.project_access_service import can_read_partner_history
            from vibe.authorization import default_authorization_context

            return not can_read_partner_history(self.conn, default_authorization_context(), sid)
        # Hide untouched empty foreground sessions belonging to another principal in O(1) SQL
        # via the bounded state_meta empty-candidate index (never N+1 per session).
        loaded = self._sessions.get(sid)
        if loaded is not None:
            owner = loaded["opened_empty_by"]
            if owner is not None and owner != self._viewer_empty_key():
                return True
        if self._hidden_empty is None:
            viewer_key = self._viewer_empty_key()
            hidden_ids: set[str] = set()
            for row in self.query(
                "SELECT key, value_json FROM state_meta "
                "WHERE key >= 'empty_topic.candidates:' AND key < 'empty_topic.candidates;'"
            ):
                if row["key"] == f"empty_topic.candidates:{viewer_key}":
                    continue
                try:
                    items = json.loads(row["value_json"] or "[]")
                except (TypeError, ValueError):
                    continue
                if isinstance(items, list):
                    for item in items:
                        if isinstance(item, dict) and isinstance(item.get("id"), str):
                            hidden_ids.add(item["id"])
            self._hidden_empty = hidden_ids
        if sid in self._hidden_empty:
            return True
        # A retained Bot conversation is hidden, not an ordinary background lane.
        # Only Bot-namespace candidates outside the current catalog need this lookup;
        # promoted chats are in self.bots while active and return to ordinary visible chats on removal.
        if not is_bot_session_id(sid) or sid in self.bots:
            return False
        if self._hidden_bots is None:
            self._hidden_bots = hidden_bot_session_ids(self.conn, can_read=True)
        return sid in self._hidden_bots

    def query(self, sql, *args):
        return self.conn.exec_driver_sql(sql, args).mappings()

    def _prefetch_sessions(self, sids) -> None:
        wanted = [sid for sid in dict.fromkeys(sids) if sid and sid not in self._sessions and not self.hidden(sid)]
        viewer_key = self._viewer_empty_key() if wanted else None
        for chunk in _chunks(wanted, _IN_BATCH_SIZE):
            for row in self.query(f"{_SESSION_PREFIX} WHERE s.id IN ({_placeholders(len(chunk))})", *chunk):
                owner = row["opened_empty_by"]
                if owner is not None and owner != viewer_key:
                    self._sessions[row["id"]] = None
                else:
                    self._sessions[row["id"]] = row
            for sid in chunk:
                self._sessions.setdefault(sid, None)

    def _prefetch_active_at(self, activity: dict[str, str | None], sids) -> None:
        wanted = [sid for sid in dict.fromkeys(sids) if sid and sid not in activity]
        for chunk in _chunks(wanted, _IN_BATCH_SIZE):
            # Query by PK only and filter status in Python so SQLite never
            # chooses a broad status index over sqlite_autoindex_agent_sessions_1.
            for row in self.query(
                f"SELECT id, status, coalesce(last_active_at,created_at) at FROM agent_sessions WHERE id IN ({_placeholders(len(chunk))})",
                *chunk,
            ):
                activity[row["id"]] = row["at"] if row["status"] == "active" else None
            for sid in chunk:
                activity.setdefault(sid, None)

    def _live_peer_ids(self, sids: list[str]) -> set[str]:
        """Rank old peers by membership only; hydrate state for the winners."""
        live = set(quota_waits.visible_heads(self.conn, sids, now=self.now))
        for chunk in _chunks(sids, _IN_BATCH_SIZE):
            keys = _placeholders(len(chunk))
            for predicate in ("state in ('starting', 'active')", "state = 'waiting'"):
                live.update(row["session_id"] for row in self.query(
                    f"SELECT session_id FROM session_turns WHERE session_id IN ({keys}) AND {predicate}",
                    *chunk,
                ))
            # Seek the live statuses once per batch, not the incoming index
            # for every historical peer. Unary + excludes the competing text
            # keys (session_id and the leading run_type in _TURN_RUN).
            # Use + in DISTINCT too: otherwise analyzed, low-cardinality
            # histories invite a session-ordered skip-scan to avoid sorting.
            live.update(row["session_id"] for row in self.query(
                f"SELECT DISTINCT +session_id AS session_id FROM agent_runs WHERE unlikely(status IN ({_LIVE_STATUSES_SQL})) "
                f"AND +session_id IN ({keys}) AND +{_TURN_RUN}",
                *chunk,
            ))
        return live

    def _prefetch_live_states(self, sids, batch: _DetailBatch) -> None:
        wanted = [sid for sid in dict.fromkeys(sids) if sid and sid not in batch.live_states]
        if not wanted:
            return
        for chunk in _chunks(wanted, _IN_BATCH_SIZE):
            for row in self.query(
                "SELECT session_id, coalesce(started_at,created_at) at FROM session_turns "
                f"WHERE session_id IN ({_placeholders(len(chunk))}) AND state in ('starting', 'active')",
                *chunk,
            ):
                batch.live_states.setdefault(row["session_id"], ("running", row["at"]))
        rem = [sid for sid in wanted if sid not in batch.live_states]
        if rem:
            if len(rem) > 1:
                probe = (
                    f"(SELECT id FROM agent_runs WHERE session_id=? AND status IN ({_LIVE_STATUSES_SQL}) LIMIT 1)"
                )
                active_rem = set()
                for chunk in _chunks(rem, _SCALAR_SUBQUERY_BATCH_SIZE):
                    for row in self.query(
                        f"SELECT session_id FROM agent_runs WHERE id IN ({','.join(probe for _ in chunk)})",
                        *chunk,
                    ):
                        active_rem.add(row["session_id"])
                rem = [sid for sid in rem if sid in active_rem]
            first_by_sid_status: dict[tuple[str, str], str] = {}
            sub = f"(SELECT id FROM agent_runs WHERE session_id=? AND status=? AND {_TURN_RUN} LIMIT 1)"
            for chunk in _chunks(rem, max(1, _SCALAR_SUBQUERY_BATCH_SIZE // len(_LIVE_STATUSES))):
                subqueries = []
                params = []
                for sid in chunk:
                    for status in _LIVE_STATUSES:
                        subqueries.append(sub)
                        params.extend((sid, status))
                for row in self.query(
                    "SELECT session_id, status, coalesce(started_at,created_at) at FROM agent_runs "
                    f"WHERE id IN ({','.join(subqueries)})",
                    *params,
                ):
                    first_by_sid_status.setdefault((row["session_id"], row["status"]), row["at"])
            for sid in rem:
                for status in _LIVE_STATUSES:
                    if (sid, status) in first_by_sid_status:
                        batch.live_states[sid] = (
                            "queued" if status in ("queued", "pending") else "running",
                            first_by_sid_status[(sid, status)],
                        )
                        break
        rem = [sid for sid in wanted if sid not in batch.live_states]
        if rem:
            for chunk in _chunks(rem, _IN_BATCH_SIZE):
                for row in self.query(
                    "SELECT session_id, created_at FROM session_turns "
                    f"WHERE session_id IN ({_placeholders(len(chunk))}) AND state='waiting'",
                    *chunk,
                ):
                    batch.live_states.setdefault(row["session_id"], ("queued", row["created_at"]))
        for sid in wanted:
            batch.live_states.setdefault(sid, None)

    def _prefetch_states(self, sids, batch: _DetailBatch) -> None:
        # pending_heads excludes starting/active Turns; a wait outranks a generic Run.
        wanted = [sid for sid in sids if sid and sid not in batch.live_states]
        for sid, wait in quota_waits.visible_heads(self.conn, wanted, now=self.now).items():
            batch.quota_waits[sid] = wait
            batch.live_states[sid] = ("waiting_for_quota", wait["since"])
        self._prefetch_live_states(sids, batch)
        self._prefetch_in_hand(sids, batch)
        idle = [sid for sid in dict.fromkeys(sids) if sid and batch.live_states.get(sid) is None and sid not in batch.latest_turns]
        if not idle:
            return
        for sid in idle:
            batch.latest_turns[sid] = None
        if len(idle) == 1:
            row = self.query(
                "SELECT session_id, terminal_at FROM session_turns WHERE session_id=? ORDER BY created_at DESC,id DESC LIMIT 1",
                idle[0],
            ).first()
            if row:
                batch.latest_turns[row["session_id"]] = row["terminal_at"]
            return
        sub = "(SELECT id FROM session_turns WHERE session_id=? ORDER BY created_at DESC,id DESC LIMIT 1)"
        for chunk in _chunks(idle, _SCALAR_SUBQUERY_BATCH_SIZE):
            sql = f"SELECT session_id, terminal_at FROM session_turns WHERE id IN ({','.join(sub for _ in chunk)})"
            for row in self.query(sql, *chunk):
                batch.latest_turns[row["session_id"]] = row["terminal_at"]

    def _prefetch_message_requests(self, raw_requests, *, first: bool, batch: _DetailBatch) -> None:
        requests = []
        for sid, author, kind in raw_requests:
            if not sid:
                continue
            key = (sid, kind, author, first)
            if key not in batch.messages:
                batch.messages[key] = None
                requests.append((sid, kind, author))
        if not requests:
            return
        # Two plain-column covering-index seeks per (session, author, type) implement
        # transcript coalesce(delivered_at,created_at) order without scanning history.
        # For delivered_at IS NOT NULL, ix_who_messages_legacy is keyed on
        # (author, session_id, type, delivered_at, created_at, id): seek the winning
        # delivered_at in one leaf first so SQLite never temp-sorts the whole history
        # to break ties by id.
        order = "ASC" if first else "DESC"
        agg_id = "MIN(id)" if first else "MAX(id)"
        arm = (
            "SELECT * FROM (SELECT session_id,author,type,id,coalesce(delivered_at,created_at) at "
            f"FROM messages WHERE session_id=? AND type=? AND author=? AND id NOT LIKE '{TOPIC_INPUT}%' "
        )
        sub_null = arm + f"AND delivered_at IS NULL ORDER BY created_at {order}, id {order} LIMIT 1)"
        sub_not_null = (
            f"SELECT * FROM (SELECT session_id,author,type,{agg_id} id,delivered_at at "
            f"FROM messages WHERE session_id=? AND type=? AND author=? AND id NOT LIKE '{TOPIC_INPUT}%' "
            "AND delivered_at=(SELECT delivered_at FROM messages "
            f"WHERE session_id=? AND type=? AND author=? AND id NOT LIKE '{TOPIC_INPUT}%' AND delivered_at IS NOT NULL "
            f"ORDER BY delivered_at {order} LIMIT 1) HAVING {agg_id} IS NOT NULL)"
        )
        choose = min if first else max
        for chunk in _chunks(requests, _SCALAR_SUBQUERY_BATCH_SIZE // 2):
            subqueries = []
            params = []
            for sid, kind, author in chunk:
                subqueries.append(sub_null)
                params.extend((sid, kind, author))
                subqueries.append(sub_not_null)
                params.extend((sid, kind, author, sid, kind, author))
            grouped: dict[tuple[str, str, str], list] = defaultdict(list)
            for row in self.query(" UNION ALL ".join(subqueries), *params):
                grouped[(row["session_id"], row["type"], row["author"])].append(row)
            for (sid, kind, author), rows in grouped.items():
                batch.messages[(sid, kind, author, first)] = choose(rows, key=lambda r: (r["at"], r["id"]))

    def _hydrate(self, bodies, provenance=()) -> None:
        # Keep fields disjoint: a first harness input can establish parentage
        # without its (potentially large) text ever being displayed.
        body_ids = {mid for mid in bodies if "content_text" not in self._bodies.get(mid, {})}
        parent_ids = {mid for mid in provenance if "run_id" not in self._bodies.get(mid, {})}
        for ids, fields in (
            (body_ids - parent_ids, "content_text, content_json"),
            (body_ids & parent_ids, f"content_text, content_json, {_PROVENANCE}"),
            (parent_ids - body_ids, _PROVENANCE),
        ):
            for chunk in _chunks(sorted(ids), _IN_BATCH_SIZE):
                for row in self.query(f"SELECT id, {fields} FROM messages WHERE id IN ({_placeholders(len(chunk))})", *chunk):
                    self._bodies.setdefault(row["id"], {}).update(row)

    def _prefetch_messages(self, sids, specs, *, first: bool, batch: _DetailBatch) -> None:
        self._prefetch_message_requests(
            ((sid, author, kind) for sid in dict.fromkeys(sids) for author, kind in specs),
            first=first,
            batch=batch,
        )

    def _prefetch_parents(self, run_ids, batch: _DetailBatch) -> None:
        wanted = [rid for rid in dict.fromkeys(run_ids) if rid and rid not in batch.parents]
        for chunk in _chunks(wanted, _IN_BATCH_SIZE):
            # Query by PK only and filter source_kind in Python so SQLite never
            # chooses a broad source_kind index over sqlite_autoindex_agent_runs_1.
            for row in self.query(
                f"SELECT id, source_kind, source_actor FROM agent_runs WHERE id IN ({_placeholders(len(chunk))})",
                *chunk,
            ):
                batch.parents[row["id"]] = row["source_actor"] if row["source_kind"] == "agent" else None
            for rid in chunk:
                batch.parents.setdefault(rid, None)

    def _prefetch_arrivals(self, sids, batch: _DetailBatch) -> None:
        wanted = [sid for sid in dict.fromkeys(sids) if sid and sid not in batch.arrivals]
        if not wanted:
            return
        for sid in wanted:
            batch.arrivals[sid] = None
        sub = "(SELECT id FROM agent_runs WHERE session_id=? AND status=? AND run_type='agent_run' ORDER BY created_at,id LIMIT 1)"
        for chunk in _chunks(wanted, max(1, _SCALAR_SUBQUERY_BATCH_SIZE // len(_LIVE_STATUSES))):
            subqueries = []
            params = []
            for sid in chunk:
                for status in _LIVE_STATUSES:
                    subqueries.append(sub)
                    params.extend((sid, status))
            grouped: dict[str, list] = defaultdict(list)
            for row in self.query(
                "SELECT session_id, source_actor, source_kind, coalesce(message,prompt) content_text, created_at, id "
                f"FROM agent_runs WHERE id IN ({','.join(subqueries)})",
                *params,
            ):
                grouped[row["session_id"]].append(row)
            for sid, rows in grouped.items():
                batch.arrivals[sid] = min(rows, key=lambda r: (r["created_at"], r["id"]))

    def _prefetch_assignments(self, sids, batch: _DetailBatch) -> None:
        wanted = [sid for sid in dict.fromkeys(sids) if sid and sid not in batch.assignments]
        if not wanted:
            return
        for sid in wanted:
            batch.assignments[sid] = None
        small: list[str] = []
        busy: list[str] = []
        for chunk in _chunks(wanted, _IN_BATCH_SIZE):
            for row in self.query(
                "SELECT recipient_session_id, count(*) AS cnt FROM session_delegations "
                "INDEXED BY ix_delegations_recipient_message "
                f"WHERE recipient_session_id IN ({_placeholders(len(chunk))}) "
                "GROUP BY recipient_session_id",
                *chunk,
            ):
                if int(row["cnt"]) <= _ASSIGNMENT_SMALL_DELEGATION_LIMIT:
                    small.append(row["recipient_session_id"])
                else:
                    busy.append(row["recipient_session_id"])

        best_by_sid: dict[str, tuple[str, str]] = {}
        fallback: list[str] = list(small)

        if busy:
            # For busy coordinators (>8 historical delegations), probe a hard-bounded
            # window of the newest Harness messages strictly in ``ix_who_messages_legacy``
            # order ``(session_id, author, type, delivered_at, created_at, id)`` so SQLite
            # never builds a ``TEMP B-TREE`` even when thousands of rows share a timestamp.
            # A 129th-row sentinel proves whether any tie or unmatched row crosses the
            # window boundary; only sessions that overflow or tie at the boundary fall
            # back to exact ``session_delegations CROSS JOIN messages`` PK lookups.
            win = _ASSIGNMENT_RECENT_HARNESS_WINDOW
            exists_del = (
                "EXISTS (SELECT 1 FROM session_delegations d "
                "INDEXED BY ix_delegations_recipient_message "
                "WHERE d.recipient_session_id=recent.session_id AND d.message_id=recent.id)"
            )
            arm_not_null = (
                "SELECT * FROM ("
                "SELECT recent.session_id, recent.id, recent.at, 1 AS arm FROM ("
                "SELECT session_id, id, delivered_at AS at "
                "FROM messages WHERE author='harness' AND session_id=? AND type='harness' "
                "AND delivered_at IS NOT NULL "
                "ORDER BY delivered_at DESC, created_at DESC, id DESC "
                f"LIMIT {win}) recent WHERE {exists_del})"
            )
            sentinel_not_null = (
                "SELECT * FROM ("
                "SELECT session_id, id, delivered_at AS at, 2 AS arm "
                "FROM messages WHERE author='harness' AND session_id=? AND type='harness' "
                "AND delivered_at IS NOT NULL "
                "ORDER BY delivered_at DESC, created_at DESC, id DESC "
                f"LIMIT 1 OFFSET {win})"
            )
            arm_null = (
                "SELECT * FROM ("
                "SELECT recent.session_id, recent.id, recent.at, 0 AS arm FROM ("
                "SELECT session_id, id, created_at AS at "
                "FROM messages WHERE author='harness' AND session_id=? AND type='harness' "
                "AND delivered_at IS NULL ORDER BY created_at DESC, id DESC "
                f"LIMIT {win}) recent WHERE {exists_del} LIMIT 1)"
            )
            hit_arms: dict[str, set[int]] = defaultdict(set)
            not_null_best: dict[str, tuple[str, str]] = {}
            not_null_sentinel: dict[str, str] = {}
            for chunk in _chunks(busy, max(1, _UNION_BATCH_SIZE // 3)):
                subqueries: list[str] = []
                params: list[str] = []
                for sid in chunk:
                    subqueries.append(arm_not_null)
                    params.append(sid)
                    subqueries.append(sentinel_not_null)
                    params.append(sid)
                    subqueries.append(arm_null)
                    params.append(sid)
                for row in self.query(" UNION ALL ".join(subqueries), *params):
                    sid = row["session_id"]
                    arm_flag = int(row["arm"])
                    if arm_flag == 2:
                        not_null_sentinel[sid] = row["at"]
                        continue
                    hit_arms[sid].add(arm_flag)
                    cand = (row["at"], row["id"])
                    if arm_flag == 1:
                        prev_nn = not_null_best.get(sid)
                        if prev_nn is None or cand > prev_nn:
                            not_null_best[sid] = cand
                    prev = best_by_sid.get(sid)
                    if prev is None or cand > prev:
                        best_by_sid[sid] = cand

            # Determine which busy sessions need exact PK fallback:
            # - arm_not_null overflowed with no match, or tied at its 129th-row boundary
            # - arm_null missed AND has >win undelivered Harness rows
            fallback_set: set[str] = set()
            missed_null: list[str] = []
            for sid in busy:
                seen_arms = hit_arms.get(sid, set())
                sentinel_at = not_null_sentinel.get(sid)
                if 1 not in seen_arms:
                    if sentinel_at is not None:
                        fallback_set.add(sid)
                elif sentinel_at is not None and sentinel_at >= not_null_best[sid][0]:
                    fallback_set.add(sid)
                if sid not in fallback_set and 0 not in seen_arms:
                    missed_null.append(sid)
            if missed_null:
                overflow_null = (
                    "SELECT * FROM (SELECT session_id FROM messages "
                    "WHERE author='harness' AND session_id=? AND type='harness' "
                    "AND delivered_at IS NULL ORDER BY created_at DESC, id DESC "
                    f"LIMIT 1 OFFSET {win})"
                )
                for chunk in _chunks(missed_null, _UNION_BATCH_SIZE):
                    subqueries = [overflow_null for _sid in chunk]
                    for row in self.query(" UNION ALL ".join(subqueries), *chunk):
                        fallback_set.add(row["session_id"])
            fallback.extend(sorted(fallback_set))

        if fallback:
            for chunk in _chunks(fallback, _IN_BATCH_SIZE):
                for row in self.query(
                    "SELECT d.recipient_session_id, m.id, coalesce(m.delivered_at,m.created_at) at "
                    "FROM session_delegations d CROSS JOIN messages m "
                    f"WHERE d.recipient_session_id IN ({_placeholders(len(chunk))}) AND m.id=d.message_id",
                    *chunk,
                ):
                    sid = row["recipient_session_id"]
                    cand = (row["at"], row["id"])
                    prev = best_by_sid.get(sid)
                    if prev is None or cand > prev:
                        best_by_sid[sid] = cand

        for sid, (at, mid) in best_by_sid.items():
            batch.assignments[sid] = {"id": mid, "at": at}

    def _prefetch_own(self, rows, batch: _DetailBatch) -> None:
        items = []
        seen: set[str] = set()
        for r in rows:
            if not r:
                continue
            sid = r["id"]
            if sid in seen or sid in batch.own_turns:
                continue
            if r["who_line"] and _instant(r["who_set_at"]) is not None:
                seen.add(sid)
                items.append((sid, r["who_set_at"]))
        if not items:
            return
        fields = "session_id, created_at, started_at, terminal_at, state"
        before_by_sid: dict[str, object] = {}
        sub_before = (
            "(SELECT id FROM session_turns WHERE session_id=? AND start_receipt_outcome='accepted' "
            "AND started_at<=? ORDER BY started_at DESC,id DESC LIMIT 1)"
        )
        for chunk in _chunks(items, _SCALAR_SUBQUERY_BATCH_SIZE):
            params = [v for pair in chunk for v in pair]
            for row in self.query(
                f"SELECT {fields} FROM session_turns WHERE id IN ({','.join(sub_before for _ in chunk)})",
                *params,
            ):
                before_by_sid[row["session_id"]] = row
        after_by_sid: dict[str, list] = {sid: [] for sid, _ in items}
        arm_after = (
            f"SELECT * FROM (SELECT {fields} FROM session_turns "
            "WHERE session_id=? AND start_receipt_outcome='accepted' AND started_at>? "
            "ORDER BY started_at,id LIMIT ?)"
        )
        for chunk in _chunks(items, _UNION_BATCH_SIZE):
            if len(chunk) == 1:
                sid, at = chunk[0]
                rows_after = self.query(
                    f"SELECT {fields} FROM session_turns WHERE session_id=? AND start_receipt_outcome='accepted' "
                    "AND started_at>? ORDER BY started_at,id LIMIT ?",
                    sid,
                    at,
                    ALL_LIMIT + 1,
                )
            else:
                params = []
                for sid, at in chunk:
                    params.extend((sid, at, ALL_LIMIT + 1))
                rows_after = self.query(" UNION ALL ".join(arm_after for _ in chunk), *params)
            for row in rows_after:
                after_by_sid[row["session_id"]].append(row)
        for sid, _ in items:
            batch.own_turns[sid] = (before_by_sid.get(sid), after_by_sid[sid])

    def _prefetch_watches(self, sids, batch: _DetailBatch) -> None:
        wanted = [sid for sid in dict.fromkeys(sids) if sid and sid not in batch.watches]
        if not wanted:
            return
        for sid in wanted:
            batch.watches[sid] = []
        arm = (
            "SELECT * FROM (SELECT session_id,id,substr(name,1,120) name FROM run_definitions "
            "WHERE session_id=? AND enabled=1 AND deleted_at IS NULL AND retired_at IS NULL "
            "AND definition_type='watch' LIMIT ?)"
        )
        for chunk in _chunks(wanted, _UNION_BATCH_SIZE):
            if len(chunk) == 1:
                rows = self.query(
                    "SELECT session_id,id,substr(name,1,120) name FROM run_definitions "
                    "WHERE session_id=? AND enabled=1 AND deleted_at IS NULL AND retired_at IS NULL "
                    "AND definition_type='watch' LIMIT ?",
                    chunk[0],
                    COUNT_WINDOW + 1,
                )
            else:
                params = []
                for sid in chunk:
                    params.extend((sid, COUNT_WINDOW + 1))
                rows = self.query(" UNION ALL ".join(arm for _ in chunk), *params)
            for row in rows:
                batch.watches[row["session_id"]].append(("Watch", _single(row["name"] or row["id"])))

    def _effective_tasks(self, owner_sid: str | None = None) -> dict[str, list[str]]:
        from sqlalchemy import and_, case, literal_column, select
        from storage.background import definition_owner_session_id_expression
        from storage.models import agent_sessions as s_tbl, run_definitions as d

        owner_expr = definition_owner_session_id_expression()
        owner_s = s_tbl.alias("owner_s")
        effective_owner = case(
            (owner_s.c.id.is_not(None), owner_s.c.id),
            (d.c.session_policy.is_distinct_from("create_per_run"), d.c.session_id),
            else_=None,
        )
        rowid = literal_column("run_definitions.rowid")
        base_stmt = (
            select(effective_owner.label("owner_sid"), d.c.id, rowid)
            .select_from(
                d.outerjoin(
                    owner_s,
                    and_(owner_s.c.id == owner_expr, owner_s.c.status != "archived"),
                )
            )
            .where(
                d.c.definition_type == "scheduled",
                d.c.enabled == 1,
                d.c.deleted_at.is_(None),
                d.c.retired_at.is_(None),
            )
        )
        if owner_sid is not None:
            # A targeted detail needs only the first window and overflow sentinel.
            # Filter with the same provenance and legacy fallback as the roster.
            stmt = base_stmt.where(effective_owner == owner_sid).order_by(rowid).limit(COUNT_WINDOW + 1)
            return {owner_sid: [row.id for row in self.conn.execute(stmt)]}
        # One keyset pass on (type, enabled, rowid), bounded pages even
        # when one owner fills a whole page. Never hydrate backlog payloads.
        owners: dict[str, list[str]] = {}
        page = base_stmt.order_by(rowid).limit(COUNT_WINDOW + 1)
        while True:
            rows = self.conn.execute(page).all()
            for sid, did, _ in rows:
                if sid and len(bucket := owners.setdefault(sid, [])) <= COUNT_WINDOW:
                    bucket.append(did)
            if len(rows) <= COUNT_WINDOW:
                return owners
            page = base_stmt.where(rowid > rows[-1][2]).order_by(rowid).limit(COUNT_WINDOW + 1)

    def _prefetch_tasks(self, sids, batch: _DetailBatch) -> None:
        wanted = [sid for sid in dict.fromkeys(sids) if sid and sid not in batch.tasks]
        if not wanted:
            return
        owners = self._task_owners
        if owners is None:
            target = wanted[0] if not self._shared_snapshot and len(wanted) == 1 else None
            owners = self._effective_tasks(target)
            if self._shared_snapshot:
                self._task_owners = owners
        preview_ids = [
            did for sid in wanted
            for did in owners.get(sid, ())[:max(0, 2 - len(batch.watches.get(sid, ())))]
        ]
        names_by_id = {}
        for chunk in _chunks(preview_ids, _IN_BATCH_SIZE):
            for row in self.query(
                f"SELECT id, substr(name,1,120) name FROM run_definitions WHERE id IN ({_placeholders(len(chunk))})", *chunk
            ):
                names_by_id[row["id"]] = row["name"]
        raw_tasks = {sid: [(did, names_by_id.get(did)) for did in owners.get(sid, ())] for sid in wanted}
        need_body = []
        for sid in wanted:
            slots = max(0, 2 - len(batch.watches.get(sid, ())))
            for idx, (did, name) in enumerate(raw_tasks[sid]):
                if idx >= slots:
                    break
                if not name:
                    need_body.append(did)
        bodies: dict[str, str] = {}
        for chunk in _chunks(list(dict.fromkeys(need_body)), _IN_BATCH_SIZE):
            for row in self.query(
                f"SELECT id, coalesce(nullif(message,''),prompt) body FROM run_definitions WHERE id IN ({_placeholders(len(chunk))}) "
                "AND coalesce(shell_command,'')='' AND coalesce(command_json,'[]')='[]'",
                *chunk,
            ):
                if row["body"]:
                    bodies[row["id"]] = row["body"]
        for sid in wanted:
            slots = max(0, 2 - len(batch.watches.get(sid, ())))
            names = []
            for did, name in raw_tasks[sid]:
                if not name and len(names) < slots and (body := bodies.get(did)):
                    name = _cut(_single(normalize_transcript_text(body, {}, render_link_labels=True)), 72)
                names.append(_single(name or did))
            batch.tasks[sid] = names

    def _prefetch_children(self, sids, batch: _DetailBatch) -> None:
        wanted = [sid for sid in dict.fromkeys(sids) if sid and sid not in batch.children]
        if not wanted:
            return
        ids_by_sid: dict[str, dict[str, None]] = {sid: {} for sid in wanted}
        arm = (
            "SELECT * FROM (SELECT sender_session_id,recipient_session_id FROM session_delegations "
            "WHERE sender_session_id=? AND state='open' LIMIT ?)"
        )
        for chunk in _chunks(wanted, _UNION_BATCH_SIZE):
            if len(chunk) == 1:
                rows = self.query(
                    "SELECT sender_session_id,recipient_session_id FROM session_delegations "
                    "WHERE sender_session_id=? AND state='open' LIMIT ?",
                    chunk[0],
                    COUNT_WINDOW + 1,
                )
            else:
                params = []
                for sid in chunk:
                    params.extend((sid, COUNT_WINDOW + 1))
                rows = self.query(" UNION ALL ".join(arm for _ in chunk), *params)
            for row in rows:
                ids_by_sid[row["sender_session_id"]][row["recipient_session_id"]] = None
        rem = [sid for sid in wanted if len(ids_by_sid[sid]) <= COUNT_WINDOW]
        if rem:
            if len(rem) > 1:
                probe = (
                    "(SELECT id FROM agent_runs WHERE source_kind='agent' AND source_actor=? "
                    f"AND status IN ({_LIVE_STATUSES_SQL}) AND run_type='agent_run' LIMIT 1)"
                )
                active_senders = set()
                for chunk in _chunks(rem, _SCALAR_SUBQUERY_BATCH_SIZE):
                    for row in self.query(
                        f"SELECT source_actor FROM agent_runs WHERE id IN ({','.join(probe for _ in chunk)})",
                        *chunk,
                    ):
                        active_senders.add(row["source_actor"])
                rem = [sid for sid in rem if sid in active_senders]
            by_sid_status: dict[tuple[str, str], list[str]] = defaultdict(list)
            arm_runs = (
                f"SELECT * FROM (SELECT DISTINCT r.source_actor, r.status, r.session_id FROM agent_runs r "
                f"WHERE {_DISPATCH_WAIT} AND r.source_actor=? AND r.status=? LIMIT ?)"
            )
            run_pairs = [(sid, status) for sid in rem for status in _LIVE_STATUSES]
            for chunk in _chunks(run_pairs, _UNION_BATCH_SIZE):
                params = []
                for sid, status in chunk:
                    params.extend((sid, status, COUNT_WINDOW + 1))
                for row in self.query(" UNION ALL ".join(arm_runs for _ in chunk), *params):
                    by_sid_status[(row["source_actor"], row["status"])].append(row["session_id"])
            for sid in rem:
                bucket = ids_by_sid[sid]
                for status in _LIVE_STATUSES:
                    if len(bucket) > COUNT_WINDOW:
                        break
                    for child_sid in by_sid_status.get((sid, status), ()):
                        bucket[child_sid] = None
                        if len(bucket) > COUNT_WINDOW:
                            break
        for sid in wanted:
            ids = ids_by_sid[sid]
            batch.children[sid] = ([c for c in ids if not self.hidden(c)], len(ids) > COUNT_WINDOW)

    def _prefetch_details(self, sids, batch: _DetailBatch, *, ask_ids=()) -> None:
        self._prefetch_sessions(sids)
        valid = [sid for sid in dict.fromkeys(sids) if not self.hidden(sid) and self._sessions.get(sid)]
        if not valid:
            return
        self._prefetch_states(valid, batch)
        self._prefetch_own([self._sessions[sid] for sid in valid], batch)
        fresh_sids = set()
        for sid in valid:
            own = self.own(self._sessions[sid], _batch=batch)
            if own and not own["possibly_stale"]:
                fresh_sids.add(sid)
        goals, provenance = self._prefetch_inputs(valid, batch, fresh_sids=fresh_sids, include_results=True)
        bodies = set(ask_ids).union(goals.values())
        for sid in valid:
            if result := batch.messages[(sid, "result", "agent", False)]:
                bodies.add(result["id"])
        self._hydrate(bodies, provenance)
        self._prefetch_parents([self._bodies[mid]["run_id"] for mid in provenance], batch)
        self._prefetch_watches(valid, batch)
        self._prefetch_tasks(valid, batch)
        self._prefetch_children(valid, batch)

    def _prefetch_inputs(self, valid, batch: _DetailBatch, *, fresh_sids=(), include_results=False):
        self._prefetch_messages(valid, INPUT_TURN_AUTHOR_TYPES, first=True, batch=batch)
        first_by_sid = {}
        provenance = set()
        no_first = []
        for sid in valid:
            first = min(
                (r for a, k in INPUT_TURN_AUTHOR_TYPES if (r := batch.messages.get((sid, k, a, True)))),
                key=lambda r: (r["at"], r["id"]),
                default=None,
            )
            first_by_sid[sid] = first
            if first and first["type"] == "harness":
                provenance.add(first["id"])
            elif not first:
                no_first.append(sid)
        if no_first:
            self._prefetch_arrivals(no_first, batch)
        need_goal = [
            sid
            for sid in valid
            if sid not in fresh_sids and (first_by_sid[sid] is not None or batch.arrivals.get(sid) is None)
        ]
        latest_requests = [(sid, "agent", "result") for sid in valid] if include_results else []
        for sid in need_goal:
            for author, kind in _LATEST_INPUT_SPECS:
                latest_requests.append((sid, author, kind))
        self._prefetch_message_requests(latest_requests, first=False, batch=batch)
        if need_goal:
            self._prefetch_assignments(need_goal, batch)
        goals = {}
        for sid in need_goal:
            if goal := self._goal(sid, first_by_sid[sid], batch):
                goals[sid] = goal["id"]
        return goals, provenance

    def session(self, sid):
        if self.hidden(sid):
            return None
        if sid not in self._sessions:
            row = self.query(_SESSION, sid).first()
            if row is not None and row["opened_empty_by"] is not None and row["opened_empty_by"] != self._viewer_empty_key():
                row = None
            self._sessions[sid] = row
        return self._sessions[sid]

    def ref(self, sid):
        bot = self.bots.get(sid)
        return f"@<bot:{bot.handle}>" if bot else f"#<{sid}>"

    def message(self, sid, kind, *, author, first=False, _batch: _DetailBatch | None = None):
        if _batch is not None and (sid, kind, author, first) in _batch.messages:
            return _batch.messages[(sid, kind, author, first)]
        batch = _DetailBatch()
        self._prefetch_messages([sid], ((author, kind),), first=first, batch=batch)
        row = batch.messages[(sid, kind, author, first)]
        if not row:
            return None
        self._hydrate([row["id"]], [row["id"]] if first and kind == "harness" else [])
        return {**row, **self._bodies[row["id"]]}

    def inputs(self, sid, *, need_goal: bool = True, _batch: _DetailBatch | None = None):
        first = min(
            (r for a, k in INPUT_TURN_AUTHOR_TYPES if (r := self.message(sid, k, author=a, first=True, _batch=_batch))),
            key=lambda r: (r["at"], r["id"]),
            default=None,
        )
        parent = None
        run_id = self._bodies[first["id"]]["run_id"] if first and first["type"] == "harness" else None
        if run_id:
            if _batch is not None and run_id in _batch.parents:
                parent = _batch.parents[run_id]
            else:
                parent = self.conn.exec_driver_sql(
                    "SELECT source_actor FROM agent_runs WHERE id=? AND source_kind='agent'", (run_id,)
                ).scalar()
        if not first:
            # A newly reserved Session has Run provenance before the delivery ledger
            # has a Message. Do not attribute a subsequent queue entry to its creator.
            if _batch is not None and sid in _batch.arrivals:
                run = _batch.arrivals[sid]
            else:
                temp = _DetailBatch()
                self._prefetch_arrivals([sid], temp)
                run = temp.arrivals[sid]
            if run:
                return (
                    run["source_actor"] if run["source_kind"] == "agent" else None,
                    False,
                    _snippet(run) if need_goal else "",
                )
        if not need_goal:
            return parent, bool(first and first["type"] == "user"), ""
        goal = self._goal(sid, first, _batch)
        if goal and _batch is None:
            self._hydrate([goal["id"]])
        return parent, bool(first and first["type"] == "user"), _snippet(self._bodies[goal["id"]] if goal else None)

    def _goal(self, sid, first, _batch):
        choices = [
            first,
            self.message(sid, "user", author="user", _batch=_batch),
            self.message(sid, "annotation", author="harness", _batch=_batch),
        ]
        # One assignment per distinct inbound sender, not one row per historical
        # dispatch. Read only timestamps by Message PK, then fetch the winner's body.
        # A queued Message's id predates acceptance; a receipt can change pair.updated_at.
        if _batch is not None and sid in _batch.assignments:
            assignment_msg = _batch.assignments[sid]
        else:
            temp = _DetailBatch()
            self._prefetch_assignments([sid], temp)
            assignment_msg = temp.assignments[sid]
        if assignment_msg:
            choices.append(assignment_msg)
        return max((r for r in choices if r), key=lambda r: (r["at"], r["id"]), default=None)

    def live_state(self, sid, *, _batch: _DetailBatch | None = None):
        """A Session-keyed liveness probe, independent of global roster samples."""
        if _batch is not None and sid in _batch.live_states:
            return _batch.live_states[sid]
        batch = _DetailBatch()
        self._prefetch_live_states([sid], batch)
        return batch.live_states[sid]

    def state(self, row, *, _batch: _DetailBatch | None = None):
        sid = row["id"]
        if is_partner_topic(sid):
            return row["agent_status"], row["last_active_at"] or row["created_at"]
        batch = _batch or _DetailBatch()
        if sid not in batch.live_states:
            self._prefetch_states([sid], batch)
        if live := batch.live_states[sid]:
            return live
        return "idle", batch.latest_turns.get(sid) or row["last_active_at"] or row["created_at"]

    def own(self, row, *, _batch: _DetailBatch | None = None):
        sid = row["id"]
        if _batch is not None and sid in _batch.own_lines:
            return _batch.own_lines[sid]
        at = row["who_set_at"]
        start = _instant(at)
        if not row["who_line"] or start is None:
            if _batch is not None:
                _batch.own_lines[sid] = None
            return None
        # Include the Turn in progress at set time in elapsed activity, but not
        # as a later Turn. Idle time between Turns never ages out the own line.
        if _batch is not None and sid in _batch.own_turns:
            before, after = _batch.own_turns[sid]
        else:
            temp = _DetailBatch()
            self._prefetch_own([row], temp)
            before, after = temp.own_turns[sid]
        elapsed = timedelta()
        for turn in ([before] if before else []) + after:
            began = _instant(turn["started_at"])
            end = _instant(turn["terminal_at"]) or self.now
            if began:
                elapsed += max(timedelta(), end - max(start, began))
        out = dict(
            text=row["who_line"],
            set_at=at,
            age_seconds=_seconds(self.now, at),
            turns_since=min(len(after), ALL_LIMIT),
            more_turns=len(after) > ALL_LIMIT,
            possibly_stale=len(after) >= 3 or elapsed >= timedelta(hours=2),
        )
        if _batch is not None:
            _batch.own_lines[sid] = out
        return out

    def tasks(self, sid, *, preview_slots, _batch: _DetailBatch | None = None):
        # A pure command/create-per-run Task need not have a target Session. Search
        # only armed Tasks and apply Harness's owner/legacy-fallback rule in SQL.
        if _batch is not None and sid in _batch.tasks:
            return _batch.tasks[sid]
        temp = _DetailBatch()
        temp.watches[sid] = [("", "")] * max(0, 2 - preview_slots)
        self._prefetch_tasks([sid], temp)
        return temp.tasks[sid]

    def children(self, sid, *, target=None, _batch: _DetailBatch | None = None):
        # If the normal sample overflowed, probe the caller specifically before
        # returning on_caller=False. The display cap is not an absence proof.
        if target is None and _batch is not None and sid in _batch.children:
            return _batch.children[sid]
        if target is None:
            if self._shared_snapshot and sid in self._children_cache:
                kids, more = self._children_cache[sid]
                return list(kids), more
            temp = _DetailBatch()
            self._prefetch_children([sid], temp)
            kids, more = temp.children[sid]
            if self._shared_snapshot:
                self._children_cache[sid] = (list(kids), more)
            return list(kids), more
        ids = dict.fromkeys(
            r["recipient_session_id"]
            for r in self.query(
                "SELECT recipient_session_id FROM session_delegations WHERE sender_session_id=? AND state='open' "
                "AND recipient_session_id=? LIMIT ?",
                sid,
                target,
                COUNT_WINDOW + 1,
            )
        )
        if len(ids) <= COUNT_WINDOW:
            row = self.query(
                f"SELECT r.session_id FROM agent_runs r WHERE {_DISPATCH_WAIT} "
                f"AND r.source_actor=? AND r.status IN ({_LIVE_STATUSES_SQL}) AND r.session_id=? LIMIT 1",
                sid,
                target,
            ).first()
            if row:
                ids[row["session_id"]] = None
        return [c for c in ids if not self.hidden(c)], len(ids) > COUNT_WINDOW

    def detail(self, sid, *, _batch: _DetailBatch | None = None):
        if _batch is None:
            if not self._shared_snapshot:
                self._bodies.clear()
            _batch = _DetailBatch()
            self._prefetch_details([sid], _batch)
        row = self.session(sid)
        if not row:
            raise WhoNotFound(f"No Session {sid}.")
        own = self.own(row, _batch=_batch)
        fresh = bool(own and not own["possibly_stale"])
        parent, user_started, goal = self.inputs(sid, need_goal=not fresh, _batch=_batch)
        state, since = self.state(row, _batch=_batch)
        reply = self.message(sid, "result", author="agent", _batch=_batch)
        last = _snippet(self._bodies[reply["id"]] if reply else None, sentence=True)
        title = _cut(_single(row["title"] or "") or sid)
        raw_goal = goal
        goal = raw_goal or title
        defs = list(_batch.watches[sid]) if sid in _batch.watches else [
            ("Watch", _single(r["name"] or r["id"]))
            for r in self.query(
                "SELECT id,substr(name,1,120) name FROM run_definitions WHERE session_id=? AND enabled=1 "
                "AND deleted_at IS NULL AND retired_at IS NULL AND definition_type='watch' LIMIT ?",
                sid,
                COUNT_WINDOW + 1,
            )
        ]
        defs.extend(("Task", n) for n in self.tasks(sid, preview_slots=2 - len(defs), _batch=_batch))
        children, more_children = self.children(sid, _batch=_batch)
        waits = [f'{kind} "{_cut(name, 80)}"' for kind, name in defs[:2]]
        if len(defs) > 2:
            n, lower = min(len(defs), COUNT_WINDOW) - 2, len(defs) > COUNT_WINDOW
            waits.append(f"+{n}{'+' if lower else ''} more {'Watch/Task' if n == 1 and not lower else 'Watches/Tasks'}")
        if self.caller and more_children and self.caller not in children:
            matches, _ = self.children(sid, target=self.caller)
            children = [*children, *matches]
        preview = children[:3]
        if self.caller in children and self.caller not in preview:
            preview[-1] = self.caller
        waits.extend("you" if c == self.caller else self.ref(c) for c in preview)
        if len(children) > 3 or more_children:
            n = max(0, min(len(children), COUNT_WINDOW) - 3)
            waits.append(
                f"+{n}{'+' if more_children else ''} more {'Session' if n == 1 and not more_children else 'Sessions'}"
            )
        from_label = (
            ("you" if parent == self.caller else self.ref(parent)) if parent else ("the user" if user_started else None)
        )
        waits_detail = dict(
            watches=[n for k, n in defs[:2] if k == "Watch"],
            tasks=[n for k, n in defs[:2] if k == "Task"],
            sessions=preview,
            more_definitions=max(0, min(len(defs), COUNT_WINDOW) - 2),
            more_sessions=max(0, min(len(children), COUNT_WINDOW) - 3),
            on_caller=self.caller in preview,
            more_definitions_is_lower_bound=len(defs) > COUNT_WINDOW,
            more_sessions_is_lower_bound=more_children,
        )
        if sid in self.bots or self.hidden(parent):
            parent = from_label = None
        return dict(
            session_id=sid,
            ref=self.ref(sid),
            title=title,
            state=state,
            state_since=since,
            state_age_seconds=_seconds(self.now, since),
            **({"waiting_for_quota": _batch.quota_waits[sid]} if sid in _batch.quota_waits else {}),
            from_session_id=parent,
            **{"from": from_label},
            doing=own["text"] if fresh else goal,
            doing_source="own_line" if fresh else ("goal" if raw_goal else "none"),
            waits_detail=waits_detail,
            own_line=own,
            in_hand=self.in_hand(sid, _batch),
            last=last or None,
            waits=waits,
            project=row["project"],
            started_at=row["created_at"],
            last_active_at=row["last_active_at"] or row["created_at"],
            backend=row["backend"],
            digest=None,
        )

    def in_hand(self, sid, _batch: _DetailBatch):
        """By name, so that somebody else can wait for it (``storage.matters``)."""
        self._prefetch_in_hand([sid], _batch)
        return _batch.in_hand[sid]

    def _prefetch_in_hand(self, sids, batch: _DetailBatch) -> None:
        wanted = [sid for sid in dict.fromkeys(sids) if sid and sid not in batch.in_hand]
        rows = []
        for chunk in _chunks(wanted, _IN_BATCH_SIZE):
            rows += self.query(
                "SELECT m.session_id, m.name, m.line, m.begun_at, (SELECT count(*) FROM session_waits w WHERE w.on_session = m.session_id AND w.on_key = m.key "
                f"AND w.came_with IS NULL AND w.heard IS NULL) AS waiting FROM session_matters m WHERE m.session_id IN ({_placeholders(len(chunk))}) AND m.ended IS NULL", *chunk)
        for sid in wanted:
            batch.in_hand[sid] = [dict(name=row["name"], line=row["line"], waiting=row["waiting"])
                                  for row in sorted((row for row in rows if row["session_id"] == sid), key=lambda row: (row["begun_at"], row["name"]))]

    def _recent_active_sessions(self, active_since: str) -> dict[str, object]:
        """Active Sessions with ``coalesce(last_active_at, created_at) >= active_since`` via status+activity index."""
        if self._shared_snapshot and (cached := self._recent_active_cache.get(active_since)) is not None:
            return cached
        rows = {
            r["id"]: r
            for r in self.query(
                "SELECT id, last_active_at, created_at FROM agent_sessions "
                "INDEXED BY ix_agent_sessions_status_activity "
                "WHERE status='active' AND last_active_at>=? "
                "UNION ALL "
                "SELECT id, last_active_at, created_at FROM agent_sessions "
                "INDEXED BY ix_agent_sessions_status_activity "
                "WHERE status='active' AND last_active_at IS NULL AND created_at>=?",
                active_since,
                active_since,
            )
        }
        if self._shared_snapshot:
            self._recent_active_cache[active_since] = rows
        return rows

    def _dispatch_live_ids(self) -> set[str]:
        """Every Session that satisfies ``dispatch_peers``'s live-work predicates via partial/status indexes."""
        if self._shared_snapshot and self._live_ids_cache is not None:
            return self._live_ids_cache
        live = self._all_live_turn_and_run_ids()
        try:
            for r in self.query(
                "SELECT dedupe_key FROM message_deliveries "
                "WHERE dedupe_key >= 'quota:' AND dedupe_key < 'quota;'"
            ):
                key = r["dedupe_key"]
                if isinstance(key, str) and key.startswith("quota:"):
                    live.add(key[6:])
        except Exception:
            logging.getLogger(__name__).warning("Quota wait view unavailable for peers")
        if self._shared_snapshot:
            self._live_ids_cache = live
        return live

    def dispatch_peers(self, sender, *, active_since=None):
        cache_key = (sender, active_since)
        if self._shared_snapshot and cache_key in self._dispatch_peers_cache:
            return list(self._dispatch_peers_cache[cache_key])
        # One accepted dispatch per distinct peer, not one row per historical Run.
        if active_since is not None:
            peer_ids = [
                r["recipient_session_id"]
                for r in self.query(
                    "SELECT recipient_session_id FROM session_delegations WHERE sender_session_id=?",
                    sender,
                )
            ]
            if not peer_ids:
                if self._shared_snapshot:
                    self._dispatch_peers_cache[cache_key] = []
                return []
            # For busy coordinators with hundreds/thousands of historical delegations,
            # intersect covering-index scans instead of chasing dead agent_sessions heap rows.
            if len(peer_ids) > 32:
                recent = self._recent_active_sessions(active_since)
                out = [recent[sid] for sid in peer_ids if sid in recent]
                old_ids = [sid for sid in peer_ids if sid not in recent]
                if old_ids:
                    live_ids = self._dispatch_live_ids()
                    live_old = [sid for sid in old_ids if sid in live_ids]
                    for chunk in _chunks(live_old, _IN_BATCH_SIZE):
                        out.extend(
                            self.query(
                                "SELECT id,last_active_at,created_at FROM agent_sessions "
                                f"WHERE id IN ({_placeholders(len(chunk))}) AND status='active'",
                                *chunk,
                            )
                        )
                if self._shared_snapshot:
                    self._dispatch_peers_cache[cache_key] = out
                return list(out)
        sql = (
            "SELECT s.id,s.last_active_at,s.created_at FROM session_delegations d "
            "CROSS JOIN agent_sessions s WHERE d.sender_session_id=? "
            "AND s.id=d.recipient_session_id AND s.status='active'"
        )
        if active_since is None:
            out = list(self.query(sql, sender))
            if self._shared_snapshot:
                self._dispatch_peers_cache[cache_key] = out
            return list(out)
        # Old activity timestamps do not rule out a Turn still in progress. Probe
        # the same Session-keyed live indexes as live_state, without hydrating rows.
        filtered = (
            sql + " AND (coalesce(s.last_active_at,s.created_at)>=? OR EXISTS (SELECT 1 FROM session_turns "
            "WHERE session_id=s.id AND state in ('starting', 'active')) OR EXISTS (SELECT 1 FROM session_turns "
            "WHERE session_id=s.id AND state='waiting') OR EXISTS (SELECT 1 FROM agent_runs WHERE session_id=s.id "
            f"AND status in ('queued','pending','running','processing') AND {_TURN_RUN})"
        )
        try:
            # Consume the cursor here: even a later row can fail the optional subquery.
            out = list(self.query(
                filtered + " OR EXISTS (SELECT 1 FROM message_deliveries WHERE dedupe_key='quota:' || s.id))",
                sender, active_since,
            ))
            if self._shared_snapshot:
                self._dispatch_peers_cache[cache_key] = out
            return list(out)
        except Exception:
            logging.getLogger(__name__).warning("Quota wait view unavailable for peers")
        out = list(self.query(filtered + ")", sender, active_since))
        if self._shared_snapshot:
            self._dispatch_peers_cache[cache_key] = out
        return list(out)

    def _labels_of(self, handle):
        if self._labels is None:
            from vibe.authorization import default_authorization_context

            # As in the list of the Bots: who only reads this Avibe does not see them.
            self._labels = contact_labels.here(self.conn) if default_authorization_context().can_manage_instance else {}
        return self._labels.get(handle)

    def bot(self, bot, *, detail, all_rows, _batch: _DetailBatch | None = None):
        sid = bot.session_id
        _batch = _batch or _DetailBatch()
        row = self.session(sid)
        state, since = self.state(row, _batch=_batch) if row else ("idle", bot.agent.created_at)
        matters = _matters(bot.directory)
        out = dict(
            handle=bot.handle,
            ref=self.ref(bot.session_id),
            name=bot_display_name(bot.agent, "en") or bot.handle,
            session_id=bot.session_id,
            state=state,
            state_since=since,
            state_age_seconds=_seconds(self.now, since),
            **({"waiting_for_quota": _batch.quota_waits[sid]} if sid in _batch.quota_waits else {}),
            matter_count=len(matters),
            in_hand=self.in_hand(sid, _batch),
            **({"labels": contact_labels.ordered(labels)} if (labels := self._labels_of(bot.handle)) else {}),
        )
        if detail:
            open_ids, more_open = self.children(bot.session_id)
            hours = 24 if all_rows else 6
            cutoff = _stamp(self.now - timedelta(hours=hours))
            open_set = set(open_ids)
            peer_rows = [
                (r["last_active_at"] or r["created_at"], r["id"])
                for r in self.dispatch_peers(bot.session_id, active_since=cutoff)
                if r["id"] not in open_set and not self.hidden(r["id"])
            ]
            live_peers = self._live_peer_ids([sid for _, sid in peer_rows]) if peer_rows else set()
            if live_peers:
                live_ranked = [sid for _, sid in sorted((p for p in peer_rows if p[1] in live_peers), reverse=True)]
                open_ids = [*open_ids, *live_ranked]
                open_set.update(live_peers)
            recent_ids = [
                peer_sid
                for _, peer_sid in nlargest(COUNT_WINDOW + 1, (p for p in peer_rows if p[1] not in open_set))
            ]
            more_recent = len(recent_ids) > COUNT_WINDOW
            cap = ALL_LIMIT if all_rows else ROW_LIMIT
            shown_open = open_ids[:cap]
            shown_recent = recent_ids[:cap]
            detail_batch = _DetailBatch()
            self._prefetch_details([*shown_open, *shown_recent], detail_batch)
            out.update(
                matters=matters[: ALL_LIMIT if all_rows else 4],
                open_count=min(len(open_ids), COUNT_WINDOW),
                open_count_is_lower_bound=more_open,
                dispatched=[self.detail(i, _batch=detail_batch) for i in shown_open if self.session(i)],
                recent_count=min(len(recent_ids), COUNT_WINDOW),
                recent_count_is_lower_bound=more_recent,
                recent_hours=hours,
                recent=[self.detail(i, _batch=detail_batch) for i in shown_recent if self.session(i)],
            )
            return self._with_when(out, sid)
        return out

    def _activity_sets(self, cutoff: str):
        """``(activity, recent, live)``: lightweight ids only, never a history scan."""
        if self._shared_snapshot and (cached := self._activity_sets_cache.get(cutoff)) is not None:
            return dict(cached[0]), set(cached[1]), set(cached[2])
        from storage import empty_topic
        from vibe.authorization import default_authorization_context

        # Rank only lightweight identities. A full Session (including its own
        # line and Project) is needed only for the caller or for a displayed row.
        viewer_key = empty_topic.creator_key(default_authorization_context())
        activity = {
            r["id"]: r["last_active_at"]
            for r in self.query(
                "SELECT id,last_active_at FROM agent_sessions WHERE status='active' AND visibility!='topic' "
                "AND (NOT json_valid(metadata_json) OR json_extract(metadata_json,'$.opened_empty_by') IS NULL "
                "OR json_extract(metadata_json,'$.opened_empty_by')=?) "
                "AND last_active_at>=? ORDER BY last_active_at DESC LIMIT ?",
                viewer_key,
                cutoff,
                COUNT_WINDOW + 1,
            )
        }
        recent = set(activity)

        try:
            live = set(quota_waits.candidates(self.conn, ALL_LIMIT + len(self.bots) + 1))
        except Exception:
            logging.getLogger(__name__).warning("Quota wait view unavailable for roster candidates")
            live = set()
        # Match the live-only partial indexes; terminal history is never visited.
        for index, predicate in (
            ("uq_session_turns_live_session", "state in ('starting', 'active')"),
            ("uq_session_turns_waiting_successor", "state = 'waiting'"),
        ):
            live.update(
                r["session_id"]
                for r in self.query(
                    f"SELECT session_id FROM session_turns INDEXED BY {index} "
                    f"WHERE {predicate} ORDER BY created_at DESC LIMIT ?",
                    ALL_LIMIT + len(self.bots) + 1,
                )
            )
        for state in ("queued", "pending", "running", "processing"):
            live.update(
                r["session_id"]
                for r in self.query(
                    "SELECT DISTINCT +session_id AS session_id FROM agent_runs WHERE unlikely(status=?) "
                    f"AND +session_id IS NOT NULL AND {_TURN_RUN} LIMIT ?",
                    state,
                    ALL_LIMIT + len(self.bots) + 1,
                )
            )
        if self._shared_snapshot:
            self._activity_sets_cache[cutoff] = (dict(activity), set(recent), set(live))
        return activity, recent, live

    @track_read_op("who_snapshot")
    def snapshot(self, *, session_id=None, handle=None, address=None, query=None, all_rows=False):
        # A roster may request several separate batches of one owner each.
        self._shared_snapshot = session_id is None and handle is None and address is None
        self._bodies.clear()
        try:
            return self._snapshot(
                session_id=session_id, handle=handle, address=address, query=query, all_rows=all_rows,
            )
        finally:
            self._shared_snapshot = False
            self._task_owners = None
            self._bodies.clear()
            self._dispatch_peers_cache.clear()
            self._recent_active_cache.clear()
            self._live_ids_cache = None
            self._activity_sets_cache.clear()
            self._children_cache.clear()

    def _with_when(self, detail, sid):
        line = self.conn.exec_driver_sql('SELECT line FROM session_message_when WHERE session_id=?', (sid,)).scalar()
        if line:
            detail['when'] = line
        return detail

    def _snapshot(self, *, session_id, handle, address, query, all_rows):
        if query is not None and query.strip():
            return self.search(query.strip(), all_rows=all_rows)
        if address is not None:
            if "/" in address:
                head, _, tail = address.partition("/")
                if head and re.fullmatch(r"[1-9][0-9]{0,18}", tail) and int(tail) < 2**63:
                    address = head
            if is_partner_topic(address):
                if all_rows:
                    raise ValueError("--all cannot be used with a Session id.")
                from storage.workbench_sessions_service import get_active_session

                try:
                    topic = get_active_session(self.conn, address)
                except (LookupError, PermissionError):
                    raise WhoNotFound(f'No Bot or Session "{address}".') from None
                return {"session": dict(self.detail(address), partner=topic["partner"])}
            if not self.hidden(address) and self.session(address):
                if all_rows:
                    raise ValueError("--all cannot be used with a Session id.")
                return {"session": self._with_when(self.detail(address), address)}
            bot = next((b for b in self.bots.values() if b.handle == address), None)
            if bot is not None:
                return {"bot": self.bot(bot, detail=True, all_rows=all_rows)}
            raise WhoNotFound(f'No Bot or Session "{address}".')
        if session_id is not None:
            if is_partner_topic(session_id):
                from storage.workbench_sessions_service import get_active_session

                try:
                    topic = get_active_session(self.conn, session_id)
                except (LookupError, PermissionError):
                    raise WhoNotFound(session_id) from None
                return {"session": dict(self.detail(session_id), partner=topic["partner"])}
            return {"session": self._with_when(self.detail(session_id), session_id)}
        if handle is not None:
            bot = next((b for b in self.bots.values() if b.handle == handle), None)
            if not bot:
                raise WhoNotFound(f"No Bot @<bot:{handle}>. vibe bot list shows the Bots.")
            card = self.bot(bot, detail=True, all_rows=all_rows)
            from core.mail_box import describe
            describe(self.conn, card, bot.handle, own=bot.session_id == self.caller)
            return {"bot": card}
        if self.caller and self.session(self.caller):
            out = self.tree(all_rows=all_rows)
            tree_ids = out.pop("_ids")
            if self.caller in self.bots:
                from core.mail_box import describe
                handle = self.bots[self.caller].handle
                describe(self.conn, out["you"], handle, own=True, group=out if all_rows else None)
            if all_rows:
                out.update(self.everyone(all_rows=True, exclude=tree_ids))
            return out
        return self.everyone(all_rows=all_rows)

    def _all_live_turn_and_run_ids(self) -> set[str]:
        """All Session ids with live Turns or live turn-bearing Agent Runs via live/type+status indexes."""
        live: set[str] = set()
        for index, predicate in (
            ("uq_session_turns_live_session", "state in ('starting', 'active')"),
            ("uq_session_turns_waiting_successor", "state = 'waiting'"),
        ):
            live.update(
                r["session_id"]
                for r in self.query(f"SELECT session_id FROM session_turns INDEXED BY {index} WHERE {predicate}")
            )
        live.update(
            r["session_id"]
            for r in self.query(
                "SELECT DISTINCT +session_id AS session_id FROM agent_runs "
                f"WHERE unlikely(status IN ({_LIVE_STATUSES_SQL})) AND +session_id IS NOT NULL AND {_TURN_RUN}"
            )
        )
        return live

    def _all_live_ids(self) -> set[str]:
        """All live Session ids from live-only partial indexes, uncapped for search."""
        try:
            live = set(quota_waits.candidates(self.conn, None))
        except Exception:
            logging.getLogger(__name__).warning("Quota wait view unavailable for search candidates")
            live = set()
        live.update(self._all_live_turn_and_run_ids())
        return live

    def search(self, query: str, *, all_rows: bool = False) -> dict:
        """Search strictly the caller's visible projection across all Sessions active in the last 24h (or live)."""
        from storage import empty_topic
        from vibe.authorization import default_authorization_context

        words = [word.casefold() for word in query.split() if word]
        if not words:
            return self._snapshot(session_id=None, handle=None, address=None, query=None, all_rows=all_rows)
        cutoff = _stamp(self.now - timedelta(hours=24))
        viewer_key = empty_topic.creator_key(default_authorization_context())
        activity = {
            r["id"]: r["last_active_at"] or r["created_at"]
            for r in self.query(
                "SELECT id, last_active_at, created_at FROM agent_sessions "
                "WHERE status='active' AND visibility!='topic' "
                "AND (NOT json_valid(metadata_json) OR json_extract(metadata_json,'$.opened_empty_by') IS NULL "
                "OR json_extract(metadata_json,'$.opened_empty_by')=?) "
                "AND last_active_at>=? ORDER BY last_active_at DESC",
                viewer_key,
                cutoff,
            )
        }
        live = self._all_live_ids()
        if self.caller and (caller_row := self.session(self.caller)):
            activity.setdefault(self.caller, caller_row["last_active_at"] or caller_row["created_at"])
        candidates = [
            sid
            for sid in dict.fromkeys((*activity, *live))
            if sid and sid not in self.bots and not is_partner_topic(sid) and not self.hidden(sid)
        ]
        batch = _DetailBatch()
        self._prefetch_sessions(candidates)
        valid_rows = [
            row
            for sid in candidates
            if (row := self._sessions.get(sid)) is not None and row["status"] == "active"
        ]
        self._prefetch_own(valid_rows, batch)
        fresh_sids = {
            row["id"] for row in valid_rows if (own := self.own(row, _batch=batch)) and not own["possibly_stale"]
        }
        goals, provenance = self._prefetch_inputs(
            [row["id"] for row in valid_rows], batch, fresh_sids=fresh_sids, include_results=False,
        )
        self._hydrate(goals.values(), provenance)
        matched_ids: list[str] = []
        for row in valid_rows:
            sid = row["id"]
            own = self.own(row, _batch=batch)
            fresh = bool(own and not own["possibly_stale"])
            _, _, goal = self.inputs(sid, need_goal=not fresh, _batch=batch)
            title = _cut(_single(row["title"] or "") or sid)
            doing_text = own["text"] if fresh else goal
            haystack = " ".join(
                str(part)
                for part in (sid, self.ref(sid), title, doing_text, row["project"] or "")
                if part
            ).casefold()
            if any(word in haystack for word in words):
                matched_ids.append(sid)
        matched_ids.sort(
            key=lambda sid: (activity.get(sid) or self._sessions[sid]["created_at"] or "", sid), reverse=True,
        )
        shown_ids = matched_ids[:QUERY_LIMIT]
        detail_batch = _DetailBatch()
        self._prefetch_details(shown_ids, detail_batch)
        matched_sessions = [self.detail(sid, _batch=detail_batch) for sid in shown_ids if self.session(sid)]

        bot_sids = [b.session_id for b in self.bots.values()]
        bot_batch = _DetailBatch()
        self._prefetch_sessions(bot_sids)
        self._prefetch_states([sid for sid in bot_sids if self._sessions.get(sid)], bot_batch)
        self._prefetch_in_hand(bot_sids, bot_batch)
        matched_bots = []
        for bot_obj in self.bots.values():
            bot_row = self.bot(bot_obj, detail=False, all_rows=False, _batch=bot_batch)
            matters = _matters(bot_obj.directory)
            matching_matters = [m for m in matters if any(word in m.casefold() for word in words)]
            bot_haystack = " ".join((bot_row["handle"], bot_row["name"], bot_row["ref"], *bot_row.get("labels", ()))).casefold()
            if matching_matters or any(word in bot_haystack for word in words):
                matched_bots.append({**bot_row, "matching_matters": matching_matters[:4]})
        result = dict(
            query=query,
            sessions=matched_sessions,
            bots=matched_bots,
            remaining=max(0, len(matched_ids) - len(shown_ids)),
        )
        if self.caller in self.bots:  # As in the whole list: whoever can have a mailbox sees his contacts.
            from core.mail_box import found
            if friends := found(self.conn, self.bots[self.caller].handle, words):
                result["friends"] = friends
        return result

    def _waiting_on_caller(self):
        """Senders that wait on the caller, each with the latest thing it asked.

        The same two edges ``yours`` reads (an open pair; a live reverse request
        the pair does not yet show), seeked by recipient, one row per sender.
        """
        asked: dict[str, tuple[str, str, str]] = {}
        pairs = list(
            self.query(
                "SELECT sender_session_id, message_id, run_id FROM session_delegations "
                "INDEXED BY ix_delegations_recipient_message WHERE recipient_session_id=? AND state='open' LIMIT ?",
                self.caller,
                COUNT_WINDOW + 1,
            )
        )
        # Even created_at can sit behind megabytes of overflow pages. Reject
        # archived senders before touching their Runs, not just before display.
        live = {}
        self._prefetch_active_at(live, [p["sender_session_id"] for p in pairs])
        pairs = [p for p in pairs if live.get(p["sender_session_id"]) and p["sender_session_id"] != self.caller
                 and not self.hidden(p["sender_session_id"])]
        # What a sender asked is the text of the Run it sent. The pair's Message can be
        # one body several senders' requests were merged into, so it is only the fallback.
        runs = {}
        for chunk in _chunks([p["run_id"] for p in pairs if p["run_id"]], _IN_BATCH_SIZE):
            for row in self.query(
                "SELECT id, created_at at FROM agent_runs "
                f"WHERE id IN ({_placeholders(len(chunk))})",
                *chunk,
            ):
                runs[row["id"]] = row
        bodies = {}
        for chunk in _chunks([p["message_id"] for p in pairs if p["run_id"] not in runs], _IN_BATCH_SIZE):
            for row in self.query(
                "SELECT id, coalesce(delivered_at,created_at) at FROM messages "
                f"WHERE id IN ({_placeholders(len(chunk))})", *chunk
            ):
                bodies[row["id"]] = row
        for p in pairs:
            msg = runs.get(p["run_id"]) or bodies.get(p["message_id"])
            at = msg["at"] if msg else ""
            if msg and at >= asked.get(p["sender_session_id"], ("",))[0]:
                kind = "run" if p["run_id"] in runs else "message"
                asked[p["sender_session_id"]] = (at, msg["id"], kind)
            else:
                asked.setdefault(p["sender_session_id"], (at, "", "dispatch"))
        for row in self.query(
            "SELECT r.source_actor, r.id, r.created_at at FROM agent_runs r "
            f"INDEXED BY ix_who_runs_incoming WHERE r.session_id=? AND r.status IN ({_LIVE_STATUSES_SQL}) "
            f"AND {_DISPATCH_WAIT} LIMIT ?",
            self.caller,
            COUNT_WINDOW + 1,
        ):
            sender = row["source_actor"]
            if sender and row["at"] >= asked.get(sender, ("",))[0]:
                asked[sender] = (row["at"], row["id"], "run")
        # An archived Session keeps its open pair; it no longer waits on anyone.
        self._prefetch_active_at(live, list(asked))
        asked = {sid: v for sid, v in asked.items() if sid != self.caller and live.get(sid) and not self.hidden(sid)}
        ranked = sorted(asked.items(), key=lambda kv: (kv[1][0], kv[0]), reverse=True)
        return ranked, len(asked) > COUNT_WINDOW

    def tree(self, *, all_rows):
        """The caller's own tree: what waits on it, what it dispatched, what it waits on."""
        hours = 24 if all_rows else 6
        cap = ALL_LIMIT if all_rows else ROW_LIMIT
        cutoff = _stamp(self.now - timedelta(hours=hours))
        asks, asks_lower = self._waiting_on_caller()
        children, more_children = self.children(self.caller)
        peers = {
            r["id"]: r["last_active_at"] or r["created_at"]
            for r in self.dispatch_peers(self.caller, active_since=cutoff)
            if r["id"] != self.caller and not self.hidden(r["id"])
        }
        activity: dict[str, str | None] = dict(peers)
        self._prefetch_active_at(activity, [c for c in children if c not in activity])
        # An open pair outlives the work: an archived child is not live, and an idle one older than
        # the window is not recent. Keep open waits / live peers separate from idle recent peers.
        open_kids = [c for c in children if c != self.caller and activity.get(c)]
        old_kids = [c for c in open_kids if activity[c] < cutoff]
        live_old = self._live_peer_ids(old_kids) if old_kids else set()
        open_set = {c for c in open_kids if activity[c] >= cutoff or c in live_old}
        recent_peers = [sid for sid in peers if sid not in open_set]
        live_recent = self._live_peer_ids(recent_peers) if recent_peers else set()
        open_mine = open_set | live_recent
        recent_mine = set(peers) - open_mine
        mine = open_mine | recent_mine
        open_ranked = sorted(((activity.get(sid) or "", sid) for sid in open_mine), reverse=True)
        recent_ranked = sorted(((activity.get(sid) or "", sid) for sid in recent_mine), reverse=True)
        dispatched_ids = [sid for _, sid in open_ranked[:cap]]
        recent_ids = [sid for _, sid in recent_ranked[:cap]]
        shown_asks = asks[:cap]
        batch = _DetailBatch()
        wanted = [*dispatched_ids, *recent_ids, *(sid for sid, _ in shown_asks), self.caller]
        self._prefetch_sessions(wanted)
        self._prefetch_states([sid for sid in wanted if self._sessions.get(sid)], batch)
        self._prefetch_details(wanted, batch, ask_ids=[mid for _, (_, mid, kind) in shown_asks if kind == "message"])
        # One winning Run per visible sender, not the entire count window.
        # Slicing raw Markdown in SQL would change labels and footer handling.
        run_ids = [rid for _, (_, rid, kind) in shown_asks if kind == "run"]
        run_text = {}
        for chunk in _chunks(run_ids, _IN_BATCH_SIZE):
            for row in self.query(
                "SELECT id, coalesce(message,prompt) content_text FROM agent_runs "
                f"WHERE id IN ({_placeholders(len(chunk))})", *chunk,
            ):
                run_text[row["id"]] = _snippet(row)
        ask_rows = []
        for sid, (at, text, kind) in shown_asks:
            if kind == "run":
                text, kind = run_text.get(text, ""), "dispatch"
            elif kind == "message":
                text, kind = _snippet(self._bodies[text]), "dispatch"
            if self.session(sid):
                ask_rows.append(
                    {**self.detail(sid, _batch=batch), "ask": dict(text=text or None, age_seconds=_seconds(self.now, at), kind=kind)}
                )
        you = self.detail(self.caller, _batch=batch)
        dispatched = [self.detail(sid, _batch=batch) for sid in dispatched_ids if self.session(sid)]
        recent_dispatched = [self.detail(sid, _batch=batch) for sid in recent_ids if self.session(sid)]
        others = None
        if not all_rows:
            _, recent, live = self._activity_sets(cutoff)
            known = set(self.bots) | mine | {sid for sid, _ in asks} | {self.caller}
            others = len((recent | live) - known)
        return dict(
            you=you,
            waiting_on_you=ask_rows,
            waiting_on_you_more=max(0, min(len(asks), COUNT_WINDOW) - len(ask_rows)),
            waiting_on_you_is_lower_bound=asks_lower,
            dispatched=dispatched,
            dispatched_more=max(0, len(open_mine) - len(dispatched)),
            dispatched_is_lower_bound=more_children,
            recent_dispatched=recent_dispatched,
            recent_dispatched_more=max(0, len(recent_mine) - len(recent_dispatched)),
            waiting_on=you["waits_detail"] | dict(waits=you["waits"]),
            others=others,
            hours=hours,
            _ids=set(mine) | {sid for sid, _ in asks},
        )

    def everyone(self, *, all_rows=False, exclude=frozenset()):
        cap = ALL_LIMIT if all_rows else ROW_LIMIT
        hours = 24 if all_rows else 6
        cutoff = _stamp(self.now - timedelta(hours=hours))
        activity, recent, live = self._activity_sets(cutoff)
        yours = set()
        batch = _DetailBatch()
        caller = self.session(self.caller) if self.caller else None
        if self.caller and caller:
            if caller["project_id"]:
                viewer_key = self._viewer_empty_key()
                for r in self.query(
                    "SELECT id,last_active_at FROM agent_sessions WHERE scope_id=? AND status='active' AND visibility!='topic' "
                    "AND (NOT json_valid(metadata_json) OR json_extract(metadata_json,'$.opened_empty_by') IS NULL "
                    "OR json_extract(metadata_json,'$.opened_empty_by')=?) "
                    "AND last_active_at>=? ORDER BY last_active_at DESC LIMIT ?",
                    caller["project_id"],
                    viewer_key,
                    _stamp(self.now - timedelta(hours=1)),
                    ALL_LIMIT + len(self.bots) + 1,
                ):
                    activity[r["id"]] = r["last_active_at"]
                    yours.add(r["id"])
            children, _ = self.children(self.caller)
            yours.update(children)
            # Lead with this caller's distinct peers, not a sample of the entire
            # machine or the time a receipt last touched the pair. Filter by the
            # same cutoff/live window we display so coordinators never scan dead
            # historical peers only to discard them below.
            for r in self.dispatch_peers(self.caller, active_since=cutoff):
                sid = r["id"]
                activity[sid] = r["last_active_at"] or r["created_at"]
                yours.add(sid)
            # A caller can be awaited by multiple senders, not just its first
            # dispatcher. Seek this recipient's peer records, not global opens.
            yours.update(
                r["sender_session_id"]
                for r in self.query(
                    "SELECT sender_session_id FROM session_delegations INDEXED BY ix_delegations_recipient_message "
                    "WHERE recipient_session_id=? AND state='open'",
                    self.caller,
                )
            )
            # Acceptance can lag dispatch. Stream only this recipient's live
            # Agent Runs, deduplicating senders with its already-open pairs.
            yours.update(
                r["source_actor"]
                for r in self.query(
                    "SELECT r.source_actor FROM agent_runs r INDEXED BY ix_who_runs_incoming "
                    f"WHERE r.session_id=? AND r.status IN ({_LIVE_STATUSES_SQL}) AND {_DISPATCH_WAIT}",
                    self.caller,
                )
            )
        self._prefetch_active_at(activity, (yours | live) - set(activity))
        if self.caller and caller:
            # A global live sample can be full of unrelated work. Recent peers
            # already qualify; older peers need a keyed check, never a history read.
            old_yours = [sid for sid in yours - live if (at := activity.get(sid)) and at < cutoff]
            live.update(self._live_peer_ids(old_yours))
        excluded = set(self.bots) | {sid for sid in recent | live | yours if self.hidden(sid)}
        excluded.add(self.caller)
        excluded.update(exclude)
        cutoff_6h = _stamp(self.now - timedelta(hours=6))
        recent_6h = {sid for sid in recent if (activity.get(sid) or "") >= cutoff_6h}
        recent_24h = recent - recent_6h
        section_ids = {"yours": [], "live": [], "recent_6h": [], "recent": []}
        seen = set(excluded)
        groups = [
            ("yours", yours),
            ("live", live),
            ("recent_6h", recent_6h if all_rows else set()),
            ("recent", recent_24h if all_rows else set()),
        ]
        for group, ids in groups:
            ranked = sorted(
                ((at, sid) for sid in set(ids) - seen if (at := activity.get(sid)) and (sid in live or at >= cutoff)),
                reverse=True,
            )[:cap]
            section_ids[group] = [sid for _, sid in ranked]
            seen.update(section_ids[group])
            cap -= len(ranked)
            if not cap:
                break
        winner_sids = [sid for group in ("yours", "live", "recent_6h", "recent") for sid in section_ids[group]]
        bot_sids = [b.session_id for b in self.bots.values()]
        self._prefetch_sessions([*winner_sids, *bot_sids])
        # Leave out any row that is private to another principal or disappeared since ranking,
        # never raising WhoNotFound while building another caller's roster.
        section_ids = {
            group: [sid for sid in sids if self._sessions.get(sid) is not None]
            for group, sids in section_ids.items()
        }
        winner_sids = [sid for group in ("yours", "live", "recent_6h", "recent") for sid in section_ids[group]]
        self._prefetch_states(
            [sid for sid in [*winner_sids, *bot_sids] if not self.hidden(sid) and self._sessions.get(sid)],
            batch,
        )
        self._prefetch_in_hand(bot_sids, batch)
        self._prefetch_details(winner_sids, batch)
        sections = {group: [self.detail(sid, _batch=batch) for sid in sids] for group, sids in section_ids.items()}
        return dict(
            bots=[self.bot(b, detail=False, all_rows=False, _batch=batch) for b in self.bots.values()],
            sessions=sections,
            remaining=len(set(recent) - seen),
            remaining_is_lower_bound=len(recent) > COUNT_WINDOW,
            hours=hours,
        )
