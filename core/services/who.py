"""Bounded, read-through projection for the local Harness roster; no per-Turn writer."""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta, timezone
import os
import re
import stat
from pathlib import Path

from sqlalchemy.engine import Connection

from core.bots import bot_display_name, list_bots_in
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


def _snippet(text: str | None, *, sentence: bool = False) -> str:
    clean = normalize_transcript_text(text or "", {}).strip()
    if not clean:
        return ""
    line = _single(clean.splitlines()[0])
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
            label = re.split(r"[:：](?=\s|`)", m[1], maxsplit=1)[0]
            name = _cut(_single(normalize_transcript_text(label, {})), 80)
            if name:
                names.append(name)
    return names


def set_line(conn: Connection, session_id: str, line: str | None, now: datetime) -> None:
    if line is not None:
        if not line.strip():
            raise ValueError("Write the line, or pass --clear to remove it.")
        if len(line) > LINE_LIMIT or not line.isprintable():
            raise ValueError(
                f"Keep it to one line of at most {LINE_LIMIT} characters; it is what others see about you."
            )
        line = line.strip()
    result = conn.exec_driver_sql(
        "UPDATE agent_sessions SET who_line=?, who_set_at=? WHERE id=?",
        (line, _stamp(now) if line else None, session_id),
    )
    if not result.rowcount:
        raise ValueError(f"No Session {session_id}.")


_SESSION = """SELECT s.id, s.status, s.scope_id, substr(s.title,1,200) title, s.created_at,
 s.last_active_at, s.who_line, s.who_set_at, p.display_name project, p.id project_id
 FROM agent_sessions s LEFT JOIN scopes p ON p.id=s.scope_id AND p.platform='avibe' AND p.scope_type='project'
 WHERE s.id=?"""
_MSG_FIELDS = """id, created_at, content_text, type,
 CASE WHEN json_valid(metadata_json) THEN coalesce(json_extract(metadata_json,
 '$.scheduled_provenance.platform_specific.task_execution_id'),json_extract(metadata_json,
 '$.merged_harness_sources[0].task_execution_id')) END run_id"""


class Roster:
    def __init__(self, conn: Connection, caller: str | None, now: datetime):
        self.conn, self.caller, self.now = conn, caller, now
        self.bots = {b.session_id: b for b in list_bots_in(conn)}
        self._sessions = {}
        self._tasks = None

    def query(self, sql, *args):
        return self.conn.exec_driver_sql(sql, args).mappings()

    def session(self, sid):
        if sid not in self._sessions:
            self._sessions[sid] = self.query(_SESSION, sid).first()
        return self._sessions[sid]

    def ref(self, sid):
        bot = self.bots.get(sid)
        return f"@<bot:{bot.handle}>" if bot else f"#<{sid}>"

    def message(self, sid, kind, *, first=False):
        order = "ASC" if first else "DESC"
        return self.query(
            f"SELECT {_MSG_FIELDS} FROM messages WHERE session_id=? AND type=? "
            f"ORDER BY created_at {order}, id {order} LIMIT 1",
            sid,
            kind,
        ).first()

    def inputs(self, sid):
        first = min(
            (r for k in ("user", "harness", "agent_initiated") if (r := self.message(sid, k, first=True))),
            key=lambda r: (r["created_at"], r["id"]),
            default=None,
        )
        parent = None
        if first and first["type"] == "harness" and first["run_id"]:
            parent = self.conn.exec_driver_sql(
                "SELECT source_actor FROM agent_runs WHERE id=? AND source_kind='agent'", (first["run_id"],)
            ).scalar()
        choices = [first, self.message(sid, "user")]
        # Dispatch pairs keep the latest accepted assignment per sender. Message ids
        # carry acceptance time; an eventual receipt may update the pair but cannot redirect it.
        choices.append(
            self.query(
                "SELECT m.id,m.created_at,m.content_text FROM messages m WHERE m.id=("
                "SELECT message_id FROM session_delegations WHERE recipient_session_id=? "
                "ORDER BY message_id DESC LIMIT 1)",
                sid,
            ).first()
        )
        goal = max((r for r in choices if r), key=lambda r: (r["created_at"], r["id"]), default=None)
        return parent, _snippet(goal["content_text"]) if goal else ""

    def state(self, row):
        sid = row["id"]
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
                "AND status=? AND run_type != 'watch_runtime' LIMIT 1",
                sid,
                status,
            ).first()
            if run:
                return ("queued" if status in ("queued", "pending") else "running"), run["at"]
        if self.query("SELECT id FROM session_turns WHERE session_id=? AND state='waiting' LIMIT 1", sid).first():
            return "queued", row["last_active_at"]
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
            f"SELECT {fields} FROM session_turns WHERE session_id=? AND started_at<=? "
            "ORDER BY started_at DESC,id DESC LIMIT 1",
            sid,
            at,
        ).first()
        after = list(
            self.query(
                f"SELECT {fields} FROM session_turns WHERE session_id=? AND started_at>? "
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

    def tasks(self):
        if self._tasks is None:
            # Bound by the machine's currently armed scheduled definitions only.
            # A pure command/create-per-run Task can have no target Session;
            # its recorded creator owns it until that Session is archived.
            self._tasks = defaultdict(list)
            for task in self.query(
                "SELECT d.id, substr(d.name,1,120) name, coalesce(s.id,d.session_id) owner "
                "FROM run_definitions d LEFT JOIN agent_sessions s ON s.id= "
                "CASE WHEN json_valid(d.metadata_json) THEN trim(json_extract(d.metadata_json, "
                "'$.created_by.caller.session_id')) END AND s.status!='archived' "
                "WHERE d.definition_type='scheduled' AND d.enabled=1 "
                "AND d.deleted_at IS NULL AND d.retired_at IS NULL"
            ):
                self._tasks[task["owner"]].append(_single(task["name"] or task["id"]))
        return self._tasks

    def children(self, sid):
        return [
            r["recipient_session_id"]
            for r in self.query(
                "SELECT recipient_session_id FROM session_delegations "
                "WHERE sender_session_id=? AND state='open' LIMIT ?",
                sid,
                COUNT_WINDOW + 1,
            )
        ]

    def detail(self, sid):
        row = self.session(sid)
        if not row:
            raise ValueError(f"No Session {sid}.")
        parent, goal = self.inputs(sid)
        state, since = self.state(row)
        own = self.own(row)
        reply = self.message(sid, "result")
        last = _snippet(reply["content_text"], sentence=True) if reply else None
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
        defs.extend(("Task", n) for n in self.tasks().get(sid, ()))
        children = self.children(sid)
        waits = [f'{kind} "{_cut(name, 80)}"' for kind, name in defs[:2]]
        if len(defs) > 2:
            waits.append(f"+{len(defs) - 2}")
        waits.extend("you" if c == self.caller else self.ref(c) for c in children[:3])
        if len(children) > 3:
            waits.append(f"+{len(children) - 3}")
        return dict(
            session_id=sid,
            ref=self.ref(sid),
            title=title,
            state=state,
            state_since=since,
            age_seconds=_seconds(self.now, since),
            from_session_id=parent,
            **{"from": "you" if parent and parent == self.caller else self.ref(parent) if parent else "the user"},
            doing=own["text"] if own and not own["possibly_stale"] else goal,
            own_line=own,
            last=last or None,
            waits=waits,
            project=row["project"],
            started_at=row["created_at"],
            last_active_at=row["last_active_at"] or row["created_at"],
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
            state="working" if state == "running" else state,
            age_seconds=_seconds(self.now, since),
            matter_count=len(matters),
        )
        if detail:
            ids = self.children(bot.session_id)
            out.update(
                matters=matters[: ALL_LIMIT if all_rows else 4],
                open_count=len(ids),
                dispatched=[self.detail(i) for i in ids[: ALL_LIMIT if all_rows else ROW_LIMIT] if self.session(i)],
            )
        return out

    def snapshot(self, *, session_id=None, handle=None, all_rows=False):
        if session_id is not None:
            return {"session": self.detail(session_id)}
        if handle is not None:
            bot = next((b for b in self.bots.values() if b.handle == handle), None)
            if not bot:
                raise ValueError(f"No Bot @<bot:{handle}>. vibe bot list shows the Bots.")
            return {"bot": self.bot(bot, detail=True, all_rows=all_rows)}
        cap = ALL_LIMIT if all_rows else ROW_LIMIT
        hours = 24 if all_rows else 6
        cutoff = _stamp(self.now - timedelta(hours=hours))
        recent = [
            r["id"]
            for r in self.query(
                "SELECT id FROM agent_sessions WHERE status='active' AND last_active_at>=? "
                "ORDER BY last_active_at DESC LIMIT ?",
                cutoff,
                COUNT_WINDOW + 1,
            )
        ]
        live = set()
        for state in ("starting", "active", "waiting"):
            live.update(
                r["session_id"]
                for r in self.query(
                    "SELECT session_id FROM session_turns WHERE state=? ORDER BY created_at DESC LIMIT ?",
                    state,
                    ALL_LIMIT + len(self.bots) + 1,
                )
            )
        for state in ("queued", "pending", "running", "processing"):
            live.update(
                r["session_id"]
                for r in self.query(
                    "SELECT DISTINCT session_id FROM agent_runs WHERE status=? "
                    "AND session_id IS NOT NULL AND run_type != 'watch_runtime' LIMIT ?",
                    state,
                    ALL_LIMIT + len(self.bots) + 1,
                )
            )
        yours = set()
        if self.caller and (caller := self.session(self.caller)):
            if caller["project_id"]:
                yours.update(
                    r["id"]
                    for r in self.query(
                        "SELECT id FROM agent_sessions WHERE scope_id=? AND status='active' "
                        "AND last_active_at>=? ORDER BY last_active_at DESC LIMIT ?",
                        caller["project_id"],
                        _stamp(self.now - timedelta(hours=1)),
                        ALL_LIMIT + len(self.bots) + 1,
                    )
                )
            yours.update(self.children(self.caller))
            yours.update(
                r["recipient_session_id"]
                for r in self.query(
                    "SELECT recipient_session_id FROM session_delegations "
                    "WHERE sender_session_id=? AND updated_at>=? ORDER BY updated_at DESC LIMIT ?",
                    self.caller,
                    cutoff,
                    ALL_LIMIT + 1,
                )
            )
            parent, _ = self.inputs(self.caller)
            if parent and (parent in recent or parent in live):
                yours.add(parent)
        excluded = set(self.bots)
        if not all_rows:
            excluded.add(self.caller)
        sections = {}
        seen = set(excluded)
        for group, ids in [("yours", yours), ("live", live), ("recent", recent if all_rows else [])]:
            candidates = [self.session(i) for i in set(ids) - seen]
            rows = sorted(
                (
                    r
                    for r in candidates
                    if r
                    and r["status"] == "active"
                    and (r["id"] in live or (r["last_active_at"] or r["created_at"]) >= cutoff)
                ),
                key=lambda r: (r["last_active_at"] or r["created_at"], r["id"]),
                reverse=True,
            )[:cap]
            sections[group] = [self.detail(r["id"]) for r in rows]
            seen.update(r["id"] for r in rows)
            cap -= len(rows)
            if not cap:
                break
        return dict(
            bots=[self.bot(b, detail=False, all_rows=False) for b in self.bots.values()],
            sessions=sections,
            remaining=len(set(recent) - seen),
            remaining_is_lower_bound=len(recent) > COUNT_WINDOW,
            hours=hours,
        )
