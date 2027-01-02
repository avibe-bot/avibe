"""Isolated-copy writer for the v1 session format. Not a service maintenance job."""
from __future__ import annotations

import base64
from contextlib import closing
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
import uuid
import zlib

from sqlalchemy import select
from sqlalchemy.dialects.sqlite import dialect

from storage import archive_backup, archive_startup, backups, payload_blobs, session_archive as archive, skill_catalogs
from storage.archive_restore import (ArchiveMaintenanceError, _file, check_space, offline_pair,
                                     private_stage, registry_writer, rehearsal_registry, require_v1)
from storage.archive_rows import KINDS


# A Reply has no session_id, and a revision can be written from another room.
_OWNERS = {
    'session_turn_replies': 'turn_id IN (SELECT id FROM session_turns WHERE session_id=?)',
    'message_revisions': 'message_id IN (SELECT id FROM messages WHERE session_id=?)',
}
_DELETE_ORDER = ('session_turn_replies', 'agent_runs', 'agent_events', 'message_revisions',
                 'session_turns', 'message_deliveries', 'messages')


def _unread_probes():
    from storage.messages_service import unread_message_predicates
    from storage.models import messages

    # Only shared catalog constants are rendered. The owner remains a bound parameter.
    for predicate in unread_message_predicates():
        probe = select(messages.c.id).where(predicate).compile(dialect=dialect(), compile_kwargs={'literal_binds': True})
        yield f'{probe} AND messages.session_id=? LIMIT 1'


def _eligible(db, sid, cutoff, unread):
    owner = db.execute('''SELECT last_active_at, status, visibility, marked_unread_at, scope_id
        FROM agent_sessions WHERE id=? AND agent_status='idle' AND julianday(last_active_at) < julianday(?)''', (sid, cutoff)).fetchone()
    if not owner or archive.pointers(db, [sid]):
        return None
    _, status, visibility, marked, scope = owner
    if status != 'archived' and visibility != 'background':
        if marked is not None or any(db.execute(probe, (sid,)).fetchone() for probe in unread):
            return None
    for table, predicate in (
        ('session_turns', "state != 'terminal'"),
        ('agent_runs', "status NOT IN ('completed','succeeded','canceled','cancelled','failed') OR callback_status='pending'"),
        ('run_definitions', 'enabled=1 AND deleted_at IS NULL AND retired_at IS NULL'),
        ('message_deliveries', "state NOT IN ('accepted','retired')"),
        ('session_waits', '1'),  # Legacy waits have written_at but no waiting_since.
        ('message_todos', 'struck_at IS NULL AND answered_delivery_id IS NULL'),
    ):
        if db.execute(f'SELECT 1 FROM {table} WHERE session_id=? AND ({predicate}) LIMIT 1', (sid,)).fetchone():
            return None
    if db.execute("SELECT 1 FROM agent_runs WHERE callback_session_id=? AND callback_status='pending' LIMIT 1",
                  (sid,)).fetchone():
        return None
    if db.execute('''SELECT 1 FROM messages WHERE session_id=? AND (scope_id IS NOT ?
            OR julianday(created_at)>=julianday(?) OR julianday(delivered_at)>=julianday(?)) LIMIT 1''',
            (sid, scope, cutoff, cutoff)).fetchone():
        return None
    if db.execute('''SELECT 1 FROM agent_events WHERE session_id=? AND scope_id IS NOT NULL
                     AND scope_id IS NOT ? LIMIT 1''', (sid, scope)).fetchone():
        return None
    # SQLite will block an inbound NO ACTION reference at commit. Outbound
    # ones disappear on deletion: prove that replay of this owner alone can
    # satisfy them first, including deferred Turn <-> Delivery cycles.
    for table, key, parent in (
        ('session_turns', 'initial_delivery_id', 'message_deliveries'),
        ('session_turns', 'control_successor_delivery_id', 'message_deliveries'),
        ('session_turns', 'control_successor_turn_id', 'session_turns'),
        ('message_deliveries', 'message_id', 'messages'),
        ('message_deliveries', 'turn_id', 'session_turns'),
        ('message_deliveries', 'current_target_turn_id', 'session_turns'),
        ('agent_runs', 'delivery_id', 'message_deliveries'),
    ):
        if db.execute(f'''SELECT 1 FROM {table} c WHERE c.session_id=? AND c.{key} IS NOT NULL
            AND NOT EXISTS (SELECT 1 FROM {parent} p WHERE p.id=c.{key} AND p.session_id=c.session_id)
            LIMIT 1''', (sid,)).fetchone():
            return None
    if scope is not None and not db.execute('SELECT 1 FROM scopes WHERE id=?', (scope,)).fetchone():
        return None
    # SET NULL is destructive even if the final foreign_key_check would pass.
    for table in ('media_objects', 'show_session_events'):
        if db.execute(f'''SELECT 1 FROM {table} AS child CROSS JOIN messages m ON m.id=child.message_id
                         WHERE m.session_id=? LIMIT 1''', (sid,)).fetchone():
            return None
    return owner


def _cell(value):
    return {'base64': base64.b64encode(value).decode('ascii')} if isinstance(value, bytes) else value


def _dependencies(db, rows):
    refs = {}
    for row in rows:
        kind, visibility, content = row['event_type'], row['visibility'], row['content_json']
        if kind == 'tool_result' and visibility == 'context':
            digest = payload_blobs._extract_blob_ref(content)
            if digest:
                value = db.execute('SELECT codec,raw_bytes,data,created_at FROM payload_blobs WHERE sha256=?',
                                   (digest,)).fetchone()
                archive._require(value is not None)
                refs.setdefault('payload_blobs', {})[digest] = list(map(_cell, value))
        elif kind == 'skill.catalog_result' and visibility == 'trace':
            digest = skill_catalogs._reference(json.loads(content), kind, visibility)
            if digest:
                value = db.execute('SELECT entries_json FROM skill_catalogs WHERE digest=?', (digest,)).fetchone()
                archive._require(value is not None)
                refs.setdefault('skill_catalogs', {})[digest] = value[0]
    return refs


def _frames(db, sid, generation):
    for kind in sorted(KINDS):
        predicate = _OWNERS.get(kind, 'session_id=?')
        cursor = db.execute(f'SELECT rowid,* FROM main.{kind} WHERE {predicate} ORDER BY rowid ASC', (sid,))
        names = [col[0] for col in cursor.description[1:]]
        idx = 0
        while batch := cursor.fetchmany(100):
            rows = [dict(zip(names, record[1:])) for record in batch]
            refs = _dependencies(db, rows) if kind == 'agent_events' else {}
            doc = dict(v=1, sid=sid, generation=generation, kind=kind, idx=idx, columns=names, refs=refs,
                       rowids=[record[0] for record in batch], rows=[list(map(_cell, record[1:])) for record in batch])
            raw = json.dumps(doc, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode()
            archive._require(len(raw) <= archive._MAX_BYTES)
            meta = [kind, idx, *archive.time_bounds(kind, rows), len(rows), len(raw), 'zlib', hashlib.sha256(raw).hexdigest()]
            yield meta, raw, rows, doc['rowids']
            idx += 1


def _digest(sid, generation, manifest):
    return hashlib.sha256(json.dumps([1, sid, generation, manifest], separators=(',', ':')).encode()).hexdigest()


def _pack(db, cold, sid, generation):
    manifest = []
    for meta, raw, rows, _ in _frames(db, sid, generation):
        kind, idx = meta[:2]
        cold.execute('INSERT INTO archived_chunks VALUES(?,?,?,?,?,?,?,?,?,?)', (sid, *meta, zlib.compress(raw, 6)))
        if kind == 'messages':
            cold.executemany('INSERT INTO archived_message_loc VALUES(?,?,?)', ((r['id'], sid, idx) for r in rows))
        cold.executemany('INSERT INTO archived_key_loc VALUES(?,?,?,?,?)',
                         ((*key, sid, kind, idx) for row in rows for key in archive.lookup_keys(kind, row)))
        manifest.append(meta)
    if not manifest:
        return None
    digest = _digest(sid, generation, manifest)
    cold.execute('INSERT INTO archived_sessions VALUES(?,?,CURRENT_TIMESTAMP,1,?)', (sid, generation, digest))
    return json.dumps(dict(generation=generation, bundle_sha256=digest))


def _verified(cold, sid, pointer):
    # The manifest computed from the original hot rows binds counts, rowids,
    # every opaque cell and every dependency. chunks authenticates the actual
    # decompressed bytes against it, not just the stored digest columns.
    for _ in archive.chunks(cold, sid, pointer):
        pass


def _publish(db, path, sid, pointer, owner, cutoff, unread):
    # Pin the authenticated image across the hot commit, not just a filename.
    with archive.reader(path) as cold, db:
        _verified(cold, sid, pointer)
        db.execute('BEGIN IMMEDIATE')
        if _eligible(db, sid, cutoff, unread) != owner:
            return False
        expected = json.loads(pointer)
        manifest, ids = [], {}
        for meta, _, _, rowids in _frames(db, sid, expected['generation']):
            manifest.append(meta)
            ids.setdefault(meta[0], []).extend(rowids)
        if _digest(sid, expected['generation'], manifest) != expected['bundle_sha256']:
            return False
        db.execute('''INSERT OR IGNORE INTO main.state_meta(key,value_json,updated_at)
            SELECT 'archive.keep:'||m.id,json_quote(m.session_id),CURRENT_TIMESTAMP FROM messages m
            WHERE m.session_id=? AND EXISTS(SELECT 1 FROM message_keeps k WHERE k.message_id=m.id)''', (sid,))
        # The message deletion trigger drops these exact words. Hold only this
        # room's projection, and put it back inside the same registry commit.
        db.execute('''CREATE TEMP TABLE moving_words AS SELECT m.id,m.content_text FROM messages m
                      WHERE m.session_id=? AND m.content_text!='' ''', (sid,))
        for kind in _DELETE_ORDER:
            keys = ids.get(kind, [])
            for start in range(0, len(keys), 500):
                group = keys[start:start + 500]
                removed = db.execute(f'DELETE FROM main.{kind} WHERE rowid IN (SELECT value FROM json_each(?))',
                                     (json.dumps(group),)).rowcount
                archive._require(removed == len(group))
        db.execute('INSERT INTO message_search_words(message_id,text) SELECT * FROM moving_words')
        db.execute('DROP TABLE moving_words')
        db.execute('INSERT INTO state_meta VALUES(?,?,CURRENT_TIMESTAMP)', ('archive.live:' + sid, pointer))
    return True


def _cold_writer(path, *, initialize=False):
    cold = sqlite3.connect(path.as_uri() + '?mode=rw', uri=True, timeout=0)
    try:
        cold.execute('PRAGMA trusted_schema=OFF')
        cold.execute('PRAGMA synchronous=FULL')
        if initialize:
            cold.executescript(archive.SCHEMA)
        require_v1(cold)
        return cold
    except BaseException:
        cold.close()
        raise


def _prepare(path, live):
    archive_backup._recover_journal(path)
    if archive.present(path):
        _file(path)
        archive.verify_pointers(live, path, deep=True)
        return
    archive._require(not live)
    # Death while creating the first table must not leave an invalid sibling
    # that blocks all retries. Only publish a complete v1 database.
    with private_stage(path, 0, '.creating') as staged:
        _cold_writer(staged, initialize=True).close()
        backups._fsync_file(staged)
        archive._require(not archive.present(path) and archive.present(staged))
        staged.replace(path)
        backups._fsync_directory(path.parent)


def _move(db, cold, path, sid, cutoff, unread):
    generation = uuid.uuid4().hex
    db.execute('BEGIN')
    try:
        owner = _eligible(db, sid, cutoff, unread)
        if not owner or any(key == sid for key, *_ in archive_startup._pending_generations(db)):
            return False
        with cold:
            cold.execute('BEGIN IMMEDIATE')
            # Only an unpublished orphan may be retried. Never overwrite a
            # referenced generation or an outstanding collection receipt.
            if cold.execute('SELECT 1 FROM archived_sessions WHERE session_id=?', (sid,)).fetchone():
                for table in ('archived_key_loc', 'archived_message_loc', 'archived_chunks', 'archived_sessions'):
                    cold.execute(f'DELETE FROM {table} WHERE session_id=?', (sid,))
            pointer = _pack(db, cold, sid, generation)
    finally:
        db.rollback()
    if not pointer:
        return False
    backups._fsync_file(path)
    backups._fsync_directory(path.parent)
    with archive.reader(path) as fresh:
        _verified(fresh, sid, pointer)
    try:
        return _publish(db, path, sid, pointer, owner, cutoff, unread)
    except archive.ArchiveUnavailable as exc:
        # reader() pins the sibling through the hot commit and wraps SQLite
        # errors. A deferred inbound FK veto is not a damaged archive.
        cause = exc.__cause__
        if isinstance(cause, sqlite3.IntegrityError) and (
            getattr(cause, 'sqlite_errorname', '') == 'SQLITE_CONSTRAINT_FOREIGNKEY'
            or str(cause) == 'FOREIGN KEY constraint failed'
        ):
            return False
        raise


def move_eligible(*, copy_home: Path, now: datetime | None = None, limit: int | None = None) -> dict:
    """Run explicitly on a marked rehearsal copy; no startup or timer entrypoint."""
    moment = now or datetime.now(timezone.utc)
    if moment.tzinfo is None or (limit is not None and limit < 1):
        raise ValueError('invalid archive selection')
    cutoff = (moment.astimezone(timezone.utc) - timedelta(days=14)).isoformat()
    moved = 0
    with offline_pair(rehearsal_registry(copy_home)) as binding, registry_writer(binding) as db:
        path = archive.archive_path(binding.path)
        archive_startup._backfill(db)
        live = archive.pointers(db)
        unread = tuple(_unread_probes())
        candidates = db.execute('''SELECT id FROM agent_sessions WHERE julianday(last_active_at)<julianday(?)
                                   ORDER BY last_active_at,id''', (cutoff,)).fetchall()
        check_space(path.parent, 0)
        _prepare(path, live)
        with closing(_cold_writer(path)) as cold:
            for sid, in candidates:
                binding.check()
                check_space(path.parent, 0)
                if _move(db, cold, path, sid, cutoff, unread):
                    moved += 1
                    if moved == limit:
                        break
    return {'sessions_moved': moved}
