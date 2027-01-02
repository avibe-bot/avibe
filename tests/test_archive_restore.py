"""Offline sibling recovery must not roll back the registry or device cut."""
from contextlib import closing
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys

import pytest

from storage import archive_startup, daily_backup, session_archive as archive
from storage.db import create_sqlite_engine
from storage.models import agent_sessions
from tests.test_archive_bridge import _daily
from tests.test_archive_reads import SID, freeze, history  # noqa: F401


@pytest.fixture
def pair(history, managed_state_dir, monkeypatch):
    from vibe import runtime
    monkeypatch.setattr(runtime, 'extra_service_process_pids', lambda **kw: [])
    monkeypatch.setattr(runtime, '_ui_process_may_be_running', lambda: False)
    monkeypatch.setattr(daily_backup, 'MIN_FREE_BYTES', 500)
    hot = managed_state_dir / 'vibe.sqlite'
    shutil.copyfile(history, hot)
    cold = freeze(hot)
    return hot, cold, _daily(hot, '2027-01-01')


def test_repair_retains_pending_generation_until_purge_cleans_words(pair):
    hot, cold, _ = pair
    freeze(hot, 'active')
    _daily(hot, '2027-01-02')
    cold.unlink()
    engine = create_sqlite_engine(hot)
    with engine.begin() as conn:
        conn.execute(agent_sessions.delete().where(agent_sessions.c.id == SID))
    with engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT 1 FROM state_meta WHERE key='archive.gc:first'").first()
        assert conn.exec_driver_sql("SELECT 1 FROM message_search_words WHERE message_id='z'").first()
    assert archive_startup.maintain(engine)
    with engine.connect() as conn:
        assert not conn.exec_driver_sql("SELECT 1 FROM state_meta WHERE key GLOB 'archive.gc:*'").first()
        assert conn.exec_driver_sql('SELECT message_id FROM message_search_words').all() == [('now',)]
    with archive.reader(cold) as db:
        assert db.execute('SELECT session_id FROM archived_sessions').fetchall() == [('active',)]
    engine.dispose()


@pytest.mark.parametrize('covered', [True, False])
def test_explicit_restore_retains_pending_purge_or_reports_missing_generation(pair, covered):
    from storage.archive_restore import restore
    hot, cold, older = pair
    freeze(hot, 'active')
    newer = _daily(hot, '2027-01-02')
    pending = json.loads(archive.live_pointers(hot)['active'])['generation']
    cold.unlink()
    engine = create_sqlite_engine(hot)
    try:
        with engine.begin() as conn:
            conn.execute(agent_sessions.delete().where(agent_sessions.c.id == 'active'))
    finally:
        engine.dispose()
    # Unlike a purge, an already replayed generation owes no word cleanup.
    with closing(sqlite3.connect(hot)) as db, db:
        receipt = json.dumps(dict(session_id='restored', generation='replayed', bundle_sha256='a' * 64))
        db.execute("INSERT INTO state_meta VALUES('archive.gc:replayed',?,CURRENT_TIMESTAMP)", (receipt,))
    before = hot.read_bytes()
    result = restore(newer if covered else older)
    assert hot.read_bytes() == before
    assert result['uncleaned_purges'] == ([] if covered else [pending])
    with archive.reader(cold) as db:
        assert bool(db.execute('SELECT 1 FROM archived_sessions WHERE generation=?', (pending,)).fetchone()) is covered
    if covered:
        engine = create_sqlite_engine(hot)
        try:
            archive_startup.drain(engine)
            with engine.connect() as conn:
                assert not conn.exec_driver_sql("SELECT 1 FROM message_search_words WHERE message_id='now'").first()
        finally:
            engine.dispose()


@pytest.mark.parametrize('source_kind', ['daily', 'folder', 'file'])
def test_restore_only_sibling_preserves_registry_devices_and_displaced_family(pair, source_kind):
    from storage.archive_restore import restore
    hot, cold, daily = pair
    evidence = hot.parent / 'mobile' / 'device-v1.sqlite3'
    evidence.parent.mkdir(exist_ok=True)
    evidence.write_bytes(b'device evidence must not be opened')
    source = daily
    if source_kind == 'folder':
        source = hot.parent / 'backup'
        source.mkdir()
        shutil.copyfile(daily, source / 'archive.sqlite')
    if source_kind == 'file':
        source = hot.parent / 'other.sqlite'
        shutil.copyfile(daily, source)
    for suffix in ('', '-wal', '-shm', '-journal'):
        Path(str(cold) + suffix).write_bytes(b'broken' + suffix.encode())
    before = hot.read_bytes(), hot.stat().st_mtime_ns, evidence.read_bytes(), daily.read_bytes()
    result = restore(source)
    assert result['verified_sessions'] == 1 and result['generations'] == ['first']
    assert Path(result['restored_path']) == cold and archive.verify_pair(hot, cold, deep=True)
    displaced = Path(result['displaced_path'])
    assert displaced.parent.name.startswith('replaced-archive-')
    for suffix in ('', '-wal', '-shm', '-journal'):
        old = Path(str(displaced) + suffix)
        assert old.read_bytes() == b'broken' + suffix.encode() and old.stat().st_nlink == 1
        if suffix:
            assert not Path(str(cold) + suffix).exists()
    assert (hot.read_bytes(), hot.stat().st_mtime_ns, evidence.read_bytes(), daily.read_bytes()) == before


@pytest.mark.parametrize('problem', ['symlink', 'hardlink', 'sidecar', 'partial', 'corrupt', 'space', 'writer', 'linked_target',
                                     'foreign_schema', 'mobile', 'symlink_ancestor', 'service', 'daily_receipt', 'changed',
                                     'no_live', 'wrong_digest'])
def test_refuse_before_displacement(pair, problem, monkeypatch):
    from storage.archive_restore import ArchiveMaintenanceError, restore
    hot, cold, source = pair
    if problem == 'symlink':
        source.symlink_to(source.rename(source.with_suffix('.safe')))
    elif problem == 'hardlink':
        os.link(source, source.with_suffix('.alias'))
    elif problem == 'sidecar':
        Path(str(source) + '-wal').touch()
    elif problem == 'partial':
        freeze(hot, 'active')
    elif problem == 'corrupt':
        with closing(sqlite3.connect(source)) as db, db:
            db.execute("UPDATE archived_chunks SET data=x'00' WHERE chunk_idx=1")
    elif problem == 'space':
        monkeypatch.setattr(daily_backup, 'MIN_FREE_BYTES', 2**62)
        monkeypatch.setattr('tempfile.NamedTemporaryFile', lambda *a, **kw: pytest.fail('attempted staging'))
    elif problem == 'linked_target':
        os.link(cold, cold.with_suffix('.alias'))
    elif problem == 'foreign_schema':
        with closing(sqlite3.connect(source)) as db:
            db.execute('CREATE TABLE unrelated_secret (data BLOB)')
    elif problem == 'mobile':
        mobile = hot.parent / 'mobile'
        mobile.mkdir(exist_ok=True)
        source = source.rename(mobile / 'archive.sqlite')
    elif problem == 'symlink_ancestor':
        alias = hot.parent / 'alias'
        alias.symlink_to(source.parent.parent, target_is_directory=True)
        source = alias / 'daily' / source.name
    elif problem == 'service':
        monkeypatch.setattr('vibe.runtime.extra_service_process_pids', lambda **kw: [123])
    elif problem == 'daily_receipt':
        source.with_suffix('').write_text('{"archive_unavailable":true}')
    elif problem == 'no_live':
        with closing(sqlite3.connect(hot)) as db, db:
            db.execute("DELETE FROM state_meta WHERE key GLOB 'archive.live:*'")
    elif problem == 'wrong_digest':
        source.with_suffix('').write_text(json.dumps({'archive_generations': '0' * 64}))
    elif problem == 'changed':
        prune = archive_startup._prune_staged

        def replace_during_verification(*args, **kwargs):
            retained = prune(*args, **kwargs)
            cold.write_bytes(b'new evidence')
            return retained

        monkeypatch.setattr(archive_startup, '_prune_staged', replace_during_verification)
    cold.write_bytes(b'original')
    before = hot.read_bytes()
    with closing(sqlite3.connect(hot)) as writer:
        if problem == 'writer':
            writer.execute('BEGIN IMMEDIATE')
        with pytest.raises(ArchiveMaintenanceError) as caught:
            restore(source)
    codes = {'space': 'insufficient_space', 'service': 'service_running', 'writer': 'archive_busy',
             'partial': 'archive_unavailable', 'corrupt': 'archive_unavailable', 'foreign_schema': 'archive_unavailable'}
    assert caught.value.code == codes.get(problem, 'archive_restore_refused')
    assert cold.read_bytes() == (b'new evidence' if problem == 'changed' else b'original') and hot.read_bytes() == before
    assert not list(hot.parent.glob('replaced-archive-*')) and not list(hot.parent.glob('*.restoring'))


def test_missing_sibling_recovery_does_not_checkpoint_committed_wal(pair):
    from storage.archive_restore import restore
    hot, cold, source = pair
    cold.unlink()
    wal = Path(str(hot) + '-wal')
    # Death, not a still-open test handle, leaves the observer as the sole
    # reason the last writer closing cannot checkpoint these committed frames.
    child = '''import os, sqlite3, sys
db = sqlite3.connect(sys.argv[1])
assert db.execute('PRAGMA journal_mode=WAL').fetchone() == ('wal',)
db.execute('PRAGMA wal_autocheckpoint=0')
db.execute("UPDATE messages SET content_text='uncheckpointed' WHERE id='now'")
db.commit()
os._exit(19)
'''
    assert subprocess.run([sys.executable, '-c', child, str(hot)], timeout=30).returncode == 19

    def evidence():
        return [(p.read_bytes(), p.stat().st_mtime_ns, p.stat().st_ino) for p in (hot, wal)]

    before = evidence()
    assert b'uncheckpointed' in before[1][0] and b'uncheckpointed' not in before[0][0]
    assert restore(source)['displaced_path'] is None
    assert evidence() == before
    assert archive.verify_pair(hot, cold, deep=True)


def test_death_before_atomic_publication_is_retryable(pair):
    from storage.archive_restore import restore
    hot, cold, source = pair
    cold.write_bytes(b'unusable')
    before = hot.read_bytes()
    child = '''import os, sys
from pathlib import Path
from storage import archive_restore, daily_backup
from vibe import runtime
runtime.extra_service_process_pids = lambda **kw: []
runtime._ui_process_may_be_running = lambda: False
daily_backup.MIN_FREE_BYTES = 0
replace = os.replace
def crash(staged, dest):
    if Path(dest).name == 'archive.sqlite':
        os._exit(17)
    replace(staged, dest)
os.replace = crash
archive_restore.restore(Path(sys.argv[1]))
'''
    result = subprocess.run([sys.executable, '-c', child, str(source)], timeout=30,
                            env={**os.environ, 'AVIBE_HOME': str(hot.parent.parent)})
    assert result.returncode == 17
    restore(source)
    assert hot.read_bytes() == before and archive.verify_pair(hot, cold, deep=True)
    saved, = hot.parent.glob('replaced-archive-*/archive.sqlite')
    assert saved.read_bytes() == b'unusable'
    assert not list(hot.parent.glob('*.restoring'))
