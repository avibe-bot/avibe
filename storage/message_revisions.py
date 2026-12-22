"""Prospective Bot reply heads. Mutations run inside the caller's SQLite writer."""
from __future__ import annotations

from contextlib import contextmanager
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
    return _decode(conn.exec_driver_sql('SELECT value_json FROM state_meta WHERE key=?', (_KEY,)).scalar())


def _decode(raw: str | None) -> dict:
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


def setting_column():
    """Piggyback the switch on the Web owner's locked Bot Session read."""
    from sqlalchemy import select
    from storage.models import state_meta

    return select(state_meta.c.value_json).where(state_meta.c.key == _KEY).scalar_subquery().label('_revision_setting')


def web_generation(raw: str | None) -> str | None:
    data = _decode(raw)
    return _generation(data) if data.get('enabled') else None


def _generation(data: dict) -> str | None:
    generation = data.get('generation', 'initial')
    return generation if isinstance(generation, str) and generation else None


def writer_generation(conn: Connection) -> str | None:
    if conn.engine in _disabled:
        return None
    data = _settings(conn)
    if not data.get('enabled'):
        _disabled.add(conn.engine)
        return None
    return _generation(data)


def revision_author(conn: Connection, sid: str) -> str | None:
    # A Bot's permanent Session is its conversation with its owner. An ordinary
    # Session's final text can also be a return to a dispatcher; extending this
    # requires first deciding who that message is for.
    return visible_bot_session_agent_id(conn, sid)


@contextmanager
def optional(conn: Connection, *, invalidate: str | None = None):
    """A nonessential index must not undo the authoritative message write."""
    driver = conn.connection.driver_connection
    had_transaction = driver.in_transaction
    try:
        with conn.begin_nested():
            yield
    except Exception as exc:
        # SQLite can roll back the entire transaction, not just this savepoint.
        # SQLAlchemy's outer transaction object can still look active then.
        if had_transaction and not driver.in_transaction:
            raise
        # SQLite exceptions can contain the message text and model payload.
        log = logging.getLogger(__name__)
        log.warning('Optional revision bookkeeping failed: %s', type(exc).__name__)
        if invalidate:
            try:
                with conn.begin_nested():
                    conn.exec_driver_sql('''UPDATE message_revision_heads SET state='unsupported',
                        revision=NULL, reason=NULL WHERE session_id=?''',
                        (invalidate,))
            except Exception as fault:
                if had_transaction and not driver.in_transaction:
                    raise
                log.warning('Revision invalidation failed: %s', type(fault).__name__)


def guard_replay(conn: Connection, sid: str) -> bool:
    """Optional switch/author lookup never licenses a cross-Session promotion.

    On a lookup fault keep the conservative duplicate check, not edit authority.
    """
    if not is_bot_session_id(sid) or conn.engine in _disabled:
        return False
    with optional(conn):
        return bool(writer_generation(conn) and revision_author(conn, sid))
    return True


def clear_head(conn: Connection, sid: str, *, notice: bool = False) -> None:
    """Forget edit authority, not history. Lifecycle cuts survive a disabled switch."""
    if not is_bot_session_id(sid) or (notice and conn.engine in _disabled):
        return
    with optional(conn, invalidate=sid):
        if not notice or writer_generation(conn):
            conn.exec_driver_sql('DELETE FROM message_revision_heads WHERE session_id=?', (sid,))


def _web_only(conn: Connection, sid: str, turn: str, *, require_input: bool = False) -> bool:
    # A steer does not mutate the initial Turn context. Acceptance discards
    # each snapshot, so check the merged Message as well as unconfirmed steers.
    inputs = conn.exec_driver_sql('''
        SELECT d.session_id, m.platform, m.source, m.metadata_json, d.snapshot_json
        FROM message_deliveries d LEFT JOIN messages m ON m.id=d.message_id AND m.session_id=d.session_id
        WHERE d.turn_id=? OR d.current_target_turn_id=?
    ''', (turn, turn)).all()
    if require_input and not inputs:
        return False
    for session, platform, source, metadata, snapshot in inputs:
        try:
            if snapshot is not None:
                candidate = json.loads(snapshot)
                platform, source, metadata = candidate['platform'], candidate.get('source'), candidate['metadata_json']
            if session != sid or platform != 'avibe':
                return False
            if source == 'harness':
                facts = json.loads(metadata)
                spec = (facts.get('scheduled_provenance') or {}).get('platform_specific') or {}
                if spec.get('im_origin') or any(item.get('im_origin') for item in facts.get('merged_harness_sources') or []):
                    return False
        except (AttributeError, KeyError, TypeError, ValueError):
            return False  # Missing provenance must not lose the outward message.
    return True


def _replace(conn: Connection, sid: str, mid: str, author: str, generation: str, root: str | None,
             state: str, reason: str | None = None) -> None:
    conn.exec_driver_sql('''
        INSERT INTO message_revision_heads(session_id,message_id,author_agent_id,generation,root_event_id,state,reason,revision)
        VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(session_id) DO UPDATE SET
          message_id=excluded.message_id,author_agent_id=excluded.author_agent_id,generation=excluded.generation,
          root_event_id=excluded.root_event_id,state=excluded.state,reason=excluded.reason,revision=excluded.revision,
          freeze_delivery_id=CASE WHEN message_id=excluded.message_id THEN freeze_delivery_id END
    ''', (sid, mid, author, generation, root, state, reason, 1 if state == 'live' else None))


def pending(conn: Connection, row: dict) -> None:
    """Vibey can already be read between transcript commit and the display receipt."""
    sid = row['session_id']
    if (row['platform'] != 'avibe' or row['scope_id'] is not None or row['author'] != 'agent'
            or row['source'] != 'agent' or row['type'] not in ('result', 'error') or not is_bot_session_id(sid)):
        return
    if conn.engine not in _disabled:
        with optional(conn, invalidate=sid):
            generation = writer_generation(conn)
            if generation and (author := revision_author(conn, sid)):
                cut = latest(conn, [(sid, None)])
                _replace(conn, sid, row['id'], author, generation, cut.event_id if cut else None, 'pending')


def _has_envelope(conn: Connection, row: dict) -> bool:
    # Keep the previous release's private index as a rollback fence until its removal.
    return 'envelope' in row['content'] or conn.exec_driver_sql(
        'SELECT 1 FROM session_envelopes WHERE message_id=?', (row['id'],),
    ).first() is not None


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
    if _has_envelope(conn, row):
        return 'envelope'
    return None


def receipt(conn: Connection, row: dict, **facts) -> dict | None:
    sid = row['session_id']
    if is_bot_session_id(sid) and conn.engine not in _disabled:
        with optional(conn, invalidate=sid):
            return _receipt(conn, row, **facts)
    return None


def _receipt(conn: Connection, row: dict, *, final: bool, committed: bool, files: bool, secrets: bool,
            author_id: str | None, turn_token: str | None = None) -> dict | None:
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
        if not pending_row:
            # A silent assistant row has no pending slot. A post-commit
            # failure can promote it to visible speech; it may close an
            # earlier head but cannot grant authority or displace a newer one.
            if (not final or row['type'] != 'result') and conn.exec_driver_sql('''
                SELECT 1 FROM message_revision_heads h JOIN messages old ON old.id=h.message_id
                JOIN messages m ON m.id=? AND m.session_id=h.session_id
                WHERE h.session_id=? AND old.session_id=h.session_id AND h.generation=?
                  AND h.author_agent_id=? AND h.root_event_id IS ? AND m.context_seq>?
                  AND CASE WHEN old.context_seq IS NOT NULL THEN m.context_seq>old.context_seq
                      ELSE (coalesce(m.delivered_at,m.created_at), m.id) >
                           (coalesce(old.delivered_at,old.created_at), old.id) END
            ''', (mid, sid, generation, author, root, cut.seq if cut else 0)).first():
                _replace(conn, sid, mid, author, generation, root, 'unsupported')
            return
        if cut and (pending_row[0] or 0) <= cut.seq:
            return
    elif root and not conn.exec_driver_sql(
        'SELECT 1 FROM context_message_epochs WHERE message_id=? AND event_id=?', (mid, root),
    ).first():
        return
    reason = _unsupported(conn, row, files=files, secrets=secrets) if final else None
    turn = row['metadata'].get('turn_id') or turn_token
    if (not final or row['type'] != 'result' or identity != author or author_id != author or reason
            or (turn and (not isinstance(turn, str) or not _web_only(conn, sid, turn)))):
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
    return display


def offer(conn: Connection, sid: str, turn_id: str | None) -> str | None:
    """Execution-only hint; never cache a positive read or authorize from it."""
    if not turn_id or not is_bot_session_id(sid) or conn.engine in _disabled:
        return None
    try:
        from storage import revision_replies

        data = _settings(conn)
        generation = _generation(data) if data.get('enabled') else None
        if not generation or not (author := revision_author(conn, sid)):
            return None
        cut = latest(conn, [(sid, None)])
        row = conn.exec_driver_sql('''SELECT h.message_id,h.revision FROM message_revision_heads h
            JOIN session_turns t ON t.id=? AND t.session_id=h.session_id AND t.state IN ('starting','active')
            WHERE h.session_id=? AND h.author_agent_id=? AND h.generation=? AND h.root_event_id IS ?
              AND h.state='live' AND h.freeze_delivery_id IS NULL''',
            (turn_id, sid, author, generation, cut.event_id if cut else None)).first()
        if (row and row.revision and revision_replies._visible(conn, sid, row.message_id, author, cut) == row.revision
                and _web_only(conn, sid, turn_id, require_input=True)):
            return f'{row.message_id}@{row.revision}'
    except Exception as exc:
        logging.getLogger(__name__).warning('Optional room reference unavailable: %s', type(exc).__name__)
    return None


def change_receipt(mid: str, revision: int, withdrawn: bool) -> dict:
    return dict(ok=True, changed=True, ref=f'{mid}@{revision}', withdrawn=withdrawn)


def change_display(conn: Connection, sid: str, mid: str, source: dict, *, freeze: str | None = None,
                   base: int | None = None, op_key: str | None = None) -> int | None:
    """One locked display replacement. Only the owning Delivery may restore a frozen row."""
    from core import revision_events
    from storage.message_deliveries import turn_now_iso
    from storage.revision_replies import _one

    row = conn.exec_driver_sql('''SELECT content_json,json_extract(metadata_json,'$.author_agent_id'),read_at
        FROM messages WHERE id=? AND session_id=?''', (mid, sid)).first()
    if not row or not source:
        return None
    previous = json.loads(row[0])
    current = previous['revision']
    if freeze is None and (not op_key or current != base):
        raise ValueError('invalid revision base')
    n, now = current + 1, turn_now_iso()
    withdrawn = bool(source.get('withdrawn'))
    display = {**source, 'revision': n, 'revised_at': now, 'withdrawn': withdrawn}
    for key in ('model', 'seen_revision'):
        display.pop(key, None)
    receipt = change_receipt(mid, n, withdrawn) if op_key else None
    _one(conn.exec_driver_sql('''INSERT INTO message_revisions
        (message_id,revision,author_session_id,author_agent_id,at,display_json,op_key,receipt_json)
        VALUES(?,?,?,?,?,?,?,?)''', (mid, n, sid, row[1], now, json.dumps(display), op_key,
                                     json.dumps(receipt) if op_key else None)))
    body = {**display, **{key: previous[key] for key in ('model', 'seen_revision') if key in previous}}
    body.pop('frozen_from', None)
    consumed = withdrawn and row[2] is None
    _one(conn.exec_driver_sql('''UPDATE messages SET content_text=?,content_json=?,updated_at=?,
            read_at=CASE WHEN ? THEN ? ELSE read_at END
        WHERE id=? AND session_id=? AND json_extract(content_json,'$.revision')=?''',
        (body.get('text') or '', json.dumps(body), now, consumed, now, mid, sid, current)))
    _one(conn.exec_driver_sql('''UPDATE message_revision_heads SET revision=?,state=?
        WHERE session_id=? AND message_id=? AND freeze_delivery_id IS ? AND revision=?''',
        (n, 'withdrawn' if withdrawn else 'live', sid, mid, freeze, current)))
    revision_events.defer(conn, sid, mid, revision=n, consumed_unread=consumed)
    return n
