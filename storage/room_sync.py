"""Reader-scoped pulls. Each call runs in one explicit SQLite read snapshot."""
from __future__ import annotations

import base64
import json
import time

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from sqlalchemy import select
from sqlalchemy.engine import Connection

from storage import messages_service, project_access_service, room_journal, workbench_sessions_service
from storage.models import agent_sessions
from vibe.authorization import AuthorizationContext


class UnreadableRoom(Exception):
    """A missing room and a room outside the reader's scope have one refusal."""


_GLOBAL = "SELECT session_id, seq FROM sync_changes WHERE seq>? ORDER BY seq LIMIT ?"
_SCOPED = ("SELECT entity_id, message_type, seq FROM sync_changes "
           "WHERE session_id=? AND seq>? ORDER BY seq LIMIT ?")
_SNAPSHOT = "SELECT id FROM agent_sessions WHERE id>? ORDER BY id LIMIT ?"
_BATCH = 200
_MAX_ROWS = 4000
_READ_SECONDS = 0.250
_CURSOR_LENGTH = 100  # Fernet envelope of an eight-byte journal position.
_SNAPSHOT_BYTES = _CURSOR_LENGTH + 4 * 256  # UTF-8 room id, fixed-width.


class Pull:
    def __init__(self, conn: Connection, context: AuthorizationContext, reader: str, *, key: bytes):
        self.deadline = time.monotonic() + _READ_SECONDS
        self.conn = conn
        self.context = context
        self.position = room_journal.position(conn)
        self.access = project_access_service.ReaderAccess(conn, context)
        self.meta = dict(reader=reader, instance_role=context.instance_role, incarnation=self.position.incarnation,
                         access_digest=self.access.digest())
        # The pairing provides persistence, not authority. Bind to current
        # rights, reader and restore generation afresh on *every* request.
        # Even the last pre-journal restore swaps in a different SQLite file.
        # Its copy can carry the same generation and grow beyond the old head.
        from storage.db import _sqlite_probe_file_path
        path = _sqlite_probe_file_path(conn.engine)
        if path is None:
            raise ValueError('Missing registry identity')
        file = path.stat()
        binding = [self.meta, file.st_dev, file.st_ino, getattr(file, 'st_birthtime_ns', None)]
        info = b'avibe:room-sync:v1\0' + json.dumps(binding, sort_keys=True).encode()
        if not key:
            raise ValueError('Missing sync binding')
        derived = HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=info).derive(key)
        self.cipher = Fernet(base64.urlsafe_b64encode(derived))

    def _cursor(self, seq: int) -> str:
        # Fixed length even at digit boundaries. Fresh randomness also for
        # empty pages: equality must not disclose activity elsewhere.
        return self.cipher.encrypt(seq.to_bytes(8, 'big')).decode()

    def _open(self, token: str) -> bytes:
        # Reject noncanonical input too: Fernet's base64 decoder can otherwise
        # silently ignore extra punctuation or trailing bytes.
        if not token.isascii() or len(token) > 4096:
            raise InvalidToken
        encoded = token.encode()
        raw = self.cipher.decrypt(encoded)
        if base64.urlsafe_b64encode(base64.urlsafe_b64decode(encoded)) != encoded:
            raise InvalidToken
        return raw

    def _resume(self, cursor: str) -> int:
        if len(cursor) != _CURSOR_LENGTH:
            raise InvalidToken
        raw = self._open(cursor)
        seq = int.from_bytes(raw, 'big')
        if len(raw) != 8 or not self.position.floor <= seq <= self.position.head:
            raise InvalidToken
        return seq

    def stamp(self) -> dict:
        return dict(self.meta, sync_cursor=self._cursor(self.position.head))

    def _rooms(self, ids):
        if not ids:
            return []
        rows = self.conn.execute(select(agent_sessions).where(agent_sessions.c.id.in_(list(ids)))).all()
        return list(self.access.rooms(self.conn, rows))

    def visible(self, ids: list[str]) -> dict:
        access = {row.id: access for row, access in self._rooms(ids)}
        return dict(self.meta, session_ids=[sid for sid in ids if sid in access], room_access=access)

    def _walk(self, sql, params, after, limit, project):
        """Count only readable rows. Look ahead for a readable successor.

        A sparse reader can exhaust the server budget before filling a page.
        In that case return progress, not a retry of the same hidden prefix.
        """
        found = {}
        for offset in range(0, _MAX_ROWS, _BATCH):
            rows = self.conn.exec_driver_sql(sql, (*params, after, _BATCH)).all()
            if not rows:
                return found, after, False
            visible = project(rows)
            for row in rows:
                item = visible.get(row[-1])
                if item is not None:
                    ident, value = item
                    if ident not in found and len(found) == limit:
                        return found, after, True
                    # A later invalidation in this page supersedes an earlier one.
                    found.pop(ident, None)
                    found[ident] = value
                after = row[-1]
            if len(rows) < _BATCH or (sql != _SNAPSHOT and after == self.position.head):
                return found, after, False
            if time.monotonic() >= self.deadline:
                break
        return found, after, True

    def sessions(self, cursor: str | None, snapshot_after: str | None, limit: int) -> dict:
        snapshot = cursor is None
        try:
            if not snapshot:
                if snapshot_after is not None:
                    raise InvalidToken
                start = self._resume(cursor)
            elif snapshot_after is None:
                start, resume = '', self._cursor(self.position.head)
            else:
                raw = self._open(snapshot_after)
                if len(raw) != _SNAPSHOT_BYTES:
                    raise InvalidToken
                resume = raw[:_CURSOR_LENGTH].decode()
                start = raw[_CURSOR_LENGTH:].rstrip(b'\0').decode()
                self._resume(resume)
        except InvalidToken:
            return dict(self.meta, reset=True)

        def readable(rows):
            listed = {row.id: (row, access) for row, access in self._rooms({r[0] for r in rows if r[0]})
                      if row.status == 'active' or (not snapshot and row.status == 'archived')}
            return {r[-1]: (r[0], listed[r[0]]) for r in rows if r[0] in listed}

        found, after, more = self._walk(_SNAPSHOT if snapshot else _GLOBAL, (), start, limit, readable)
        if snapshot:
            token = None
            if more:
                state = resume.encode() + after.encode()
                if len(state) > _SNAPSHOT_BYTES or '\0' in after:
                    return dict(self.meta, reset=True)
                token = self.cipher.encrypt(state.ljust(_SNAPSHOT_BYTES, b'\0')).decode()
            page = dict(self.meta, resume_cursor=resume, snapshot_after=token, has_more=more,
                        next_cursor=None if more else resume)
        else:
            page = dict(self.meta, has_more=more, next_cursor=self._cursor(after if more else self.position.head))
        active = [row._mapping for row, _ in found.values() if row.status == 'active']
        payloads = workbench_sessions_service._session_payloads(
            self.conn, active, include_local_details=workbench_sessions_service._include_local_details(self.context),
            context=self.context,
        ) if active else []
        by_id = {p['id']: p for p in payloads}
        changes = []
        for row, access in found.values():
            if row.id in by_id:
                changes.append(dict(session_id=row.id, op='upsert', session=by_id[row.id], **access))
            elif row.status == 'archived':
                changes.append(dict(session_id=row.id, op='remove', reason='archived'))
        return dict(page, changes=changes)

    def messages(self, sid: str, since: str, limit: int) -> dict:
        try:
            workbench_sessions_service.get_session(self.conn, sid, authorization_context=self.context, bot_conversation=True)
        except LookupError as exc:
            raise UnreadableRoom from exc
        try:
            start = self._resume(since)
        except InvalidToken:
            return dict(self.meta, session_id=sid, reset=True)
        if self.conn.exec_driver_sql(
            "SELECT 1 FROM sync_changes WHERE session_id=? AND entity_id IS NULL AND kind='reset' "
            "AND message_type IS NULL AND seq>? LIMIT 1", (sid, start),
        ).first():
            return dict(self.meta, session_id=sid, reset=True)
        hidden = messages_service.details_hidden(self.conn, sid, self.context)
        types = messages_service.shown_types(hidden)

        def readable(rows):
            ids = {r.entity_id for r in rows if r.entity_id and r.message_type in types}
            current = messages_service.changed_transcript_rows(self.conn, session_id=sid, ids=list(ids), types=types,
                                                              authorization_context=self.context)
            return {r.seq: (r.entity_id, current[r.entity_id]) for r in rows
                    if r.message_type in types and r.entity_id in current}

        found, after, more = self._walk(_SCOPED, (sid,), start, limit, readable)
        changes = []
        for mid, row in found.items():
            change = dict(message_id=mid, op='remove')
            if row is not None:
                change.update(op='upsert', message=row)
            changes.append(change)
        return dict(self.meta, session_id=sid, details_hidden=hidden, changes=changes, has_more=more,
                    next_cursor=self._cursor(after if more else self.position.head))
