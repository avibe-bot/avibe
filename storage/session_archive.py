"""Read side of the cold Session store. A cold file alone never grants visibility.

The physical registry owns the sibling and the lock. Under the lock a snapshot
can take the registry first and the archive second. A forward publication
between the two is harmless; collection or replacement is not.
"""
from __future__ import annotations

import base64
from contextlib import closing, contextmanager
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import stat
from typing import Iterator
import zlib

from storage.lock import MigrationFileLock


SCHEMA = """
CREATE TABLE archived_sessions (
    session_id TEXT PRIMARY KEY NOT NULL, generation TEXT NOT NULL UNIQUE, archived_at TEXT NOT NULL,
    schema_version INTEGER NOT NULL, bundle_sha256 TEXT NOT NULL
);
CREATE TABLE archived_chunks (
    session_id TEXT NOT NULL, kind TEXT NOT NULL, chunk_idx INTEGER NOT NULL,
    min_at TEXT NOT NULL, max_at TEXT NOT NULL, row_count INTEGER NOT NULL,
    raw_bytes INTEGER NOT NULL, codec TEXT NOT NULL, sha256 TEXT NOT NULL, data BLOB NOT NULL,
    PRIMARY KEY (session_id, kind, chunk_idx)
) WITHOUT ROWID;
CREATE INDEX ix_archived_chunks_kind_time ON archived_chunks(kind, max_at, min_at);
CREATE TABLE archived_message_loc (
    message_id TEXT PRIMARY KEY, session_id TEXT NOT NULL, chunk_idx INTEGER NOT NULL
) WITHOUT ROWID;
CREATE INDEX ix_archived_message_loc_chunk ON archived_message_loc(session_id, chunk_idx);
CREATE TABLE archived_key_loc (
    namespace TEXT NOT NULL, key TEXT NOT NULL, session_id TEXT NOT NULL, kind TEXT NOT NULL, chunk_idx INTEGER NOT NULL,
    PRIMARY KEY (namespace, key, session_id)
) WITHOUT ROWID;
CREATE INDEX ix_archived_key_loc_session ON archived_key_loc(session_id, kind, chunk_idx);
"""
_NAME = 'archive.sqlite'
_PREFIX = 'archive.live:'
_MAX_BYTES = 64 * 1024 * 1024
_TIMES = {
    'messages': 'created_at', 'agent_events': 'created_at', 'session_turns': 'created_at', 'agent_runs': 'created_at',
    'message_deliveries': 'submitted_at', 'message_revisions': 'at', 'session_turn_replies': 'updated_at',
}


class ArchiveUnavailable(sqlite3.DatabaseError):
    """Never turn a failed lookup of an authoritative generation into an empty chat."""

    code = 'archive_unavailable'
    recovery_action = 'restore_matching_archive'

    def __init__(self, message: str = 'archive_unavailable', *, sessions=()):
        super().__init__(message)
        self.affected_session_ids = list(sessions)
        self.session_id = next(iter(self.affected_session_ids), None)

    @property
    def damaged(self) -> bool:
        # A busy file or failed read/write is not evidence against the snapshot.
        return not isinstance(self.__cause__, (OSError, sqlite3.OperationalError))


def _require(ok):
    if not ok:
        raise ArchiveUnavailable('Session archive cannot be read right now: missing or inconsistent data')


def archive_path(registry: Path) -> Path:
    return registry.expanduser().resolve().with_name(_NAME)


def pair_lock(registry: Path) -> MigrationFileLock:
    path = archive_path(registry).with_name('.archive.lock')
    def valid(handle):
        info = os.fstat(handle.fileno())
        return stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and os.path.samestat(info, path.lstat())

    _require(not path.is_symlink())
    return MigrationFileLock(path, timeout_seconds=60, _handle_validator=valid)


def present(path: Path, *, reading=False) -> bool:
    """Raw copies require a standalone image. SQLite reads may see a journal."""
    for suffix in (('-wal', '-shm') if reading else ('-journal', '-wal', '-shm')):
        _require(not os.path.lexists(str(path) + suffix))
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    _require(stat.S_ISREG(info.st_mode) and info.st_size > 0 and not (
        getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT))
    return True


def readable(path: Path) -> None:
    """Recover a killed writer, never copy an in-flight family or create a DB.

    A caller may already own a registry writer. Never wait indefinitely for
    the pair lock. While a live collector owns it, SQLite can still read the
    previous committed image via its normal DELETE-mode locking protocol.
    """
    _require(present(path, reading=True))
    journal = path.with_name(path.name + '-journal')
    if not os.path.lexists(journal):
        return
    from storage.archive_backup import _recover_journal
    from storage.lock import MigrationLockTimeout

    try:
        info = journal.lstat()
    except FileNotFoundError:
        return
    _require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and path.lstat().st_nlink == 1 and not (
        getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT))
    lock = pair_lock(path)
    lock.timeout_seconds = 0.15
    try:
        with lock:
            _recover_journal(path)
    except MigrationLockTimeout:
        pass  # A live writer: let SQLite acquire a bounded shared read lock.
    except sqlite3.OperationalError as exc:
        if getattr(exc, 'sqlite_errorcode', None) not in (5, 6) and 'locked' not in str(exc):  # BUSY / LOCKED, incl. Python 3.10
            raise


def check_schema(db: sqlite3.Connection, *, attached=False) -> None:
    schema = 'archive' if attached else 'main'
    _require(db.execute(f'PRAGMA {schema}.journal_mode').fetchone()[0] == 'delete')
    _require(db.execute(f"""SELECT count(*) FROM {schema}.sqlite_schema WHERE type='table'
        AND name IN ('archived_sessions','archived_chunks','archived_message_loc','archived_key_loc')""").fetchone()[0] == 4)


@contextmanager
def reader(path: Path) -> Iterator[sqlite3.Connection]:
    """Fresh connection, including for verification immediately after a cold commit."""
    try:
        readable(path)
        with closing(sqlite3.connect(path.absolute().as_uri() + '?mode=ro', uri=True, timeout=0.5)) as db:
            db.execute('PRAGMA trusted_schema = OFF')
            db.execute('BEGIN')
            check_schema(db)
            yield db
    except ArchiveUnavailable:
        raise
    except (OSError, sqlite3.Error, ValueError, KeyError, IndexError, TypeError, RecursionError, zlib.error) as exc:
        raise ArchiveUnavailable('Session archive cannot be read right now') from exc


def _cell(value):
    if isinstance(value, dict) and value.keys() == {'base64'}:
        return base64.b64decode(value['base64'], validate=True)
    _require(value is None or type(value) in (str, int, float))
    return value


def _verify_event(row, refs):
    # The raw skeleton and its referenced record travel together. Check the
    # hydrated value with the same bounded decoder used by hot readers.
    from storage import payload_blobs, skill_catalogs

    body = row['content_json']
    if row['event_type'] == 'tool_result' and row['visibility'] == 'context':
        ref = payload_blobs._extract_blob_ref(body)
        if ref:
            codec, size, data, created_at = refs['payload_blobs'][ref]
            _require(isinstance(created_at, str))
            payload_blobs.hydrate_tool_result_from_blob(body, codec, size, _cell(data))
    elif row['event_type'] == 'skill.catalog_result' and row['visibility'] == 'trace':
        ref = skill_catalogs._reference(json.loads(body), row['event_type'], row['visibility'])
        if ref:
            skill_catalogs.hydrate_content(body, row['event_type'], row['visibility'], refs['skill_catalogs'][ref])


def _unpack(data, size, sha, sid, generation, kind, idx, count, previous):
    _require(type(size) is int and 0 < size <= _MAX_BYTES)
    decoder = zlib.decompressobj()
    raw = decoder.decompress(data, size + 1)
    _require(len(raw) == size and decoder.eof and not decoder.unused_data and not decoder.unconsumed_tail)
    _require(hashlib.sha256(raw).hexdigest() == sha)
    doc = json.loads(raw.decode('utf-8'))
    _require((doc['v'], doc['sid'], doc['generation'], doc['kind'], doc['idx']) == (1, sid, generation, kind, idx))
    columns, values, refs = doc['columns'], doc['rows'], doc['refs']
    _require(isinstance(columns, list) and columns and all(isinstance(c, str) for c in columns))
    _require(len(set(columns)) == len(columns) and isinstance(refs, dict))
    _require(isinstance(values, list) and len(values) == count)
    # Hidden rowids are witnesses to the original insertion order, not keys
    # to reuse in a newer database. Check across chunk boundaries as well.
    rowids = doc['rowids']
    _require(isinstance(rowids, list) and len(rowids) == count)
    rows = []
    for rowid, cells in zip(rowids, values):
        _require(type(rowid) is int and -(2**63) <= rowid < 2**63 and (previous is None or rowid > previous))
        previous = rowid
        _require(isinstance(cells, list) and len(cells) == len(columns))
        row = dict(zip(columns, map(_cell, cells)))
        if kind not in ('message_revisions', 'session_turn_replies'):
            _require(row['session_id'] == sid)
        if kind == 'agent_events':
            _verify_event(row, refs)
        rows.append(row)
    return rows, refs, rowids


def time_bounds(kind: str, rows: list[dict]) -> tuple[str, str]:
    """Cover both the raw creation time and the delivered transcript time."""
    times = [row[_TIMES[kind]] for row in rows]
    if kind == 'messages':
        times.extend(row['delivered_at'] for row in rows if row.get('delivered_at') is not None)
    _require(all(isinstance(at, str) and at for at in times))
    return min(times), max(times)


def native_key(platform, scope_id, native_id):
    # Match both partial unique indexes, including NULL vs empty scope.
    return json.dumps([platform, scope_id, native_id], separators=(',', ':'))


def lookup_key(kind, row):
    if kind == 'messages' and row.get('native_message_id') is not None:
        return 'msg_native', native_key(row['platform'], row['scope_id'], row['native_message_id'])
    if kind == 'message_deliveries' and row.get('dedupe_key') is not None:
        return 'delivery_dedupe', row['dedupe_key']
    return None


def lookup_keys(kind, row):
    if key := lookup_key(kind, row):
        yield key
    if kind == 'message_deliveries':
        yield 'delivery_id', row['id']


def manifest_for(db, sid, pointer, *, attached=False):
    """Authenticate counts and bounds even for a negative locator probe."""
    live = json.loads(pointer)
    generation, digest = live['generation'], live['bundle_sha256']
    _require(isinstance(generation, str) and generation and isinstance(digest, str))
    schema = 'archive' if attached else 'main'
    actual = db.execute(f'SELECT schema_version,generation,bundle_sha256 FROM {schema}.archived_sessions WHERE session_id=?',
                        (sid,)).fetchone()
    _require(actual is not None and tuple(actual) == (1, generation, digest))
    manifest = db.execute(f'''SELECT kind,chunk_idx,min_at,max_at,row_count,raw_bytes,codec,sha256
        FROM {schema}.archived_chunks WHERE session_id=? ORDER BY kind,chunk_idx''', (sid,)).fetchall()
    encoded = json.dumps([1, sid, generation, list(map(tuple, manifest))], separators=(',', ':')).encode()
    _require(manifest and hashlib.sha256(encoded).hexdigest() == digest)
    indices = {}
    messages = 0
    for kind, idx, low, high, count, size, codec, sha in manifest:
        _require(kind in _TIMES and idx == indices.get(kind, 0) and codec == 'zlib')
        _require(type(count) is int and 1 <= count <= 100)
        indices[kind] = idx + 1
        _require(isinstance(low, str) and isinstance(high, str) and low <= high)
        if kind == 'messages':
            messages += count
    _require(db.execute(f'SELECT count(*) FROM {schema}.archived_message_loc WHERE session_id=?', (sid,)).fetchone()[0] == messages)
    return generation, manifest


def chunks(db: sqlite3.Connection, sid: str, pointer: str, *, select_chunk=None, attached=False) -> Iterator[tuple[str, list[dict], dict]]:
    for kind, rows, refs, _ in ordered_chunks(db, sid, pointer, select_chunk=select_chunk, attached=attached):
        yield kind, rows, refs


def ordered_chunks(db: sqlite3.Connection, sid: str, pointer: str, *, select_chunk=None, attached=False):
    """Expose authenticated order witnesses for a strict offline rollback."""
    generation, manifest = manifest_for(db, sid, pointer, attached=attached)
    schema = 'archive' if attached else 'main'
    last = {}
    keys = 0
    for kind, idx, low, high, count, size, codec, sha in manifest:
        if select_chunk is not None and not select_chunk(kind, idx, low, high):
            continue
        data, = db.execute(f'''SELECT CASE WHEN length(data) <= ? THEN data END FROM {schema}.archived_chunks
            WHERE session_id=? AND kind=? AND chunk_idx=?''', (_MAX_BYTES + 1024 * 1024, sid, kind, idx)).fetchone()
        rows, refs, rowids = _unpack(data, size, sha, sid, generation, kind, idx, count, last.get(kind))
        last[kind] = rowids[-1]
        _require(time_bounds(kind, rows) == (low, high))
        if kind == 'messages':
            located = db.execute(f'SELECT message_id FROM {schema}.archived_message_loc WHERE session_id=? AND chunk_idx=?',
                                 (sid, idx)).fetchall()
            _require(len(located) == count and {mid for mid, in located} == {r['id'] for r in rows})
        if kind in ('messages', 'message_deliveries'):
            expected = [key for row in rows for key in lookup_keys(kind, row)]
            located = db.execute(f'''SELECT namespace,key FROM {schema}.archived_key_loc
                WHERE session_id=? AND kind=? AND chunk_idx=?''', (sid, kind, idx)).fetchall()
            _require(len(expected) == len(located) and set(expected) == set(map(tuple, located)))
            keys += len(expected)
        yield kind, rows, refs, rowids
    if select_chunk is None:
        _require(db.execute(f'SELECT count(*) FROM {schema}.archived_key_loc WHERE session_id=?', (sid,)).fetchone()[0] == keys)


def participates(db: sqlite3.Connection) -> bool:
    """Preserve legacy transaction boundaries until the representation cut.

    No mover may publish even the first generation before epoch 5. From
    that cut on, always reserve before deciding a writer has no pointer,
    even when every generation has just been rehydrated. The other arm
    admits live pointers independently of epoch (including rehearsal).
    """
    try:
        return db.execute("""SELECT 1 FROM main.state_meta WHERE key GLOB 'archive.live:*'
            OR (key='compatibility_epoch' AND CAST(value_json AS INTEGER)>=5) LIMIT 1""").fetchone() is not None
    except sqlite3.OperationalError as exc:
        if str(exc) == 'no such table: main.state_meta':
            return False
        raise


def pointers(db: sqlite3.Connection, sessions=None) -> dict[str, str]:
    """Use the caller's pinned registry snapshot. Old schemas need no sibling."""
    if sessions is not None and not sessions:
        return {}
    try:
        if sessions is not None:
            return {sid: row[0] for sid in sessions if sid and (row := db.execute(
                'SELECT value_json FROM main.state_meta WHERE key=?', (_PREFIX + sid,)).fetchone())}
        return {key[len(_PREFIX):]: pointer for key, pointer in db.execute(
            "SELECT key,value_json FROM main.state_meta WHERE key GLOB 'archive.live:*'")}
    except sqlite3.OperationalError as exc:
        if str(exc) == 'no such table: main.state_meta':
            return {}
        raise


def live_pointers(hot: Path) -> dict[str, str]:
    """Read authority from the frozen registry image, never the newer live file."""
    with closing(sqlite3.connect(hot.as_uri() + '?mode=ro', uri=True)) as db:
        return pointers(db)


def verify_pair(hot: Path, cold: Path, *, deep: bool) -> str | None:
    """Check all authoritative pointers. An extra *unpublished* bundle is allowed.

    Like the registry clone, defer the payload scan to restore. Bind the set of
    immutable generations to the backup receipt even when none are published yet.
    """
    return verify_pointers(live_pointers(hot), cold, deep=deep)


def verify_pointers(pointers: dict[str, str], cold: Path, *, deep: bool, cancel_event=None) -> str | None:
    """Hold the same authority fixed across candidate selection and staged verification."""
    try:
        if not present(cold):
            _require(not pointers)
            return None
    except OSError as exc:
        raise ArchiveUnavailable('Session archive cannot be inspected') from exc
    with reader(cold) as archive:
        if deep:
            if cancel_event is not None:
                archive.set_progress_handler(cancel_event.is_set, 10000)
            _require(archive.execute('PRAGMA quick_check').fetchone() == ('ok',))
        receipt = hashlib.sha256()
        sessions = {}
        for sid, version, generation, digest in archive.execute('''SELECT session_id,schema_version,generation,bundle_sha256
                FROM archived_sessions ORDER BY session_id'''):
            receipt.update(json.dumps([sid, version, generation, digest], separators=(',', ':')).encode())
            sessions[sid] = (version, generation, digest)
        for sid, pointer in pointers.items():
            live = json.loads(pointer)
            _require(sessions.get(sid) == (1, live['generation'], live['bundle_sha256']))
            if deep:
                for _ in chunks(archive, sid, pointer):
                    if cancel_event is not None and cancel_event.is_set():
                        raise InterruptedError
        return receipt.hexdigest()
