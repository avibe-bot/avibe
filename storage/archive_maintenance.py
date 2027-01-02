"""Offline rollback and isolated-copy compaction. No timer or service entrypoint."""
from __future__ import annotations

from collections import Counter
from contextlib import closing
import errno
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import time

from storage import archive_backup, archive_startup, backups, payload_blobs, session_archive as archive
from storage.archive_restore import (ArchiveMaintenanceError, _family, _file, _fingerprint, check_space,
                                     offline_pair, private_stage, registry_writer, rehearsal_registry, require_v1)
from storage.archive_rows import KINDS, Rows, dependencies


def _slots(db, kind, rowids, relocated, strict):
    # The caller holds BEGIN IMMEDIATE. If any slot has been reused, append
    # this frame AND the rest of this table's stream after its high water mark.
    # Returning to low free slots in a later frame would reverse history.
    if kind not in relocated:
        occupied = db.execute(f'''SELECT 1 FROM main.{kind}
            WHERE rowid IN (SELECT value FROM json_each(?)) LIMIT 1''', (json.dumps(rowids),)).fetchone()
        if not occupied:
            return rowids
        if strict:
            raise ArchiveMaintenanceError('rowid_occupied')
        relocated.add(kind)
    high, = db.execute(f'SELECT max(rowid) FROM main.{kind}').fetchone()
    if high + len(rowids) >= 2**63:
        raise ArchiveMaintenanceError('rowid_occupied')
    return list(range(high + 1, high + 1 + len(rowids)))


def _resolve_keys(db, kind, rows, rowids):
    # Only a colliding frame needs staging. Keep its original positions even
    # when some primary keys are already hot. Reuse ordinary replay's receipt
    # policy and compare against exactly the cells it authorized us to change.
    staged = Rows(db)
    staged.add(kind, rows)
    table = staged.table(kind)
    same = ' AND '.join(f'h."{key}"=c."{key}"' for key in staged.keys[kind])
    db.execute(f'DELETE FROM {table} AS c WHERE EXISTS (SELECT 1 FROM main.{kind} h WHERE {same})')
    staged._release_duplicate_keys(kind)
    remaining = db.execute(f'SELECT rowid,* FROM {table} ORDER BY rowid').fetchall()
    db.execute(f'DROP TABLE {table}')
    return [rowids[r[0] - 1] for r in remaining], [r[1:] for r in remaining]


def _insert(db, kind, rows, rowids, *, strict):
    # Identifiers come from the registry, never from JSON.
    columns = [r[1] for r in db.execute(f'PRAGMA main.table_info({kind})')]
    names = ','.join('"' + name.replace('"', '""') + '"' for name in columns)
    values = []
    for row in rows:
        archive._require(row.keys() == set(columns))
        values.append(tuple(row[c] for c in columns))
    params = ','.join('?' for _ in columns)
    if rowids is None:
        key = 'sha256' if kind == 'payload_blobs' else 'digest'
        inserted = db.executemany(f'INSERT INTO main.{kind}({names}) VALUES({params}) ON CONFLICT({key}) DO NOTHING', values).rowcount
        actual = db.execute(f'SELECT {names} FROM main.{kind} WHERE {key}=?', (rows[0][key],)).fetchall()
        if not strict and not inserted and kind == 'payload_blobs' and actual and actual != values:
            # A newer event can have interned the same payload again with a
            # different creation date. Never overwrite it or trust a key alone.
            hot = dict(zip(columns, actual[0]))
            payload_blobs._decode_blob(hot[key], hot['codec'], hot['raw_bytes'], hot['data'])
            return
    else:
        sql = f'INSERT INTO main.{kind}(rowid,{names}) VALUES(?,{params})'
        db.execute('SAVEPOINT replay_frame')
        try:
            db.executemany(sql, ((rid, *cells) for rid, cells in zip(rowids, values)))
        except sqlite3.IntegrityError as exc:
            if not str(exc).startswith('UNIQUE constraint failed:'):
                raise
            if strict:
                raise ArchiveMaintenanceError('key_conflict') from exc
            # Undo the successful prefix before looking for pre-existing keys.
            db.execute('ROLLBACK TO replay_frame')
            rowids, values = _resolve_keys(db, kind, rows, rowids)
            db.executemany(sql, ((rid, *cells) for rid, cells in zip(rowids, values)))
        db.execute('RELEASE replay_frame')
        actual = db.execute(f'''SELECT {names} FROM main.{kind}
            WHERE rowid IN (SELECT value FROM json_each(?)) ORDER BY rowid''', (json.dumps(rowids),)).fetchall()
    archive._require(actual == values)
    return len(values)


def _replay(db, cold, sid, pointer, strict):
    counts = Counter()
    relocated = set()
    with db:
        db.execute('BEGIN IMMEDIATE')
        archive._require(archive.pointers(db, [sid]) == {sid: pointer})
        for kind, rows, refs, rowids in archive.ordered_chunks(cold, sid, pointer):
            for table, dependency in dependencies(refs):
                _insert(db, table, [dependency], None, strict=strict)
            slots = _slots(db, kind, rowids, relocated, strict)
            counts[kind] += _insert(db, kind, rows, slots, strict=strict)
        data = json.loads(pointer)
        key = 'archive.gc:' + data['generation']
        db.execute('INSERT INTO state_meta VALUES(?,?,CURRENT_TIMESTAMP)',
                   (key, json.dumps(dict(session_id=sid, **data))))
        db.execute('DELETE FROM state_meta WHERE key=? AND value_json=?', ('archive.live:' + sid, pointer))
    return counts


def rehydrate_all(*, db_path: Path | None = None, strict_rowids: bool = False) -> dict:
    """Resume at the next live owner. Only untouched-copy rehearsal requires physical slots."""
    counts = Counter({kind: 0 for kind in sorted(KINDS)})
    with offline_pair(db_path) as binding, registry_writer(binding) as db:
        path = archive.archive_path(binding.path)
        live = archive.pointers(db)
        if live or archive_startup._pending(db):
            archive_backup._recover_journal(path)
            _file(path)
            check_space(path.parent, 0)
            archive.verify_pointers(live, path, deep=True)
            with archive.reader(path) as cold:
                require_v1(cold)
                for sid, pointer in live.items():
                    binding.check()
                    check_space(path.parent, 0)
                    counts.update(_replay(db, cold, sid, pointer, strict_rowids))
        archive_startup._drain(db, None)
        if archive.pointers(db) or archive_startup._pending(db):
            raise ArchiveMaintenanceError('archive_cleanup_pending')
        # An unreferenced file may still contain evidence of a failed move.
        # Never unlink a sibling just because the last pointer was retired.
        return dict(sessions_rehydrated=len(live), generations_retired=len(live), rows_by_table=dict(counts),
                    archive_removed=False)


def _counts(db):
    result = {}
    for name, in db.execute("SELECT name FROM sqlite_schema WHERE type='table' ORDER BY name"):
        quoted = name.replace('"', '""')
        result[name] = db.execute(f'SELECT count(*) FROM "{quoted}"').fetchone()[0]
    return result


def _verify_compaction(source, staged, cold):
    with closing(sqlite3.connect(staged.as_uri() + '?mode=ro', uri=True)) as new:
        archive._require(new.execute('PRAGMA auto_vacuum').fetchone() == (2,))
        archive._require(new.execute('PRAGMA quick_check').fetchall() == [('ok',)])
        archive._require(not new.execute('PRAGMA foreign_key_check').fetchone())
        archive._require(_counts(new) == _counts(source))
        archive._require(archive.pointers(new) == archive.pointers(source))
        # A hidden rowid can change on VACUUM. Do not install that image:
        # strict rollback needs unoccupied slots in the original sequence.
        for kind in sorted(KINDS):
            keys = ','.join('"' + c[1].replace('"', '""') + '"' for c in source.execute(f'PRAGMA table_info({kind})') if c[5])
            sql = f'SELECT rowid,{keys} FROM {kind} ORDER BY rowid'
            old_rows, new_rows = source.execute(sql), new.execute(sql)
            while rows := old_rows.fetchmany(1000):
                archive._require(rows == new_rows.fetchmany(1000))
    archive.verify_pair(staged, cold, deep=True)


def _swap(hot, staged):
    # Never hard-link a live registry, even briefly: a killed process would
    # leave two writable names for the same database with different journals.
    saved = Path(tempfile.mkdtemp(dir=hot.parent, prefix='replaced-registry-')) / hot.name
    backups._fsync_directory(hot.parent)
    try:
        backups._clone_file(hot, saved)
    except OSError as exc:
        if exc.errno not in {errno.ENOSYS, errno.ENOTTY, errno.ENOTSUP, errno.EXDEV, errno.EINVAL}:
            raise
        # No reflink on e.g. ext4. Exchange the two names atomically instead
        # of copying the entire source a second time or unlinking it first.
        import ctypes
        libc = ctypes.CDLL(None, use_errno=True)
        if sys.platform.startswith('linux') and hasattr(libc, 'renameat2'):
            exchange = lambda: libc.renameat2(-1, os.fsencode(hot), -1, os.fsencode(saved), 2)  # RENAME_EXCHANGE
        elif sys.platform == 'darwin':
            exchange = lambda: libc.renamex_np(os.fsencode(hot), os.fsencode(saved), 2)  # RENAME_SWAP
        else:
            raise ArchiveMaintenanceError('archive_swap_unsupported') from exc
        os.replace(staged, saved)
        backups._fsync_directory(saved.parent)
        backups._fsync_directory(hot.parent)
        if exchange() != 0:
            error = ctypes.get_errno()
            os.rename(saved, staged)
            raise OSError(error, os.strerror(error))
        backups._fsync_directory(saved.parent)
    else:
        archive._require(_file(saved).st_size == _file(hot).st_size)
        backups._fsync_file(saved)
        backups._fsync_directory(saved.parent)
        os.replace(staged, hot)
    backups._fsync_directory(hot.parent)
    return saved


def compact(*, copy_home: Path) -> dict:
    """Replace a marked rehearsal registry with one verified VACUUM INTO image."""
    if os.name == 'nt':
        raise ArchiveMaintenanceError('archive_swap_unsupported')
    with offline_pair(rehearsal_registry(copy_home)) as binding, registry_writer(binding) as db:
        hot = binding.path
        cold = archive.archive_path(hot)
        if db.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()[0]:
            raise ArchiveMaintenanceError('archive_busy')
        # A stale, never-used FD for a WAL image can create a WAL for the
        # replacement pathname. In rollback mode SQLite rejects that stale
        # write with SQLITE_READONLY_DBMOVED. Hold EXCLUSIVE across the swap.
        # Switch before setting EXCLUSIVE so SQLite closes the transition's
        # rollback journal. Recheck under the lock in case another opener won.
        if db.execute('PRAGMA journal_mode=DELETE').fetchone() != ('delete',):
            raise ArchiveMaintenanceError('archive_busy')
        archive._require(db.execute('PRAGMA locking_mode=EXCLUSIVE').fetchone() == ('exclusive',))
        db.execute('BEGIN EXCLUSIVE')
        db.commit()
        archive._require(db.execute('PRAGMA journal_mode').fetchone() == ('delete',))
        pages = db.execute('PRAGMA page_count').fetchone()[0] - db.execute('PRAGMA freelist_count').fetchone()[0]
        projected = pages * db.execute('PRAGMA page_size').fetchone()[0]
        before = _file(hot).st_size
        with private_stage(hot, projected, '.compacting') as staged:
            # Setting this again on an already-incremental database writes
            # page 1 and leaves an exclusive-mode rollback journal open.
            if db.execute('PRAGMA auto_vacuum').fetchone() == (0,):
                db.execute('PRAGMA auto_vacuum=INCREMENTAL')
            db.execute('VACUUM INTO ?', (str(staged),))
            backups._fsync_file(staged)
            image = _fingerprint(staged)
            _verify_compaction(db, staged, cold)
            binding.check()
            check_space(hot.parent, 0)
            archive._require(_family(hot) == [hot] and _family(staged) == [staged] and _fingerprint(staged) == image)
            saved = _swap(hot, staged)
            return dict(displaced_path=str(saved), original_bytes=before, compacted_bytes=image[2])


def verify_copy(*, copy_home: Path) -> dict:
    """Measure a fresh full startup-style payload check without repairing anything."""
    with offline_pair(rehearsal_registry(copy_home)) as binding:
        start = time.monotonic()
        live = archive.live_pointers(binding.path)
        archive.verify_pointers(live, archive.archive_path(binding.path), deep=True)
        return dict(verified_sessions=len(live), seconds=time.monotonic() - start)
