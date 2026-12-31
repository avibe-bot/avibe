"""Reader-scoped pulls. Each call runs in one explicit SQLite read snapshot."""
from __future__ import annotations

from functools import lru_cache
import json

from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import select
from sqlalchemy.engine import Connection

from storage import messages_service, project_access_service, room_journal, workbench_sessions_service
from storage.models import agent_sessions
from vibe.authorization import AuthorizationContext


@lru_cache(maxsize=1)
def _continuations() -> Fernet:
    # A page may end on an unreadable id. Never put that id in a URL, even
    # base64-encoded. A server restart just restarts an unfinished snapshot.
    return Fernet(Fernet.generate_key())


class UnreadableRoom(Exception):
    """A missing room and a room outside the reader's scope have one refusal."""


def _access(conn, context, sid):
    role = project_access_service.chat_visibility_role(conn, context, sid, bot_conversation=True)
    if not project_access_service.role_allows(role, "viewer"):
        return None
    return {"role": role, "details_hidden": messages_service.details_hidden(conn, sid, context)}


def _listed(conn, context, rows):
    # Private empty rooms remain private even from a manager, and a hidden
    # partner must not fall through to the manager's ordinary root-chat rule.
    from storage import empty_topic
    for row in rows:
        if row.visibility not in ("foreground", "topic") or not empty_topic.visible_to_context(row.metadata_json, context):
            continue
        if access := _access(conn, context, row.id):
            yield row, access


_GLOBAL = "SELECT session_id, seq FROM sync_changes WHERE seq>? ORDER BY seq LIMIT ?"
_SCOPED = ("SELECT entity_id, message_type, seq FROM sync_changes "
           "WHERE session_id=? AND seq>? ORDER BY seq LIMIT ?")
_SNAPSHOT = "SELECT id FROM agent_sessions WHERE id>? ORDER BY id LIMIT ?"


class Pull:
    def __init__(self, conn: Connection, context: AuthorizationContext, reader: str):
        self.conn = conn
        self.context = context
        self.position = room_journal.position(conn)
        self.meta = dict(reader=reader, instance_role=context.instance_role, incarnation=self.position.incarnation,
                         floor_seq=self.position.floor, access_digest=project_access_service.reader_access_digest(conn, context))

    def _page(self, rows, limit):
        # Only a full page might have more. Never derive progress from the
        # *visible* subset, which may be empty for many consecutive pages.
        more = len(rows) == limit and rows[-1].seq < self.position.head
        return dict(self.meta, has_more=more, next_cursor=self.position.cursor(rows[-1].seq if more else self.position.head))

    def _rooms(self, ids):
        if not ids:
            return []
        rows = self.conn.execute(select(agent_sessions).where(agent_sessions.c.id.in_(list(ids))))
        return list(_listed(self.conn, self.context, rows))

    def visible(self, ids: list[str]) -> dict:
        access = {row.id: access for row, access in self._rooms(ids)}
        return dict(self.meta, session_ids=[sid for sid in ids if sid in access], room_access=access)

    def sessions(self, cursor: str | None, snapshot_after: str | None, limit: int) -> dict:
        pos = self.position
        if cursor is not None:
            since = pos.resume(cursor)
            if since is None or snapshot_after is not None:
                return dict(self.meta, reset=True)
            rows = self.conn.exec_driver_sql(_GLOBAL, (since, limit)).all()
            page = self._page(rows, limit)
            seqs = {r.session_id: r.seq for r in rows if r.session_id}
        else:
            after = ""
            resume = pos.cursor(pos.head)
            if snapshot_after is not None:
                try:
                    who, digest, resume, after = json.loads(_continuations().decrypt(snapshot_after.encode()))
                except InvalidToken:
                    return dict(self.meta, reset=True)
                if who != self.meta['reader'] or digest != self.meta['access_digest'] or pos.resume(resume) is None:
                    return dict(self.meta, reset=True)
            ids = self.conn.exec_driver_sql(_SNAPSHOT, (after, limit + 1)).scalars().all()
            more = len(ids) > limit
            token = None
            if more:
                state = [self.meta['reader'], self.meta['access_digest'], resume, ids[limit - 1]]
                token = _continuations().encrypt(json.dumps(state).encode()).decode()
            page = dict(self.meta, resume_cursor=resume, snapshot_after=token, has_more=more,
                        next_cursor=None if more else resume)
            seqs = dict.fromkeys(ids[:limit], pos.head)

        listed = self._rooms(seqs)
        active = [row._mapping for row, _ in listed if row.status == 'active']
        payloads = workbench_sessions_service._session_payloads(
            self.conn, active, include_local_details=workbench_sessions_service._include_local_details(self.context),
            context=self.context,
        ) if active else []
        by_id = {p['id']: p for p in payloads}
        changes = {}
        for row, access in listed:
            if row.id in by_id:
                changes[row.id] = dict(session_id=row.id, op='upsert', session=by_id[row.id], last_seq=seqs[row.id], **access)
            elif cursor is not None and row.status == 'archived':
                changes[row.id] = dict(session_id=row.id, op='remove', reason='archived', last_seq=seqs[row.id])
        page['changes'] = [changes[sid] for sid in sorted(seqs, key=seqs.get) if sid in changes]
        return page

    def messages(self, sid: str, since: str, limit: int) -> dict:
        try:
            workbench_sessions_service.get_session(self.conn, sid, authorization_context=self.context, bot_conversation=True)
        except LookupError as exc:
            raise UnreadableRoom from exc
        start = self.position.resume(since)
        if start is None or self.conn.exec_driver_sql(
            "SELECT 1 FROM sync_changes WHERE session_id=? AND entity_id IS NULL AND kind='reset' "
            "AND message_type IS NULL AND seq>? LIMIT 1", (sid, start),
        ).first():
            return dict(self.meta, session_id=sid, reset=True)
        hidden = messages_service.details_hidden(self.conn, sid, self.context)
        types = messages_service.shown_types(hidden)
        rows = self.conn.exec_driver_sql(_SCOPED, (sid, start, limit)).all()
        seqs = {r.entity_id: r.seq for r in rows if r.entity_id and r.message_type in types}
        current = messages_service.changed_transcript_rows(self.conn, session_id=sid, ids=list(seqs), types=types,
                                                          authorization_context=self.context)
        changes = []
        for mid in sorted(current, key=seqs.get):
            row = current[mid]
            change = dict(message_id=mid, seq=seqs[mid], op='remove')
            if row is not None:
                change.update(op='upsert', message=row)
            changes.append(change)
        return dict(self._page(rows, limit), session_id=sid, details_hidden=hidden, changes=changes)
