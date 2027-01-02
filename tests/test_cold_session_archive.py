"""Synthetic two-file homes. These never use a live registry, or require a cloning filesystem."""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timedelta
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
from types import SimpleNamespace
import zlib

import pytest

from storage import backups, daily_backup, session_archive
from storage.registry_binding import IncompatibleDatabaseRevisionError, RegistryBinding


AT = '2026-11-01T00:00:00+00:00'
TEXT = '行一\r\nline 2\x00🎨'
DAY = datetime(2027, 1, 1)


def digest(value):
    return hashlib.sha256(value).hexdigest()


def archive(folder, generation='first'):
    """Independent one-row v1 image; the writer is not part of reader rollout."""
    wire = {'v': 1, 'sid': 's', 'generation': generation, 'kind': 'messages', 'idx': 0,
            'columns': ['id', 'session_id', 'created_at', 'content_text'], 'rows': [['m', 's', AT, TEXT]], 'refs': {}}
    raw = json.dumps(wire, ensure_ascii=False, separators=(',', ':'), sort_keys=True).encode()
    meta = ['messages', 0, AT, AT, 1, len(raw), 'zlib', digest(raw)]
    bundle = digest(json.dumps([1, 's', generation, [meta]], separators=(',', ':')).encode())
    path = folder / 'archive.sqlite'
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript(session_archive.SCHEMA)
        db.execute('INSERT INTO archived_sessions VALUES (?,?,?,1,?)', ('s', generation, AT, bundle))
        db.execute('INSERT INTO archived_chunks VALUES (?,?,?,?,?,?,?,?,?,?)', ('s', *meta, zlib.compress(raw)))
        db.execute("INSERT INTO archived_message_loc VALUES ('m','s',0)")
    return json.dumps({'generation': generation, 'bundle_sha256': bundle})


def publish(path, pointer):
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("DELETE FROM messages WHERE id='m'")
        db.execute("INSERT INTO state_meta VALUES ('archive.live:s',?,?)", (pointer, AT))


@pytest.fixture
def pair(restore_state_dir):
    path = restore_state_dir / 'vibe.sqlite'
    with closing(sqlite3.connect(path)) as db:
        db.executescript('''CREATE TABLE alembic_version(version_num TEXT);
            INSERT INTO alembic_version VALUES ('20260806_0047');
            CREATE TABLE state_meta(key TEXT PRIMARY KEY, value_json TEXT, updated_at TEXT);
            CREATE TABLE messages(id TEXT PRIMARY KEY, content_text TEXT);
            INSERT INTO messages VALUES ('m','hot');''')
    return path, archive(path.parent)


def test_fresh_reader_returns_exact_text_and_fails_closed_without_recreating_cold(pair):
    hot, pointer = pair
    publish(hot, pointer)
    cold = hot.with_name('archive.sqlite')
    with session_archive.reader(cold) as db:
        [(kind, [row], refs)] = session_archive.chunks(db, 's', pointer)
        assert kind == 'messages' and refs == {} and row['content_text'].encode() == TEXT.encode()
        with pytest.raises(sqlite3.OperationalError, match='readonly'):
            db.execute('DELETE FROM archived_sessions')
    cold.unlink()
    with pytest.raises(session_archive.ArchiveUnavailable):
        with session_archive.reader(cold):
            pytest.fail('missing archive admitted')
    assert not cold.exists()
    with closing(sqlite3.connect(hot)) as db, db:
        db.execute("INSERT INTO messages VALUES ('new','unaffected')")
        assert db.execute('SELECT value_json FROM state_meta').fetchone() == (pointer,)


def test_hot_snapshot_precedes_cold_even_when_pointer_commits_in_between(pair, monkeypatch):
    hot, pointer = pair
    copied = []

    def clone(source, target):
        shutil.copyfile(source, target)
        copied.append(source.name)

    monkeypatch.setattr(backups, '_clone_file', clone)
    monkeypatch.setattr(backups, 'sys', SimpleNamespace(platform='linux'))
    original = backups._try_clone_sqlite_snapshot

    def after_hot(*args, **kwargs):
        result = original(*args, **kwargs)
        if args[0] == hot:
            publish(hot, pointer)
        return result

    monkeypatch.setattr(backups, '_try_clone_sqlite_snapshot', after_hot)
    point = backups.create_sqlite_migration_backup(hot)
    assert copied == ['vibe.sqlite', 'archive.sqlite']
    assert (point / 'archive.sqlite').is_file()
    displaced = backups.restore_sqlite_backup(point, hot)
    with closing(sqlite3.connect(hot)) as db:
        assert db.execute('SELECT * FROM messages').fetchall() == [('m', 'hot')]
        assert not db.execute('SELECT * FROM state_meta').fetchall()
    assert displaced.with_name('archive.sqlite').is_file()


def test_daily_pair_is_published_last_and_pruned_together(pair, monkeypatch):
    hot, pointer = pair
    publish(hot, pointer)
    monkeypatch.setattr(daily_backup, 'sys', SimpleNamespace(platform='linux'))
    monkeypatch.setattr(daily_backup, 'has_room', lambda: True)
    monkeypatch.setattr(daily_backup.shutil, 'disk_usage', lambda path: type('Usage', (), {'free': 100 << 30}))
    link = hot.parent.parent / 'vibe.sqlite'
    link.symlink_to(hot)
    monkeypatch.setattr(daily_backup, '_clone_file', shutil.copyfile)
    one = daily_backup.make_copy(source=link, now=DAY)
    cold = one.with_suffix('.archive.sqlite')
    assert cold.read_bytes() == hot.with_name('archive.sqlite').read_bytes()
    daily_backup.make_copy(source=link, now=DAY + timedelta(days=1))
    daily_backup.make_copy(source=link, now=DAY + timedelta(days=2))
    assert not one.exists() and not cold.exists()
    hot.with_name('archive.sqlite').unlink()
    later = DAY + timedelta(days=3)
    with pytest.raises(daily_backup.DailyBackupError):
        daily_backup.make_copy(source=link, now=later)
    assert not daily_backup.has_copy_of(later.date())
    assert not hot.with_name('archive.sqlite').exists()


@pytest.mark.parametrize('damage', ['missing', 'generation', 'payload', 'locator', 'range', 'codec', 'trailing'])
def test_mismatched_or_damaged_copy_cannot_replace_live_pair(pair, damage, monkeypatch):
    hot, pointer = pair
    publish(hot, pointer)
    monkeypatch.setattr(backups, '_try_clone_sqlite_snapshot', lambda *a, **kw: False)
    point = backups.create_sqlite_migration_backup(hot)
    cold = point / 'archive.sqlite'
    assert cold.is_file()
    if damage == 'missing':
        cold.unlink()
    else:
        with closing(sqlite3.connect(cold)) as db, db:
            db.execute({
                'generation': "UPDATE archived_sessions SET generation='other'",
                'payload': "UPDATE archived_chunks SET data=X'1234'",
                'locator': 'DELETE FROM archived_message_loc',
                'range': "UPDATE archived_chunks SET max_at='1999'",
                'codec': "UPDATE archived_chunks SET codec='other'",
                'trailing': "UPDATE archived_chunks SET data=CAST(data || X'00' AS BLOB)",
            }[damage])
    before = hot.read_bytes(), hot.with_name('archive.sqlite').read_bytes()
    with pytest.raises((OSError, sqlite3.DatabaseError), match='(?i)archive'):
        backups.restore_sqlite_backup(point, hot)
    assert before == (hot.read_bytes(), hot.with_name('archive.sqlite').read_bytes())


def test_interrupted_pair_swap_requires_offline_retry(pair, monkeypatch):
    hot, pointer = pair
    publish(hot, pointer)
    point = backups.create_sqlite_migration_backup(hot)
    live = hot.with_name('archive.sqlite')
    live.unlink()
    newer = archive(hot.parent, 'second')
    with closing(sqlite3.connect(hot)) as db, db:
        db.execute('UPDATE state_meta SET value_json=?', (newer,))
    replace = os.replace

    def interrupt(source, destination, *args, **kwargs):
        if Path(destination) == hot:
            raise OSError('power cut')
        return replace(source, destination, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, 'replace', interrupt)
        with pytest.raises(OSError, match='power cut'):
            backups.restore_sqlite_backup(point, hot)
    with pytest.raises(IncompatibleDatabaseRevisionError, match='restore'):
        RegistryBinding(hot)
    assert backups.prune_sqlite_startup_backups(hot) == 'not_due'
    # Even retry cannot override device evidence installed in the meantime.
    mobile = hot.parent / 'mobile'
    mobile.mkdir(exist_ok=True)
    seal = mobile / 'device-v1.sqlite3'
    seal.touch()
    with pytest.raises(IncompatibleDatabaseRevisionError, match='device update'):
        backups.restore_sqlite_backup(point, hot)
    seal.unlink()
    displaced = backups.restore_sqlite_backup(point, hot)
    RegistryBinding(hot).check()
    for db_path, expected in ((hot, 'first'), (displaced, 'second')):
        with closing(sqlite3.connect(db_path.with_name('archive.sqlite'))) as db:
            assert db.execute('SELECT generation FROM archived_sessions').fetchone() == (expected,)
        with closing(sqlite3.connect(db_path)) as db:
            assert json.loads(db.execute('SELECT value_json FROM state_meta').fetchone()[0])['generation'] == expected
