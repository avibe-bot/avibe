"""Resolve a single effective prefix before any carry, capsule or projection read.

An ordinary Session needs just the indexed event seek, never the optional
point store. A return belongs to a physical cut, not to the current label
(or even the source Session's *current* root, for a fork).
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Iterable

from sqlalchemy.engine import Connection

from core.agent_core.harness.store import ContextEntry


@dataclass(frozen=True)
class Boundary:
    session_id: str
    seq: int
    event_id: str
    version_id: str

    @classmethod
    def from_row(cls, sid, row) -> Boundary:
        event, seq, raw, visibility = row
        data = json.loads(raw)
        if visibility != 'context' or data.get('version') != 1 or not isinstance(data.get('version_id'), str):
            raise ValueError('Invalid context return')
        return cls(sid, seq, event, data['version_id'])

    def includes(self, mid, seq, epoch, saved) -> bool:
        return (seq or 0) > self.seq or mid in saved or (seq is None and epoch == self.event_id)

    def marker(self) -> ContextEntry:
        return ContextEntry(self.session_id, self.seq, "context_return", self.event_id,
                            payload={"version": 1, "version_id": self.version_id})

    def read(self, conn: Connection):
        from storage.context_versions import PointError, decode

        body = conn.exec_driver_sql("SELECT body FROM context_versions WHERE id=?", (self.version_id,)).scalar()
        if body is None:
            raise PointError("unavailable")
        return decode(self.version_id, body)


_SEEK = (
    "SELECT id,context_seq,content_json,visibility FROM main.agent_events INDEXED BY ix_agent_events_session_type_context_seq "
    "WHERE session_id = ? AND event_type = 'context_return' AND context_seq IS NOT NULL "
)


def latest(conn: Connection, chain: Iterable[tuple[str, int | None]]) -> Boundary | None:
    """Newest first. Each child's first own seq strictly exceeds its fork point."""
    for member, bound in chain:
        row = conn.exec_driver_sql(
            _SEEK + ("AND context_seq <= ? " if bound is not None else "") + "ORDER BY context_seq DESC LIMIT 1",
            (member, bound) if bound is not None else (member,),
        ).first()
        if row:
            return Boundary.from_row(member, row)
    return None


SETTING_KEY = "experimental.restore_points.enabled"


def bump_display(conn: Connection, sid: str | None) -> None:
    # A PK seek under BEGIN IMMEDIATE, not a count over the Session's lifetime.
    # Even an in-place promotion can change membership with no new context_seq.
    if sid and conn.exec_driver_sql(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='context_display_heads'"
    ).first() and conn.exec_driver_sql(
        "SELECT 1 FROM state_meta WHERE key=? AND value_json='true'", (SETTING_KEY,)
    ).first():
        conn.exec_driver_sql(
            "INSERT INTO context_display_heads SELECT id,1 FROM agent_sessions WHERE id=? AND agent_backend='vibey' "
            "ON CONFLICT(session_id) DO UPDATE SET revision=revision+1", (sid,),
        )


def stamp_message(conn: Connection, sid: str | None, mid: str) -> None:
    """Bind even display-only inserts to a cut, in the same writer transaction.

    Never trust sender metadata, clocks (backdated deliveries) or rowid
    (VACUUM). Epochs live as long as their message, not its point label.
    """
    # Accepted Delivery writes also run on pre-context migration inputs
    # (no context_seq or seek index). A root exists only after a return;
    # forks inheriting a source's base still show all their local messages.
    if not sid or not conn.exec_driver_sql(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='context_roots'"
    ).first():
        return
    bump_display(conn, sid)
    event_id = conn.exec_driver_sql("SELECT event_id FROM context_roots WHERE session_id=?", (sid,)).scalar()
    if event_id:
        conn.exec_driver_sql(
            "INSERT INTO context_message_epochs VALUES (?,?) ON CONFLICT(message_id) DO UPDATE SET event_id=excluded.event_id",
            (mid, event_id),
        )


def display_rows(conn: Connection, sid: str, types):
    """Ordered local membership. Fork ancestry is context, not local Web history."""
    boundary = latest(conn, [(sid, None)])
    fields = "id" if not boundary else "id,context_seq,(SELECT event_id FROM context_message_epochs WHERE message_id=messages.id)"
    rows = conn.exec_driver_sql(
        f"SELECT {fields} FROM messages WHERE session_id=? AND type IN ({','.join('?' for _ in types)}) "
        "ORDER BY created_at,id", (sid, *types),
    )
    if not boundary:
        return list(rows.scalars())
    from storage.context_visibility import words_of_an_edit

    document, _ = boundary.read(conn)
    saved = set(document["display"]).difference(words_of_an_edit(document, sid, conn.exec_driver_sql)[0])
    return [mid for mid, seq, epoch in rows if boundary.includes(mid, seq, epoch, saved)]


def base_rows(conn: Connection, chain, boundary: Boundary) -> dict[int, ContextEntry]:
    """Immutable units, plus the Session's still binding replay refusals."""
    from storage.agent_transcript import TranscriptError, _event_entry

    _, entries = boundary.read(conn)
    rows = {entry.context_seq: entry for entry in entries}
    if len(rows) != len(entries) or any(not 0 < seq < boundary.seq for seq in rows):
        raise TranscriptError("Invalid context version order")
    rows[boundary.seq] = boundary.marker()
    for member, bound in chain:
        for row in conn.exec_driver_sql(
            "SELECT * FROM agent_events INDEXED BY ix_agent_events_session_type_context_seq "
            "WHERE session_id = ? AND event_type = 'replay_refusal' AND context_seq <= ?",
            (member, min(bound, boundary.seq) if bound is not None else boundary.seq),
        ).mappings():
            if row["context_seq"] in rows:
                raise TranscriptError("Conflicting context version row")
            rows[row["context_seq"]] = _event_entry(member, row)
    return rows
