"""Bounded, read-through projection for the local Harness roster; no per-Turn writer."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from heapq import nlargest
import os
import re
import stat
from pathlib import Path

from sqlalchemy.engine import Connection

from core.bots import bot_display_name, list_bots_in
from vibe.message_identity import INPUT_TURN_AUTHOR_TYPES
from storage.agent_session_rows import hidden_bot_session_ids, is_bot_session_id
from storage.messages_service import normalize_transcript_text

ROW_LIMIT = 12
ALL_LIMIT = 100
LINE_LIMIT = 160
# A count past the inspection window is a lower bound, never a history scan.
COUNT_WINDOW = 1000
MEMORY_BYTES = 64 * 1024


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
    return " ".join("".join(c if c.isprintable() else " " for c in text).split())


def _cut(text: str, size: int = 100) -> str:
    if len(text) <= size:
        return text
    # Keep complete words (including a marker or URL); fall back to an ellipsis
    # when a single unbroken token exceeds the entire width.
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


def set_line(conn: Connection, session_id: str, line: str | None, now: datetime) -> None:
    if is_bot_session_id(session_id) and session_id in hidden_bot_session_ids(conn, can_read=True):
        raise WhoNotFound(f"No Session {session_id}.")
    if line is not None:
        if not line.strip():
            raise ValueError("Write the line, or pass --clear to remove it.")
        if len(line) > LINE_LIMIT or not line.isprintable():
            raise ValueError(
                f"Keep it to one line of at most {LINE_LIMIT} characters; it is what others see about you."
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


_SESSION = """SELECT s.id, s.status, s.scope_id, substr(s.title,1,200) title, s.created_at,
 s.last_active_at, w.line who_line, w.set_at who_set_at, p.display_name project, p.id project_id
 FROM agent_sessions s LEFT JOIN session_who_lines w ON w.session_id=s.id
 LEFT JOIN scopes p ON p.id=s.scope_id AND p.platform='avibe' AND p.scope_type='project'
 WHERE s.id=?"""
_LIVE_STATUSES = ("running", "processing", "queued", "pending")
_TURN_RUN = """run_type in ('agent_run','scheduled','task_run','watch','hook_send','webhook','task_escalation')
AND NOT (run_type in ('scheduled','task_run') AND CASE WHEN json_valid(metadata_json)
 THEN coalesce(json_type(metadata_json,'$.command')='object',0) ELSE 0 END)"""
# Read the same wait edge from either end. A synchronous reverse request is
# a wait even after acceptance closed the original pair; an ordinary reply
# or informational send is not a new delegation.
_DISPATCH_WAIT = """r.source_kind='agent' AND r.run_type='agent_run' AND r.session_id!=r.source_actor
 AND (r.callback_session_id=r.source_actor AND r.callback_status IS NULL OR (
 NOT EXISTS (SELECT 1 FROM message_deliveries d WHERE d.id=r.delivery_id AND d.state='accepted')
 AND NOT EXISTS (SELECT 1 FROM session_delegations p WHERE p.sender_session_id=r.session_id
 AND p.recipient_session_id=r.source_actor) AND NOT EXISTS (SELECT 1 FROM session_delegations p
 WHERE p.sender_session_id=r.source_actor AND p.recipient_session_id=r.session_id AND p.run_id=r.id)
 AND CASE WHEN json_valid(r.metadata_json) THEN coalesce(json_extract(r.metadata_json,'$.no_reply'),0)=0
 ELSE 1 END))"""
_MSG_FIELDS = """id, coalesce(delivered_at,created_at) at, content_text, content_json, type,
 CASE WHEN json_valid(metadata_json) THEN coalesce(json_extract(metadata_json,
 '$.scheduled_provenance.platform_specific.task_execution_id'),json_extract(metadata_json,
 '$.merged_harness_sources[0].task_execution_id')) END run_id"""


class Roster:
    def __init__(self, conn: Connection, caller: str | None, now: datetime):
        self.conn, self.caller, self.now = conn, caller, now
        self.bots = {b.session_id: b for b in list_bots_in(conn)}
        self._sessions = {}
        self._hidden_bots = None

    def hidden(self, sid):
        # A retained Bot conversation is hidden, not an ordinary background lane.
        # Only Bot-namespace candidates outside the current catalog need this lookup.
        if not is_bot_session_id(sid) or sid in self.bots:
            return False
        if self._hidden_bots is None:
            self._hidden_bots = hidden_bot_session_ids(self.conn, can_read=True)
        return sid in self._hidden_bots

    def query(self, sql, *args):
        return self.conn.exec_driver_sql(sql, args).mappings()

    def session(self, sid):
        if self.hidden(sid):
            return None
        if sid not in self._sessions:
            self._sessions[sid] = self.query(_SESSION, sid).first()
        return self._sessions[sid]

    def ref(self, sid):
        bot = self.bots.get(sid)
        return f"@<bot:{bot.handle}>" if bot else f"#<{sid}>"

    def message(self, sid, kind, *, author, first=False):
        # Two plain-column seeks implement transcript coalesce(delivered_at,created_at)
        # order, including legacy rows without an acceptance timestamp.
        order = "ASC" if first else "DESC"
        ends = []
        for where, column in [("IS NULL", "created_at"), ("IS NOT NULL", "delivered_at")]:
            row = self.query(
                f"SELECT {_MSG_FIELDS} FROM messages WHERE session_id=? AND type=? AND author=? "
                f"AND delivered_at {where} ORDER BY {column} {order}, id {order} LIMIT 1",
                sid,
                kind,
                author,
            ).first()
            if row:
                ends.append(row)
        return (min if first else max)(ends, key=lambda r: (r["at"], r["id"]), default=None)

    def inputs(self, sid):
        first = min(
            (r for a, k in INPUT_TURN_AUTHOR_TYPES if (r := self.message(sid, k, author=a, first=True))),
            key=lambda r: (r["at"], r["id"]),
            default=None,
        )
        parent = None
        if first and first["type"] == "harness" and first["run_id"]:
            parent = self.conn.exec_driver_sql(
                "SELECT source_actor FROM agent_runs WHERE id=? AND source_kind='agent'", (first["run_id"],)
            ).scalar()
        if not first:
            # A newly reserved Session has Run provenance before the delivery ledger
            # has a Message. Do not attribute a subsequent queue entry to its creator.
            arrivals = [
                r
                for status in _LIVE_STATUSES
                if (
                    r := self.query(
                        "SELECT source_actor,source_kind,coalesce(message,prompt) content_text,created_at,id FROM agent_runs "
                        "WHERE session_id=? AND status=? AND run_type='agent_run' ORDER BY created_at,id LIMIT 1",
                        sid,
                        status,
                    ).first()
                )
            ]
            if arrivals:
                run = min(arrivals, key=lambda r: (r["created_at"], r["id"]))
                return run["source_actor"] if run["source_kind"] == "agent" else None, False, _snippet(run)
        choices = [first, self.message(sid, "user", author="user"), self.message(sid, "annotation", author="harness")]
        # One assignment per distinct inbound sender, not one row per historical
        # dispatch. Read only timestamps by Message PK, then fetch the winner's body.
        # A queued Message's id predates acceptance; a receipt can change pair.updated_at.
        assignment = max(
            self.query(
                "SELECT m.id,coalesce(m.delivered_at,m.created_at) at FROM session_delegations d "
                "CROSS JOIN messages m WHERE d.recipient_session_id=? AND m.id=d.message_id",
                sid,
            ),
            key=lambda r: (r["at"], r["id"]),
            default=None,
        )
        if assignment:
            choices.append(self.query(f"SELECT {_MSG_FIELDS} FROM messages WHERE id=?", assignment["id"]).first())
        goal = max((r for r in choices if r), key=lambda r: (r["at"], r["id"]), default=None)
        return parent, bool(first and first["type"] == "user"), _snippet(goal)

    def live_state(self, sid):
        """A Session-keyed liveness probe, independent of global roster samples."""
        live = self.query(
            "SELECT coalesce(started_at,created_at) at FROM session_turns WHERE session_id=? "
            "AND state in ('starting', 'active') LIMIT 1",
            sid,
        ).first()
        if live:
            return "running", live["at"]
        for status in ("running", "processing", "queued", "pending"):
            run = self.query(
                "SELECT coalesce(started_at,created_at) at FROM agent_runs WHERE session_id=? "
                f"AND status=? AND {_TURN_RUN} LIMIT 1",
                sid,
                status,
            ).first()
            if run:
                return ("queued" if status in ("queued", "pending") else "running"), run["at"]
        waiting = self.query(
            "SELECT created_at FROM session_turns WHERE session_id=? AND state='waiting' LIMIT 1", sid
        ).first()
        return ("queued", waiting["created_at"]) if waiting else None

    def state(self, row):
        sid = row["id"]
        if live := self.live_state(sid):
            return live
        turn = self.query(
            "SELECT terminal_at FROM session_turns WHERE session_id=? ORDER BY created_at DESC,id DESC LIMIT 1", sid
        ).first()
        return "idle", (turn and turn["terminal_at"]) or row["last_active_at"] or row["created_at"]

    def own(self, row):
        at = row["who_set_at"]
        start = _instant(at)
        if not row["who_line"] or start is None:
            return None
        # Include the Turn in progress at set time in elapsed activity, but not
        # as a later Turn. Idle time between Turns never ages out the own line.
        sid = row["id"]
        fields = "created_at, started_at, terminal_at, state"
        before = self.query(
            f"SELECT {fields} FROM session_turns WHERE session_id=? AND start_receipt_outcome='accepted' AND started_at<=? "
            "ORDER BY started_at DESC,id DESC LIMIT 1",
            sid,
            at,
        ).first()
        after = list(
            self.query(
                f"SELECT {fields} FROM session_turns WHERE session_id=? AND start_receipt_outcome='accepted' AND started_at>? "
                "ORDER BY started_at,id LIMIT ?",
                sid,
                at,
                ALL_LIMIT + 1,
            )
        )
        elapsed = timedelta()
        for turn in ([before] if before else []) + after:
            began = _instant(turn["started_at"])
            end = _instant(turn["terminal_at"]) or self.now
            if began:
                elapsed += max(timedelta(), end - max(start, began))
        return dict(
            text=row["who_line"],
            set_at=at,
            age_seconds=_seconds(self.now, at),
            turns_since=min(len(after), ALL_LIMIT),
            more_turns=len(after) > ALL_LIMIT,
            possibly_stale=len(after) >= 3 or elapsed >= timedelta(hours=2),
        )

    def tasks(self, sid, *, preview_slots):
        # A pure command/create-per-run Task need not have a target Session. Search
        # only armed Tasks and apply Harness's owner/legacy-fallback rule in SQL.
        from sqlalchemy import func, select
        from storage.background import scheduled_definition_owned_by_session_expression
        from storage.models import run_definitions as d

        stmt = (
            select(d.c.id, func.substr(d.c.name, 1, 120))
            .where(
                d.c.definition_type == "scheduled",
                d.c.enabled == 1,
                d.c.deleted_at.is_(None),
                d.c.retired_at.is_(None),
                scheduled_definition_owned_by_session_expression(sid),
            )
            .limit(COUNT_WINDOW + 1)
        )
        names = []
        for did, name in self.conn.execute(stmt):
            if not name and len(names) < preview_slots:
                # Only fetch bodies for displayed message Tasks, never command payloads.
                body = self.conn.exec_driver_sql(
                    "SELECT coalesce(nullif(message,''),prompt) FROM run_definitions WHERE id=? "
                    "AND coalesce(shell_command,'')='' AND coalesce(command_json,'[]')='[]'",
                    (did,),
                ).scalar()
                if body:
                    name = _cut(_single(normalize_transcript_text(body, {}, render_link_labels=True)), 72)
            names.append(_single(name or did))
        return names

    def children(self, sid, *, target=None):
        # If the normal sample overflowed, probe the caller specifically before
        # returning on_caller=False. The display cap is not an absence proof.
        target_params = (target,) if target is not None else ()
        ids = dict.fromkeys(
            r["recipient_session_id"]
            for r in self.query(
                "SELECT recipient_session_id FROM session_delegations WHERE sender_session_id=? AND state='open' "
                + ("AND recipient_session_id=? " if target_params else "")
                + "LIMIT ?",
                sid,
                *target_params,
                COUNT_WINDOW + 1,
            )
        )
        for status in _LIVE_STATUSES:
            if len(ids) > COUNT_WINDOW:
                break
            for r in self.query(
                f"SELECT DISTINCT r.session_id FROM agent_runs r WHERE {_DISPATCH_WAIT} "
                "AND r.source_actor=? AND r.status=? " + ("AND r.session_id=? " if target_params else "") + "LIMIT ?",
                sid,
                status,
                *target_params,
                COUNT_WINDOW + 1,
            ):
                ids[r["session_id"]] = None
                if len(ids) > COUNT_WINDOW:
                    break
        return [sid for sid in ids if not self.hidden(sid)], len(ids) > COUNT_WINDOW

    def detail(self, sid):
        row = self.session(sid)
        if not row:
            raise WhoNotFound(f"No Session {sid}.")
        parent, user_started, goal = self.inputs(sid)
        state, since = self.state(row)
        own = self.own(row)
        reply = self.message(sid, "result", author="agent")
        last = _snippet(reply, sentence=True)
        title = _cut(_single(row["title"] or "") or sid)
        goal = goal or title
        defs = [
            ("Watch", _single(r["name"] or r["id"]))
            for r in self.query(
                "SELECT id,substr(name,1,120) name FROM run_definitions WHERE session_id=? AND enabled=1 "
                "AND deleted_at IS NULL AND retired_at IS NULL AND definition_type='watch' LIMIT ?",
                sid,
                COUNT_WINDOW + 1,
            )
        ]
        defs.extend(("Task", n) for n in self.tasks(sid, preview_slots=2 - len(defs)))
        children, more_children = self.children(sid)
        waits = [f'{kind} "{_cut(name, 80)}"' for kind, name in defs[:2]]
        if len(defs) > 2:
            n, lower = min(len(defs), COUNT_WINDOW) - 2, len(defs) > COUNT_WINDOW
            waits.append(f"+{n}{'+' if lower else ''} more {'Watch/Task' if n == 1 and not lower else 'Watches/Tasks'}")
        if self.caller and more_children and self.caller not in children:
            matches, _ = self.children(sid, target=self.caller)
            children.extend(matches)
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
        fresh = bool(own and not own["possibly_stale"])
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
            from_session_id=parent,
            **{"from": from_label},
            doing=own["text"] if fresh else goal,
            doing_source="own_line" if fresh else "goal",
            waits_detail=waits_detail,
            own_line=own,
            last=last or None,
            waits=waits,
            project=row["project"],
            started_at=row["created_at"],
            last_active_at=row["last_active_at"] or row["created_at"],
        )

    def dispatch_peers(self, sender, *, active_since=None):
        # One accepted dispatch per distinct peer, not one row per historical Run.
        sql = (
            "SELECT s.id,s.last_active_at,s.created_at FROM session_delegations d "
            "CROSS JOIN agent_sessions s WHERE d.sender_session_id=? "
            "AND s.id=d.recipient_session_id AND s.status='active'"
        )
        if active_since is None:
            return self.query(sql, sender)
        # Old activity timestamps do not rule out a Turn still in progress. Probe
        # the same Session-keyed live indexes as live_state, without hydrating rows.
        return self.query(
            sql + " AND (coalesce(s.last_active_at,s.created_at)>=? OR EXISTS (SELECT 1 FROM session_turns "
            "WHERE session_id=s.id AND state in ('starting', 'active')) OR EXISTS (SELECT 1 FROM session_turns "
            "WHERE session_id=s.id AND state='waiting') OR EXISTS (SELECT 1 FROM agent_runs WHERE session_id=s.id "
            f"AND status in ('queued','pending','running','processing') AND {_TURN_RUN}))",
            sender,
            active_since,
        )

    def bot(self, bot, *, detail, all_rows):
        row = self.session(bot.session_id)
        state, since = self.state(row) if row else ("idle", bot.agent.created_at)
        matters = _matters(bot.directory)
        out = dict(
            handle=bot.handle,
            ref=self.ref(bot.session_id),
            name=bot_display_name(bot.agent, "en") or bot.handle,
            session_id=bot.session_id,
            state=state,
            state_since=since,
            state_age_seconds=_seconds(self.now, since),
            matter_count=len(matters),
        )
        if detail:
            ids, more_children = self.children(bot.session_id)
            # Answering a dispatch ends its wait, not the Session's work. Keep
            # current waits first, then show other active peers of this Bot.
            if not more_children:
                cutoff = _stamp(self.now - timedelta(hours=24 if all_rows else 6))
                seen = set(ids)
                peers = (
                    (r["last_active_at"] or r["created_at"], r["id"])
                    for r in self.dispatch_peers(bot.session_id, active_since=cutoff)
                    if r["id"] not in seen and not self.hidden(r["id"])
                )
                ids.extend(sid for _, sid in nlargest(COUNT_WINDOW + 1 - len(ids), peers))
                more_children = len(ids) > COUNT_WINDOW
            out.update(
                matters=matters[: ALL_LIMIT if all_rows else 4],
                open_count=min(len(ids), COUNT_WINDOW),
                open_count_is_lower_bound=more_children,
                dispatched=[self.detail(i) for i in ids[: ALL_LIMIT if all_rows else ROW_LIMIT] if self.session(i)],
            )
        return out

    def snapshot(self, *, session_id=None, handle=None, all_rows=False):
        if session_id is not None:
            return {"session": self.detail(session_id)}
        if handle is not None:
            bot = next((b for b in self.bots.values() if b.handle == handle), None)
            if not bot:
                raise WhoNotFound(f"No Bot @<bot:{handle}>. vibe bot list shows the Bots.")
            return {"bot": self.bot(bot, detail=True, all_rows=all_rows)}
        cap = ALL_LIMIT if all_rows else ROW_LIMIT
        hours = 24 if all_rows else 6
        cutoff = _stamp(self.now - timedelta(hours=hours))
        # Rank only lightweight identities. A full Session (including its own
        # line and Project) is needed only for the caller or for a displayed row.
        activity = {
            r["id"]: r["last_active_at"]
            for r in self.query(
                "SELECT id,last_active_at FROM agent_sessions WHERE status='active' AND last_active_at>=? "
                "ORDER BY last_active_at DESC LIMIT ?",
                cutoff,
                COUNT_WINDOW + 1,
            )
        }
        recent = set(activity)

        def active_at(sid):
            if sid not in activity:
                activity[sid] = self.conn.exec_driver_sql(
                    "SELECT coalesce(last_active_at,created_at) FROM agent_sessions WHERE id=? AND status='active'",
                    (sid,),
                ).scalar()
            return activity[sid]

        live = set()
        # Match the live-only partial indexes; terminal history is never visited.
        for predicate in ("state in ('starting', 'active')", "state = 'waiting'"):
            live.update(
                r["session_id"]
                for r in self.query(
                    f"SELECT session_id FROM session_turns WHERE {predicate} ORDER BY created_at DESC LIMIT ?",
                    ALL_LIMIT + len(self.bots) + 1,
                )
            )
        for state in ("queued", "pending", "running", "processing"):
            live.update(
                r["session_id"]
                for r in self.query(
                    "SELECT DISTINCT session_id FROM agent_runs WHERE status=? "
                    f"AND session_id IS NOT NULL AND {_TURN_RUN} LIMIT ?",
                    state,
                    ALL_LIMIT + len(self.bots) + 1,
                )
            )
        yours = set()
        if self.caller and (caller := self.session(self.caller)):
            if caller["project_id"]:
                for r in self.query(
                    "SELECT id,last_active_at FROM agent_sessions WHERE scope_id=? AND status='active' "
                    "AND last_active_at>=? ORDER BY last_active_at DESC LIMIT ?",
                    caller["project_id"],
                    _stamp(self.now - timedelta(hours=1)),
                    ALL_LIMIT + len(self.bots) + 1,
                ):
                    activity[r["id"]] = r["last_active_at"]
                    yours.add(r["id"])
            children, _ = self.children(self.caller)
            yours.update(children)
            # Lead with this caller's distinct peers, not a sample of the entire
            # machine or the time a receipt last touched the pair. Each peer costs
            # one Session PK lookup, irrespective of the number of dispatches.
            for r in self.dispatch_peers(self.caller):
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
            for status in _LIVE_STATUSES:
                yours.update(
                    r["source_actor"]
                    for r in self.query(
                        f"SELECT r.source_actor FROM agent_runs r INDEXED BY ix_who_runs_incoming "
                        f"WHERE r.session_id=? AND r.status=? AND {_DISPATCH_WAIT}",
                        self.caller,
                        status,
                    )
                )
            # A global live sample can be full of unrelated work. Recent peers
            # already qualify; older peers need a keyed check, never a history read.
            for sid in yours - live:
                at = active_at(sid)
                if at and at < cutoff and self.live_state(sid):
                    live.add(sid)
        excluded = set(self.bots) | {sid for sid in recent | live | yours if self.hidden(sid)}
        excluded.add(self.caller)
        sections = {"yours": [], "live": [], "recent": []}
        seen = set(excluded)
        for group, ids in [("yours", yours), ("live", live), ("recent", recent if all_rows else [])]:
            ranked = sorted(
                ((at, sid) for sid in set(ids) - seen if (at := active_at(sid)) and (sid in live or at >= cutoff)),
                reverse=True,
            )[:cap]
            sections[group] = [self.detail(sid) for _, sid in ranked]
            seen.update(sid for _, sid in ranked)
            cap -= len(ranked)
            if not cap:
                break
        return dict(
            bots=[self.bot(b, detail=False, all_rows=False) for b in self.bots.values()],
            sessions=sections,
            remaining=len(set(recent) - seen),
            remaining_is_lower_bound=len(recent) > COUNT_WINDOW,
            hours=hours,
        )
