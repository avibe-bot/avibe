"""Synthetic two-file homes. These never use a live registry, or require a cloning filesystem."""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timedelta
import errno
import hashlib
import json
import os
from pathlib import Path
import shutil
import signal
import sqlite3
import subprocess
import sys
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


def archive(folder, generation='first', *, order=((11,),), low=AT, high=AT):
    """Independent v1 image; the writer is not part of reader rollout."""
    path = folder / 'archive.sqlite'
    manifest = []
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript(session_archive.SCHEMA)
        for idx, rowids in enumerate(order):
            rows = [[f'm{idx}-{n}' if idx or n else 'm', 's', AT, TEXT] for n in range(len(rowids))]
            wire = {'v': 1, 'sid': 's', 'generation': generation, 'kind': 'messages', 'idx': idx, 'rowids': rowids,
                    'columns': ['id', 'session_id', 'created_at', 'content_text'], 'rows': rows, 'refs': {}}
            raw = json.dumps(wire, ensure_ascii=False, separators=(',', ':'), sort_keys=True).encode()
            meta = ['messages', idx, low, high, len(rows), len(raw), 'zlib', digest(raw)]
            manifest.append(meta)
            db.execute('INSERT INTO archived_chunks VALUES (?,?,?,?,?,?,?,?,?,?)', ('s', *meta, zlib.compress(raw)))
            db.executemany("INSERT INTO archived_message_loc VALUES (?,'s',?)", [(row[0], idx) for row in rows])
        bundle = digest(json.dumps([1, 's', generation, manifest], separators=(',', ':')).encode())
        db.execute('INSERT INTO archived_sessions VALUES (?,?,?,1,?)', ('s', generation, AT, bundle))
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
    directory = daily_backup.daily_backup_dir()
    directory.mkdir(parents=True, exist_ok=True)
    residue = directory / '.2027-01-01.archive.92_r5t4a'
    unrelated = directory / '.mine.archive.92_r5t4a'
    residue.touch()
    unrelated.touch()
    one = daily_backup.make_copy(source=link, now=DAY)
    assert not residue.exists() and unrelated.exists()
    cold = one.with_suffix('.archive.sqlite')
    assert cold.read_bytes() == hot.with_name('archive.sqlite').read_bytes()
    daily_backup.make_copy(source=link, now=DAY + timedelta(days=1))
    daily_backup.make_copy(source=link, now=DAY + timedelta(days=2))
    assert not one.exists() and not cold.exists()
    hot.with_name('archive.sqlite').unlink()
    later = DAY + timedelta(days=3)
    degraded = daily_backup.make_copy(source=link, now=later)
    assert json.loads(degraded.with_suffix('.archive').read_text()) == {'archive_unavailable': True}
    assert daily_backup.has_copy_of(later.date())
    assert not hot.with_name('archive.sqlite').exists()


def test_degraded_daily_window_reserves_last_pair_even_under_disk_pressure(pair, monkeypatch):
    hot, pointer = pair
    publish(hot, pointer)
    monkeypatch.setattr(daily_backup, 'sys', SimpleNamespace(platform='linux'))
    monkeypatch.setattr(daily_backup, '_clone_file', shutil.copyfile)
    monkeypatch.setattr(shutil, 'disk_usage', lambda path: SimpleNamespace(free=100 << 30))
    older = daily_backup.make_copy(source=hot, now=DAY - timedelta(days=1))
    good = daily_backup.make_copy(source=hot, now=DAY)
    cold = hot.with_name('archive.sqlite')
    cold.unlink()
    degraded = [daily_backup.make_copy(source=hot, now=DAY + timedelta(days=n)) for n in (1, 2, 3)]
    assert [path.exists() for path in degraded] == [False, True, True]
    assert not older.exists() and not older.with_suffix('.archive.sqlite').exists()
    companion = good.with_suffix('.archive.sqlite')
    assert session_archive.verify_pair(good, companion, deep=True)
    monkeypatch.setattr(shutil, 'disk_usage', lambda path: SimpleNamespace(free=0))
    daily_backup.keep_room()
    daily_backup.keep_room()  # The degraded copies themselves can already be gone.
    assert not any(path.exists() for path in degraded)
    assert session_archive.verify_pair(good, companion, deep=True)
    monkeypatch.setattr(shutil, 'disk_usage', lambda path: SimpleNamespace(free=100 << 30))
    shutil.copyfile(companion, cold)
    for n in (4, 5):
        daily_backup.make_copy(source=hot, now=DAY + timedelta(days=n))
    assert not good.exists() and not companion.exists()


def test_degraded_migrations_reserve_last_pair_across_count_age_and_zero_limit(pair, monkeypatch):
    from tests.test_sqlite_backup_expiry import EXPIRES, START, _attempt

    hot, pointer = pair
    publish(hot, pointer)
    older = _attempt(hot, now=START - timedelta(hours=1), revision='earlier')
    good = _attempt(hot)
    cold = hot.with_name('archive.sqlite')
    cold.unlink()
    degraded = [_attempt(hot, now=START + timedelta(hours=n), revision=f'new-{n}') for n in (1, 2, 3)]
    assert [path.exists() for path in degraded] == [False, True, True]
    assert not older.exists()
    assert session_archive.verify_pair(good / hot.name, good / cold.name, deep=True)
    expired = backups.expire_sqlite_migration_backups(hot, now=EXPIRES + timedelta(hours=2))
    assert expired['removed'] == [degraded[1].name]
    monkeypatch.setattr(backups, '_startup_sqlite_limit', lambda target: 0)
    for _ in range(2):
        assert backups.prune_sqlite_startup_backups(hot) == 'ok'
    assert not degraded[2].exists()
    assert backups.expire_sqlite_migration_backups(hot, now=EXPIRES + timedelta(days=1))['removed'] == []
    assert session_archive.verify_pair(good / hot.name, good / cold.name, deep=True)
    shutil.copyfile(good / cold.name, cold)
    fresh = backups.create_sqlite_migration_backup(hot)
    assert backups.prune_sqlite_startup_backups(hot) == 'ok'
    assert not good.exists() and not fresh.exists()


@pytest.mark.parametrize('damage', ['missing', 'generation', 'payload', 'locator', 'range', 'codec', 'trailing'])
def test_mismatched_or_damaged_copy_cannot_replace_live_pair(pair, damage, monkeypatch):
    hot, pointer = pair
    publish(hot, pointer)
    monkeypatch.setattr(backups, '_try_clone_sqlite_snapshot', lambda *a, **kw: False)
    older = backups.create_sqlite_migration_backup(hot)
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
    with pytest.raises((OSError, sqlite3.DatabaseError), match='(?i)archive') as raised:
        backups.restore_sqlite_backup(point, hot)
    assert str(older) in str(raised.value)
    assert json.loads((point / 'manifest.json').read_text())['verification']['status'] == 'failed'
    assert before == (hot.read_bytes(), hot.with_name('archive.sqlite').read_bytes())


@pytest.mark.parametrize('fault', ['remount', 'two_cuts'])
def test_interrupted_pair_swap_requires_offline_retry(pair, monkeypatch, fault):
    hot, pointer = pair
    publish(hot, pointer)
    point = backups.create_sqlite_migration_backup(hot)
    live = hot.with_name('archive.sqlite')
    live.unlink()
    newer = archive(hot.parent, 'second')
    with closing(sqlite3.connect(hot)) as db, db:
        if fault == 'two_cuts':
            assert db.execute('PRAGMA journal_mode=WAL').fetchone() == ('wal',)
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
    if fault == 'two_cuts':
        # The live evidence check opens a WAL-mode main after the first try unlinked its sidecars.
        check = backups._check_restore_boundaries

        def second_cut(*args, **kwargs):
            check(*args, **kwargs)
            raise OSError('second power cut')

        with monkeypatch.context() as patch:
            patch.setattr(backups, '_check_restore_boundaries', second_cut)
            with pytest.raises(OSError, match='second power cut'):
                backups.restore_sqlite_backup(point, hot)
    else:
        # Even retry cannot override device evidence installed in the meantime.
        mobile = hot.parent / 'mobile'
        mobile.mkdir(exist_ok=True)
        seal = mobile / 'device-v1.sqlite3'
        seal.touch()
        with pytest.raises(IncompatibleDatabaseRevisionError, match='device update'):
            backups.restore_sqlite_backup(point, hot)
        seal.unlink()
    original = Path.stat

    def remounted(path, *args, **kwargs):
        info = original(path, *args, **kwargs)
        if path.is_relative_to(hot.parent) and path.name not in ('.archive.lock', 'migration.lock'):
            return os.stat_result((*info[:2], info.st_dev + 17, *info[3:]))
        return info

    with monkeypatch.context() as patch:
        if fault == 'remount':
            patch.setattr(Path, 'stat', remounted)
            # Python 3.15's Path.lstat no longer goes through Path.stat.
            patch.setattr(Path, 'lstat', lambda path: remounted(path, follow_symlinks=False))
        displaced = backups.restore_sqlite_backup(point, hot)
    RegistryBinding(hot).check()
    for db_path, expected in ((hot, 'first'), (displaced, 'second')):
        with closing(sqlite3.connect(db_path.with_name('archive.sqlite'))) as db:
            assert db.execute('SELECT generation FROM archived_sessions').fetchone() == (expected,)
        with closing(sqlite3.connect(db_path)) as db:
            assert json.loads(db.execute('SELECT value_json FROM state_meta').fetchone()[0])['generation'] == expected


@pytest.mark.parametrize('invalid', [dict(order=((22, 11),)), dict(order=((11,), (11,))),
                                    dict(low='1990'), dict(high='2099')])
def test_even_matching_digests_cannot_authorize_bad_order_or_time_bounds(tmp_path, invalid):
    pointer = archive(tmp_path, **invalid)
    with pytest.raises(session_archive.ArchiveUnavailable), session_archive.reader(tmp_path / 'archive.sqlite') as db:
        list(session_archive.chunks(db, 's', pointer))


@pytest.mark.parametrize('damage', ['missing', 'corrupt'])
def test_hot_upgrade_copy_survives_unavailable_archive_but_cannot_restore_it_alone(restore_state_dir, damage):
    from storage.migrations import run_migrations

    hot = restore_state_dir / 'vibe.sqlite'
    run_migrations(hot, revision='20260806_0047')
    pointer = archive(hot.parent)
    publish(hot, pointer)
    cold = hot.with_name('archive.sqlite')
    saved = cold.read_bytes()
    if damage == 'missing':
        cold.unlink()
    else:
        cold.write_bytes(b'damaged')
    run_migrations(hot, revision='20260811_0051')
    with closing(sqlite3.connect(hot)) as live:
        assert live.execute('SELECT version_num FROM alembic_version').fetchall() == [('20260811_0051',)]
    point, = (hot.parent / 'backups').glob('avibe-sqlite-migration-*')
    assert json.loads((point / 'manifest.json').read_text())['archive_unavailable'] is True
    assert backups.find_restorable_backup(point.parent, written_at_or_after=0) is None
    if damage == 'missing':
        assert not cold.exists()
    else:
        assert cold.read_bytes() == b'damaged'
    with closing(sqlite3.connect(point / hot.name)) as copy:
        assert copy.execute("SELECT value_json FROM state_meta WHERE key='archive.live:s'").fetchone() == (pointer,)
    with pytest.raises(sqlite3.DatabaseError, match='(?i)archive'):
        backups.restore_sqlite_backup(point, hot)
    archive(point, 'wrong')
    with pytest.raises(sqlite3.DatabaseError, match='(?i)archive'):
        backups.restore_sqlite_backup(point, hot)
    (point / cold.name).write_bytes(saved)
    backups.restore_sqlite_backup(point, hot)
    assert session_archive.verify_pair(hot, cold, deep=True)


def test_interrupted_first_archive_creation_does_not_poison_a_hot_only_restore(pair):
    hot, _ = pair  # No pointer was published: the registry still owns the entire chat.
    cold = hot.with_name('archive.sqlite')
    cold.write_bytes(b'')
    journal = cold.with_name('archive.sqlite-journal')
    journal.write_bytes(bytes(512))
    point = backups.create_sqlite_migration_backup(hot)
    manifest = json.loads((point / 'manifest.json').read_text())
    assert 'archive_unavailable' not in manifest and 'archive_generations' not in manifest
    assert not (point / cold.name).exists()
    assert cold.read_bytes() == b'' and journal.read_bytes() == bytes(512)
    with closing(sqlite3.connect(hot)) as db, db:
        db.execute('DELETE FROM messages')
    displaced = backups.restore_sqlite_backup(point, hot)
    assert displaced.with_name(journal.name).read_bytes() == bytes(512)
    assert not cold.exists() and not journal.exists()
    with closing(sqlite3.connect(hot)) as db:
        assert db.execute('SELECT * FROM messages').fetchall() == [('m', 'hot')]


def test_busy_archive_does_not_invalidate_a_healthy_rollback_point(pair, monkeypatch):
    hot, pointer = pair
    publish(hot, pointer)
    point = backups.create_sqlite_migration_backup(hot)
    connect = sqlite3.connect

    def busy(path, *args, **kwargs):
        if path == (point / 'archive.sqlite').as_uri() + '?mode=ro':
            raise sqlite3.OperationalError('database is locked')
        return connect(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(sqlite3, 'connect', busy)
        with pytest.raises(sqlite3.DatabaseError, match='retry this same backup'):
            backups.restore_sqlite_backup(point, hot)
    assert json.loads((point / 'manifest.json').read_text())['verification']['status'] != 'failed'
    backups.restore_sqlite_backup(point, hot)


def test_empty_journal_left_before_first_header_is_retired_by_sqlite(pair):
    hot, pointer = pair
    publish(hot, pointer)
    journal = hot.with_name('archive.sqlite-journal')
    journal.touch()
    point = backups.create_sqlite_migration_backup(hot)
    assert not journal.exists()
    assert session_archive.verify_pair(point / hot.name, point / 'archive.sqlite', deep=True)


@pytest.mark.parametrize(('daily', 'spill'), [(False, True), (True, True), (False, False)])
def test_capture_recovers_a_hot_cold_journal_without_publishing_uncommitted_changes(pair, daily, spill, monkeypatch):
    hot, pointer = pair
    publish(hot, pointer)
    cold = hot.with_name('archive.sqlite')
    # A kill before the first cache spill leaves a journal that SQLite ignores on reads.
    program = '''import os, signal, sqlite3, sys
conn = sqlite3.connect(sys.argv[1])
conn.execute('PRAGMA user_version=37')
spill = sys.argv[2] == 'True'
conn.execute('PRAGMA cache_size=2' if spill else 'PRAGMA cache_spill=OFF')
conn.execute('BEGIN IMMEDIATE')
conn.execute("UPDATE archived_sessions SET generation='uncommitted'")
if spill:
    conn.execute('UPDATE archived_chunks SET data=zeroblob(1048576)')
if hasattr(signal, 'SIGKILL'):
    os.kill(os.getpid(), signal.SIGKILL)
os._exit(19)
'''
    result = subprocess.run([sys.executable, '-I', '-c', program, str(cold), str(spill)], timeout=15)
    assert result.returncode == (-signal.SIGKILL if hasattr(signal, 'SIGKILL') else 19)
    journal = cold.with_name(cold.name + '-journal')
    assert journal.stat().st_size > 512
    if not spill:
        assert journal.read_bytes()[:8] == bytes(8)
    if daily:
        monkeypatch.setattr(daily_backup, 'sys', SimpleNamespace(platform='linux'))
        monkeypatch.setattr(daily_backup, 'has_room', lambda: True)
        monkeypatch.setattr(daily_backup, '_clone_file', shutil.copyfile)
        copied = daily_backup.make_copy(source=hot, now=DAY)
        companion = copied.with_suffix('.archive.sqlite')
    else:
        point = backups.create_sqlite_migration_backup(hot)
        copied, companion = point / hot.name, point / cold.name
    assert not journal.exists()
    with session_archive.reader(cold) as db:
        assert db.execute('PRAGMA user_version').fetchone() == (37,)
    assert session_archive.verify_pair(copied, companion, deep=True)


@pytest.mark.skipif(os.name == 'nt', reason='0700 fingerprint requires POSIX mode bits')
def test_startup_collects_unpublished_pair_not_unowned_siblings(pair):
    hot, _ = pair
    root = hot.parent / 'backups'
    orphan = root / 'avibe-sqlite-migration-20270101T000000Z'
    orphan.mkdir(mode=0o700, parents=True)
    (orphan / 'archive.sqlite').touch()
    for n in (1, 2):
        folder = root / f'avibe-sqlite-migration-20270101T000000Z-{n}'
        folder.mkdir(mode=0o700, parents=True)
        for name in ('vibe.sqlite', 'archive.sqlite', 'archive.sqlite-journal'):
            (folder / name).touch()
    (folder / 'mine').touch()
    backups.prune_sqlite_startup_backups(hot)
    assert set(root.iterdir()) == {folder, orphan}
    assert all((kept / 'archive.sqlite').is_file() for kept in (folder, orphan))


def test_nocow_fallback_checks_free_space_and_copies_just_the_cold_file(pair, monkeypatch):
    hot, pointer = pair
    publish(hot, pointer)
    copied = []

    def clone(source, target):
        copied.append(source.name)
        if source.name == 'archive.sqlite':
            raise OSError(errno.EINVAL, 'different COW flags')
        shutil.copyfile(source, target)

    monkeypatch.setattr(backups, 'sys', SimpleNamespace(platform='linux'))
    monkeypatch.setattr(backups, '_clone_file', clone)
    with monkeypatch.context() as patch:
        patch.setattr(shutil, 'disk_usage', lambda path: SimpleNamespace(free=0))
        with pytest.raises(backups.BackupCopySpaceUnavailableError):
            backups.create_sqlite_migration_backup(hot, clone_first=True, fallback_migration_space=True)
    copied.clear()
    point = backups.create_sqlite_migration_backup(hot, clone_first=True, fallback_migration_space=True)
    assert copied == ['vibe.sqlite', 'archive.sqlite']
    assert session_archive.verify_pair(point / hot.name, point / 'archive.sqlite', deep=True)
    # The generation is intact. Only deep verification of the fallback will
    # notice the bad payload before this point is advertised for restoration.
    with closing(sqlite3.connect(hot.with_name('archive.sqlite'))) as db, db:
        db.execute("UPDATE archived_chunks SET data=X'0011'")
    degraded = backups.create_sqlite_migration_backup(hot, clone_first=True, fallback_migration_space=True)
    assert json.loads((degraded / 'manifest.json').read_text())['archive_unavailable'] is True
    assert not (degraded / 'archive.sqlite').exists()
