"""Prospective Bot reply heads. Mutations run inside the caller's SQLite writer."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
import uuid
from weakref import WeakSet

from sqlalchemy.engine import Connection, Engine

from storage.agent_session_rows import is_bot_session_id, visible_bot_session_agent_id
from storage.context_boundary import latest

_KEY = 'experimental.revise-latest'
# Only controller receipt writers use this cache. The only PUT runs in the same
# process and invalidates it under the same writer lock, before commit. Readers
# in other processes never rely on it. A stale positive could authorize a write.
_disabled: WeakSet[Engine] = WeakSet()


def _settings(conn: Connection) -> dict:
    raw = conn.exec_driver_sql('SELECT value_json FROM state_meta WHERE key=?', (_KEY,)).scalar()
    try:
        data = json.loads(raw) if raw is not None else {}
        if isinstance(data, dict) and type(data.get('enabled', False)) is bool:
            return data
    except (TypeError, ValueError, RecursionError):
        data = None
    logging.getLogger(__name__).warning('Invalid revise-latest setting; disabled')
    return {**data, 'enabled': False} if isinstance(data, dict) else {}


def enabled(conn: Connection) -> bool:
    return _settings(conn).get('enabled') is True


def update_settings(conn: Connection, patch: dict) -> dict:
    if not isinstance(patch, dict) or set(patch) != {'enabled'} or type(patch['enabled']) is not bool:
        raise ValueError('invalid_payload')
    data = _settings(conn)
    if patch['enabled'] and not data.get('enabled'):
        # A newer message or a reply may have landed while disabled.
        data['generation'] = uuid.uuid4().hex
    data.update(patch)
    conn.exec_driver_sql(
        'INSERT INTO state_meta(key,value_json,updated_at) VALUES (?,?,?) '
        'ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json,updated_at=excluded.updated_at',
        (_KEY, json.dumps(data), datetime.now(timezone.utc).isoformat()),
    )
    _disabled.clear()
    return patch


def writer_generation(conn: Connection) -> str | None:
    if conn.engine in _disabled:
        return None
    data = _settings(conn)
    if not data.get('enabled'):
        _disabled.add(conn.engine)
        return None
    generation = data.get('generation', 'initial')
    return generation if isinstance(generation, str) and generation else None


def revision_author(conn: Connection, sid: str) -> str | None:
    # A Bot's permanent Session is its conversation with its owner. An ordinary
    # Session's final text can also be a return to a dispatcher; extending this
    # requires first deciding who that message is for.
    return visible_bot_session_agent_id(conn, sid)


def _replace(conn: Connection, sid: str, mid: str, author: str, generation: str, root: str | None,
             state: str, reason: str | None = None) -> None:
    conn.exec_driver_sql('''
        INSERT INTO message_revision_heads(session_id,message_id,author_agent_id,generation,root_event_id,state,reason,revision)
        VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(session_id) DO UPDATE SET
          message_id=excluded.message_id,author_agent_id=excluded.author_agent_id,generation=excluded.generation,
          root_event_id=excluded.root_event_id,state=excluded.state,reason=excluded.reason,revision=excluded.revision,
          freeze_delivery_id=CASE WHEN message_id=excluded.message_id THEN freeze_delivery_id END,
          attempt_fence=NULL,revising_until=NULL
    ''', (sid, mid, author, generation, root, state, reason, 1 if state == 'live' else None))


def pending(conn: Connection, row: dict) -> None:
    """Vibey can already be read between transcript commit and the display receipt."""
    sid = row['session_id']
    if (row['platform'] != 'avibe' or row['scope_id'] is not None or row['author'] != 'agent'
            or row['source'] != 'agent' or row['type'] not in ('result', 'error') or not is_bot_session_id(sid)):
        return
    generation = writer_generation(conn)
    if generation and (author := revision_author(conn, sid)):
        cut = latest(conn, [(sid, None)])
        _replace(conn, sid, row['id'], author, generation, cut.event_id if cut else None, 'pending')


def _unsupported(conn: Connection, row: dict, *, files: bool, secrets: bool) -> str | None:
    content, metadata, text = row['content'], row['metadata'], row['text']
    if files or content.get('attachments') or metadata.get('attachments') or 'file://' in text:
        return 'attachment'
    if (content.get('media') or content.get('images') or metadata.get('hosted_media')
            or '/api/media/' in text or '![' in text):
        return 'media'
    if any(key in content or key in metadata for key in ('card', 'cards', 'hosted')):
        return 'card'
    if secrets or '$<' in text or metadata.get('vault_request_type') or content.get('secret_requests'):
        return 'vault_marker'
    if 'envelope' in content or conn.exec_driver_sql(
        'SELECT 1 FROM session_envelopes WHERE message_id=?', (row['id'],),
    ).first():
        return 'envelope'
    return None


def receipt(conn: Connection, row: dict, *, final: bool, committed: bool, files: bool, secrets: bool,
            author_id: str | None) -> None:
    """Only a new outward Web receipt, never a retry or a model-only insert."""
    sid, mid = row['session_id'], row['id']
    if not is_bot_session_id(sid):
        return
    generation = writer_generation(conn)
    if not generation or not (author := revision_author(conn, sid)):
        return
    identity = row['metadata'].get('author_agent_id')
    if (row['author'] != 'agent' or row['source'] != 'agent' or row['platform'] != 'avibe'
            or row['scope_id'] is not None or row['metadata'].get('delivery_suppressed')):
        return
    cut = latest(conn, [(sid, None)])
    root = cut.event_id if cut else None
    if committed:
        # A late receipt must not displace later speech, cross a return, or
        # revive an old result delivered before enablement. Only the suffix
        # belongs to this branch; never load a saved history under the lock.
        pending_row = conn.exec_driver_sql('''
            SELECT m.context_seq FROM message_revision_heads h JOIN messages m ON m.id=h.message_id
            WHERE h.session_id=? AND h.message_id=? AND h.state='pending' AND h.generation=?
              AND h.author_agent_id=? AND h.root_event_id IS ? AND m.session_id=h.session_id
        ''', (sid, mid, generation, author, root)).first()
        if not pending_row or (cut and (pending_row[0] or 0) <= cut.seq):
            return
    elif root and not conn.exec_driver_sql(
        'SELECT 1 FROM context_message_epochs WHERE message_id=? AND event_id=?', (mid, root),
    ).first():
        return
    reason = _unsupported(conn, row, files=files, secrets=secrets) if final else None
    if not final or row['type'] != 'result' or identity != author or author_id != author or reason:
        _replace(conn, sid, mid, author, generation, root, 'unsupported', reason)
        return
    display = {**row['content'], 'revision': 1, 'revised_at': None, 'withdrawn': False}
    display.pop('quick_reply_revision', None)  # derived from the labels on each read
    conn.exec_driver_sql('''
        INSERT INTO message_revisions(message_id,revision,author_session_id,author_agent_id,at,display_json)
        VALUES (?,1,?,?,?,?)
    ''', (mid, sid, author, row['updated_at'], json.dumps(display)))
    # The receipt just wrote both text columns. Tag the same display in this
    # transaction without serializing a public projection over the model.
    conn.exec_driver_sql('''
        UPDATE messages SET content_json=json_set(content_json,'$.revision',1,'$.revised_at',NULL,'$.withdrawn',json('false'))
        WHERE id=? AND session_id=?
    ''', (mid, sid))
    _replace(conn, sid, mid, author, generation, root, 'live')
